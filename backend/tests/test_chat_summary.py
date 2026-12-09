from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from app.schemas.chat import ChatRequest, ChatResponse, CitationModel
from app.services import chat_summary as service, storage
from app.core.config import get_settings
from app.core.context import Principal, use_principal
from app.db.erp_auth import AccountAccess


@pytest.fixture
def setup(monkeypatch, tmp_path):
    cfg = get_settings()
    monkeypatch.setattr(cfg, 'knowledge_sync_enabled', True)
    monkeypatch.setattr(cfg, 'upload_dir', str(tmp_path / 'uploads'))
    monkeypatch.setattr(cfg, 'output_dir', str(tmp_path / 'output'))
    from app.services import agent_config
    monkeypatch.setattr(agent_config, 'load', lambda code: None)
    access = AccountAccess(10, 2, 'test', 'Test', '', permissions=frozenset({'Ai.AiChatbot','Ai.Summarize'}))
    with use_principal(Principal(tenant_id=2, user_id='10', access=access)):
        yield access


def model(monkeypatch, action='summarize'):
    class LLM:
        async def chat_json(self, *args, **kwargs):
            return dict(action=action, length='short', structure='sections', focus='Ý chính')
    monkeypatch.setattr(service, 'get_llm', LLM)


def upload():
    import io
    return storage.save_upload(io.BytesIO(b'Noi dung kiem thu'), 'sample.txt')


async def test_attachment_runs_existing_workflow_and_preserves_citations(setup, monkeypatch):
    model(monkeypatch)
    ref = upload()
    calls = []
    from app.agents import graph
    async def summarize(*args):
        calls.append(args)
        return dict(summary='Nội dung [1]', summary_refs=[dict(id=1,label='P1',snippet='Nguồn',
            locator={'page':2})],coverage={'complete':True},ai_task_id=15)
    monkeypatch.setattr(graph, 'run_summary_workflow', summarize)
    result = await service.dispatch(ChatRequest(question='Tóm tắt file tôi gửi',
        file_id=ref.file_id, include_trace=True), 'conversation')
    assert calls[0][0] == str(ref.path)
    assert calls[0][2:] == ('short','sections','Ý chính')
    assert result.answer == 'Nội dung [1]' and result.citations[0].page == 2
    assert result.trace['ai_task_id'] == 15


async def test_other_owner_cannot_summarize_upload(setup, monkeypatch):
    model(monkeypatch)
    ref = upload()
    other = replace(setup, user_id=11)
    with use_principal(Principal(tenant_id=2,user_id='11',access=other)):
        with pytest.raises(HTTPException) as exc:
            await service.dispatch(ChatRequest(question='Tóm tắt',file_id=ref.file_id),'c')
    assert exc.value.status_code == 404


async def test_summarize_permission_required(setup, monkeypatch):
    from app.agents.quyen import ThieuQuyen
    model(monkeypatch)
    denied = replace(setup, permissions=frozenset({'Ai.AiChatbot'}))
    with use_principal(Principal(tenant_id=2,user_id='10',access=denied)):
        with pytest.raises(ThieuQuyen):
            await service.dispatch(ChatRequest(question='Tóm tắt',file_id='upload:test.txt'),'c')


async def test_multiple_docs_require_selection(setup, monkeypatch):
    model(monkeypatch)
    result = await service.dispatch(ChatRequest(question='Tóm tắt tài liệu',
        filters={'doc_ids':['sql:1','sql:2']}),'c')
    assert result.trace['needs_input'] is True
    assert result.citations == []


async def test_model_can_keep_negative_summary_request_in_qa(setup, monkeypatch):
    model(monkeypatch, 'qa')
    assert await service.dispatch(ChatRequest(question='Không tóm tắt, hạn nộp là ngày nào?'),'c') is None


async def test_regular_qa_does_not_invoke_summary_classifier(setup, monkeypatch):
    monkeypatch.setattr(service, 'get_llm', lambda: pytest.fail('Unexpected summary classifier'))
    assert await service.dispatch(ChatRequest(question='Hạn nộp là ngày nào?'),'c') is None


async def test_knowledge_source_requires_scoped_metadata(setup, monkeypatch):
    model(monkeypatch)
    from app.services import knowledge_db
    from app.services.integration_errors import IntegrationError
    monkeypatch.setattr(knowledge_db,'summary_source',lambda doc:None)
    with pytest.raises(IntegrationError) as exc:
        await service.dispatch(ChatRequest(question='Tóm tắt',filters={'doc_ids':['sql:1']}),'c')
    assert exc.value.status == 422


async def test_summary_sse_keeps_chat_protocol(monkeypatch):
    from app.api.chat import ask_stream
    async def dispatch(*args):
        return ChatResponse(answer='Nội dung [1]',conversation_id='c',citations=[
            CitationModel(id=1,doc_id='sql:1',doc_title='File',snippet='Nguồn')])
    monkeypatch.setattr(service,'dispatch',dispatch)
    response = await ask_stream(ChatRequest(question='Tóm tắt'), None)
    body = ''.join([chunk async for chunk in response.body_iterator])
    assert body.index('event: meta') < body.index('event: delta') < body.index('event: done')
    assert 'sql:1' in body and 'Nguồn' in body


def test_attachment_context_does_not_require_knowledge_whitelist():
    from app.core.request_context import build_context
    from app.services.integration_errors import IntegrationError
    headers={'x-user-id':'10','x-tenant-id':'2'}
    assert build_context(headers,{'file_id':'upload:a.txt'},'/api/chat/qa','r').doc_ids == ()
    with pytest.raises(IntegrationError):
        build_context(headers,{},'/api/chat/qa','r')
    with pytest.raises(IntegrationError):
        build_context(headers,{'file_id':'upload:a.txt'},'/api/chat/search','r')


