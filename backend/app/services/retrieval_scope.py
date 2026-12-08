"""Central read policy. Caller filters can narrow scope; collection selects authority."""
import hashlib
import json

from qdrant_client import models
from app.core.config import get_settings
from app.core.runtime import be_request, agent_config
from app.services.integration_errors import IntegrationError
from app.services.knowledge_state import KnowledgeState


def knowledge_filter(query_filter=None):
    context=be_request.get()
    tenant=context.tenant_id if context else -1
    active=KnowledgeState().active(tenant,context.doc_ids if context else [])
    # Bind doc ID and generation together, not independent lists.
    choices=[models.Filter(must=[
        models.FieldCondition(key='erp_doc_id',match=models.MatchValue(value=int(r['doc'][4:]))),
        models.FieldCondition(key='doc_id',match=models.MatchValue(value=r['doc'])),
        models.FieldCondition(key='generation',match=models.MatchValue(value=r['generation']))]) for r in active]
    terms=[models.FieldCondition(key='tenant_id',match=models.MatchValue(value=tenant)),
           models.Filter(should=choices) if choices else
           models.FieldCondition(key='erp_doc_id',match=models.MatchAny(any=[]))]
    if query_filter is not None:terms.append(query_filter)
    from app.services.vector_metadata import restrict
    return restrict(models.Filter(must=terms))


def legal_filter(query_filter=None):
    from app.core.context import current_principal
    if not get_settings().shared_legal_search_enabled or be_request.get() is None or not current_principal().can('Ai.AiChatbot'):
        raise IntegrationError('PARTITION_DENIED','Nguồn pháp luật chung chưa được phép sử dụng',403)
    from app.services.shared_legal import scope
    return models.Filter(must=[scope(),*([query_filter] if query_filter is not None else [])])


async def store_filter(store,query_filter=None):
    if store.scope_kind=='closed':
        return models.Filter(must=[models.FieldCondition(key='doc_id',match=models.MatchAny(any=[]))])
    if store.scope_kind=='knowledge':return knowledge_filter(query_filter)
    if store.scope_kind=='shared_legal':return legal_filter(query_filter)
    # Legacy deployments preserve their existing ACL. Temporary report sources carry
    # explicit tenant/user/expiry filters in ReportSource and never enter the BE collection.
    if store.scope_kind=='legacy':
        from app.services.ai_documents import restrict
        return await restrict(query_filter)
    return query_filter


def allowed_metadata(ids=None):
    context=be_request.get()
    if context is None:return {}
    wanted=set(context.doc_ids) if ids is None else set(ids)&set(context.doc_ids)
    rows=KnowledgeState().active(context.tenant_id,wanted)
    result={}
    selectors=context.filters.model_dump(exclude_none=True)
    agent=agent_config.get()
    for row in rows:
        meta=json.loads(row['metadata'])
        if agent and agent.allowedPartitionIds is not None and meta.get('partition_id') not in agent.allowedPartitionIds:continue
        keys={'partition_ids':'partition_id','access_level_ids':'access_level_id','security_level_ids':'security_level_id',
              'sources':'source','doc_types':'doc_type'}
        if any((values or name.endswith('_ids')) and meta.get(keys[name]) not in values for name,values in selectors.items()):continue
        result[row['doc']]={**meta,'chunk_count':row['chunk_count']}
    return result


def fingerprint():
    context=be_request.get()
    if context is None:return 'closed'
    docs=allowed_metadata()
    value=[context.tenant_id,context.user_id,context.filters.model_dump(mode='json'),
           sorted((k,m.get('generation')) for k,m in docs.items()),get_settings().shared_legal_search_enabled]
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()


def safe_history(history):
    # BE-supplied plain-text history has no source provenance. Until a provenance
    # contract is agreed, do not feed historical material back into BE-mode prompts.
    return [] if get_settings().knowledge_sync_enabled else history


def conversation_key(conversation_id):
    if not get_settings().knowledge_sync_enabled or not conversation_id:return conversation_id
    if be_request.get() is None:return None
    return 'be:'+hashlib.sha256((fingerprint()+':'+conversation_id).encode()).hexdigest()
