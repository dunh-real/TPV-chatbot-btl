"""BE whitelist is enforced by every public knowledge read, using real Qdrant."""
import pytest
from qdrant_client import models
from test_knowledge_sync import setup, run, event
from app.core.request_context import RequestContext, activate_context
from app.rag.embedding import HybridEmbedding, SparseEmbedding
from app.rag.vectorstore import ChunkPoint, LEXICAL_VECTOR, BM25_VECTOR, build_filter
from app.services.retrieval_scope import conversation_key, safe_history


async def test_all_read_paths_obey_whitelist_and_generation(setup):
    state, context, store, _ = setup
    await run(setup, event())
    await run(setup, event().model_copy(update={'doc_id':'sql:25','event_id':'other'}))
    vector = HybridEmbedding([1.,0.], SparseEmbedding([1],[1.]), SparseEmbedding([1],[1.]))
    # Stale generations and identical doc IDs in another tenant must never escape.
    for index, changes in enumerate([{'tenant_id':3}, {'generation':'unpublished'}], 10):
        meta = dict((await store.client.scroll(store.collection, limit=1))[0][0].payload)
        meta.update(changes)
        await store.upsert_chunks([ChunkPoint('sql:17',index,'secret',vector,meta)])
    async def assert_scope(expected):
        assert {r['doc_id'] for r in await store.list_documents()} == expected
        assert await store.count() == len(expected)
        for doc in ('sql:17','sql:25'):
            assert bool(await store.scroll_document(doc)) == (doc in expected)
            assert bool(await store.document_summary(doc)) == (doc in expected)
        assert set(await store.raw_document_metadata(['sql:17','sql:25'])) == expected
        assert set(await store.document_metadata(['sql:17','sql:25'])) == expected
        assert {r['doc_id'] for r in await store.scroll_filtered(models.Filter())} == expected
        hits = [await store.search_dense([1.,0.],50),
                await store.search_sparse(LEXICAL_VECTOR,vector.lexical,50),
                await store.search_sparse(BM25_VECTOR,vector.bm25,50),
                await store.hybrid_search_server_rrf(vector,50,50)]
        for rows in hits:
            assert {r.payload['doc_id'] for r in rows} == expected
            assert all(r.payload['tenant_id']==2 and r.payload['text']!='secret' for r in rows)
    with activate_context(context):
        await assert_scope({'sql:17'})
        # An arbitrary model-provided OR cannot widen the mandatory AND scope.
        query=models.Filter(should=[models.FieldCondition(key='doc_id',match=models.MatchValue(value='sql:25'))])
        assert await store.search_dense([1.,0.],10,query)==[]
        assert await store.search_dense([1.,0.],10,build_filter(doc_ids=[]))==[]
    # No Qdrant update: a new BE whitelist immediately changes visibility.
    with activate_context(context.model_copy(update={'doc_ids':('sql:25',)})):
        await assert_scope({'sql:25'})
    with activate_context(context.model_copy(update={'doc_ids':()})):
        await assert_scope(set())
    with activate_context(RequestContext(user_id=11,tenant_id=3,doc_ids=('sql:17',))):
        assert await store.count()==0
    assert await store.count()==0


async def test_cache_is_bound_to_user_tenant_scope_and_generation(setup):
    _, context, _, _ = setup
    await run(setup,event())
    keys=set()
    for ctx in (context, context.model_copy(update={'user_id':12}),
                context.model_copy(update={'tenant_id':3}),context.model_copy(update={'doc_ids':()})):
        with activate_context(ctx):keys.add(conversation_key('same-conversation'))
    assert len(keys)==4
    with activate_context(context):old=conversation_key('same-conversation')
    await run(setup,event(2).model_copy(update={'title':'updated'}))
    with activate_context(context):assert conversation_key('same-conversation')!=old
    assert safe_history([{'role':'assistant','content':'old secret'}])==[]


async def test_legal_sql_shortcut_is_disabled_in_be_mode(setup):
    from app.legal.hooks import prepare_query
    assert await prepare_query('Điều 1 Luật đất đai', None) is None


async def test_mindmap_cache_cannot_survive_permission_change(setup, tmp_path):
    from app.core.config import get_settings
    from app.services import ai_mindmaps
    get_settings().mindmap_dir=str(tmp_path/'mindmaps')
    _, context, _, _ = setup
    await run(setup,event())
    with activate_context(context):
        await ai_mindmaps.save('sql:17',{'title':'secret','children':[]})
        assert (await ai_mindmaps.load('sql:17'))['tree']['title']=='secret'
    with activate_context(context.model_copy(update={'doc_ids':()})):
        assert await ai_mindmaps.load('sql:17') is None
        assert await ai_mindmaps.list_all()==[]
        with pytest.raises(PermissionError):await ai_mindmaps.save('sql:17',{})
    await run(setup,event(2).model_copy(update={'title':'new version'}))
    with activate_context(context):assert await ai_mindmaps.load('sql:17') is None


async def test_optional_legal_tool_is_closed_by_default(setup):
    from app.services.retrieval_scope import legal_filter
    from app.services.integration_errors import IntegrationError
    from app.tools.registry import tool_names
    _,context,_,_=setup
    with activate_context(context):
        with pytest.raises(IntegrationError):legal_filter()
        assert 'search_shared_legal' not in tool_names()
    assert conversation_key('untrusted') is None