async def test_scoped_knowledge_uses_original_file_and_keeps_doc_id(setup, monkeypatch):
    model(monkeypatch)
    ref = upload()
    from app.services import knowledge_db
    from app.agents import graph
    monkeypatch.setattr(knowledge_db,'summary_source',lambda doc:
        {'storage_bucket':'btl-ai','storage_object_key':'knowledge/a.txt'} if doc=='sql:17' else None)
    monkeypatch.setattr(service,'download_source',lambda meta:ref)
    async def summarize(*args):
        return {'summary':'Nội dung [1]','summary_refs':[{'id':1,'snippet':'Nguồn','locator':{}}]}
    monkeypatch.setattr(graph,'run_summary_workflow',summarize)
    result = await service.dispatch(ChatRequest(question='Tóm tắt',filters={'doc_ids':['sql:17']}),'c')
    assert result.citations[0].doc_id == 'sql:17'


def test_changed_original_is_rejected_before_summarization(setup, monkeypatch):
    from app.services.object_storage import ObjectStorage
    class Stream:
        closed = False
        released = False
        def stream(self, size): return iter([b'changed'])
        def close(self): self.closed = True
        def release_conn(self): self.released = True
    stream = Stream()
    monkeypatch.setattr(ObjectStorage,'open',lambda *args:stream)
    with pytest.raises(HTTPException) as exc:
        service.download_source({'storage_bucket':'btl-ai','storage_object_key':'knowledge/a.txt',
            'checksum_sha256':'0'*64})
    assert exc.value.status_code == 409
    assert stream.closed and stream.released


async def test_agent_summary_bypasses_qa_graph(setup, monkeypatch):
    from app.agents import graph
    from app.services import session_files
    async def remember(*args):pass
    async def choose(conv,question,fid):return fid
    async def listing(*args):return []
    monkeypatch.setattr(session_files,'ghi_nho',remember)
    monkeypatch.setattr(session_files,'file_cho_yeu_cau',choose)
    monkeypatch.setattr(session_files,'danh_sach',listing)
    async def dispatch(request,conversation_id):
        assert request.file_id=='upload:test.txt'
        return ChatResponse(answer='Tóm tắt [1]',conversation_id=conversation_id,
            trace={'workflow':'summarize','ai_task_id':7})
    monkeypatch.setattr(service,'dispatch',dispatch)
    monkeypatch.setattr(graph,'get_agent_graph',lambda:pytest.fail('QA/planner reached'))
    result=await graph.run_agent('Tóm tắt văn bản này',file_id='upload:test.txt')
    assert result['intent']=='summarize' and result['result']['ai_task_id']==7


def test_summary_sql_original_enforces_whitelist_tenant_and_selectors(setup,monkeypatch):
    from contextlib import contextmanager
    from app.services import knowledge_db
    from app.core.request_context import RequestContext,ContextFilters,activate_context
    row={'Id':17,'PartitionId':12,'FileName':'sample.docx','DocumentTypeCode':'REPORT',
         'AccessLevelCategoryId':3,'SecurityLevelCategoryId':4,'FileUrl':'minio://btl-ai/knowledge/sample.docx',
         'FileHashSha256':None,'FileSizeBytes':10}
    queries=[]
    class Result:
        def mappings(self):return self
        def first(self):return row
    class DB:
        def execute(self,sql,params):
            queries.append((str(sql),params))
            return Result()
    @contextmanager
    def connection():yield DB()
    monkeypatch.setattr(knowledge_db,'read_connection',connection)
    context=RequestContext(user_id=10,tenant_id=2,doc_ids=('sql:17',))
    with activate_context(context):
        assert knowledge_db.summary_source('sql:18') is None
        assert not queries
        source=knowledge_db.summary_source('sql:17')
        assert source['storage_object_key']=='knowledge/sample.docx'
        assert source['checksum_sha256'] is None
    assert queries[0][1]=={'id':17,'tenant':2}
    assert all(s in queries[0][0] for s in ['"TenantId"=:tenant', '"LifecycleStatus"=\'Effective\'', 'NOT "IsDeleted"'])
    for filters in [{'partition_ids':[]},{'partition_ids':[99]},{'security_level_ids':[99]},{'doc_types':['OTHER']}]:
        with activate_context(context.model_copy(update={'filters':ContextFilters.model_validate(filters)})):
            assert knowledge_db.summary_source('sql:17') is None


@pytest.mark.parametrize('s3code,status,code',[
    ('NoSuchKey',404,'NO_CONTEXT'),('AccessDenied',403,'PARTITION_DENIED'),
    ('SignatureDoesNotMatch',502,'INTERNAL_ERROR')])
def test_original_storage_errors_are_actionable(setup,monkeypatch,s3code,status,code):
    from minio.error import S3Error
    from app.services.object_storage import ObjectStorage
    from app.services.integration_errors import IntegrationError
    def denied(*args):
        raise S3Error(response=None,code=s3code,message='test',resource=None,request_id=None,host_id=None)
    monkeypatch.setattr(ObjectStorage,'open',denied)
    with pytest.raises(IntegrationError) as exc:
        service.download_source({'storage_bucket':'btl-ai','storage_object_key':'knowledge/a.txt'})
    assert exc.value.status==status and exc.value.code==code
