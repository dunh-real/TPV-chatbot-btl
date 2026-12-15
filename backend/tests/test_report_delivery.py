"""Module F: durable jobs and owner-only delivery without BE DB writes."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import time
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
import httpx
import pytest

from app.core import runtime
from app.core.config import Settings
from app.core.context import Principal,use_principal
from app.core.request_context import RequestContext,activate_context
from app.db.erp_auth import AccountAccess
from app.services import report_delivery as delivery,ai_outputs
from app.services.delivery_state import DeliveryState,LeaseLost
from app.api import tasks as api
from app.api.files import output_file_response


@pytest.fixture
async def env(tmp_path,monkeypatch):
    cfg=Settings(_env_file=None,knowledge_sync_enabled=True,knowledge_state_path=str(tmp_path/'knowledge.sqlite3'),be_task_state_path=str(tmp_path/'jobs.sqlite3'),
        be_task_artifact_dir=str(tmp_path/'artifacts'),upload_dir=str(tmp_path/'uploads'),output_dir=str(tmp_path/'outputs'))
    for folder in (cfg.upload_dir,cfg.output_dir):Path(folder).mkdir()
    tok=runtime.runtime_settings.set(cfg);mode=runtime.test_mode.set(False)
    who=AccountAccess(11,2,'test','Test','',permissions=frozenset({'Ai.ReportSummary.Create','Ai.AiChatbot','Ai.AiTask.Delete','Ai.Summarize'}))
    context=RequestContext(user_id=11,tenant_id=2,doc_ids=('sql:17','sql:25'),request_id='req-f')
    def no_write(*a,**kw):pytest.fail('BE write repository reached')
    monkeypatch.setattr(ai_outputs,'repository',no_write)
    monkeypatch.setattr(api,'repository',no_write)
    monkeypatch.setattr('app.db.ai_session.repository',no_write)
    monkeypatch.setattr('app.services.knowledge_db.verify_task',lambda *a,**kw:{})
    monkeypatch.setattr('app.services.knowledge_db.find_access',lambda *a:who)
    app=FastAPI();app.include_router(api.router)
    with use_principal(Principal(2,'11','be',who)),activate_context(context):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
            yield cfg,context,who,client
    runtime.test_mode.reset(mode);runtime.runtime_settings.reset(tok)


def export_function(cfg):
    @ai_outputs.tracked_workflow('Aggregate')
    async def report(request,doc_ids=None,inputs=None,history=None,file_id='',nguon='auto'):
        from app.agents.progress import emit
        emit('delivery_stage',stage='gathering_sources')
        path=Path(cfg.output_dir)/'report__t2.docx';path.write_bytes(b'docx-test')
        return {'request':request,'output_path':str(path),'validation':{'status':'passed'},
                'data':{'queries':[{'query_id':'query1','source_tables':['public.X'],'source_columns':['public.X.Id'],
                    'conditions':['X.TenantId = :__erp_tenant'],'row_count':1,'rows':[[2]],'truncated':False}]}}
    return report


async def test_inline_delivers_manifest_poll_download_ack_and_owner_isolation(env):
    cfg,context,who,client=env
    result=await export_function(cfg)('report',doc_ids=['sql:17'])
    assert 'output_path' not in result and result['download_url'].startswith('/api/reports/download/')
    assert result['sources'][0]['query_id']=='query1'
    task_id=result['ai_task_id']
    detail=(await client.get(f'/api/tasks/{task_id}')).json()
    assert detail['status']=='Completed' and detail['progress']==100 and detail['request_id']=='req-f'
    assert str(Path(cfg.output_dir)) not in json.dumps(detail)
    response=await output_file_response(result['artifact']['name'])
    assert Path(response.path).read_bytes()==b'docx-test'
    assert response.headers['cache-control']=='private, no-store'
    assert (await client.post(f'/api/tasks/{task_id}/ack',json={'sha256':'0'*64})).status_code==409
    assert (await client.post(f'/api/tasks/{task_id}/ack',json={'sha256':result['artifact']['sha256']})).status_code==200
    for ctx in (context.model_copy(update={'user_id':12}),context.model_copy(update={'tenant_id':3})):
        user=replace(who,user_id=ctx.user_id,tenant_id=ctx.tenant_id)
        with use_principal(Principal(ctx.tenant_id,str(ctx.user_id),'be',user)),activate_context(ctx):
            assert (await client.get(f'/api/tasks/{task_id}')).status_code==404
            with pytest.raises(HTTPException) as error:await output_file_response(result['artifact']['name'])
            assert error.value.status_code==404
    # A raw output path/name is never downloadable in BE mode.
    with pytest.raises(HTTPException):await output_file_response('report__t2.docx')


async def test_queue_restart_executes_with_saved_context_and_pinned_file(env,monkeypatch):
    cfg,context,who,client=env
    file=Path(cfg.upload_dir)/'input.txt';file.write_text('original')
    from app.services.storage import register_upload,FileRef
    register_upload(FileRef('upload:input.txt',file,'upload'))
    accepted=await client.post('/api/tasks',json={'kind':'Aggregate','parameters':{'request':'report','file_id':'upload:input.txt','doc_ids':['sql:17']}})
    assert accepted.status_code==202,accepted.text
    task_id=accepted.json()['task_id'];row=DeliveryState().claim()
    file.write_text('modified after submit')
    calls=[]
    async def report(**params):
        calls.append((runtime.be_request.get(),Path(params['file_id']).read_text()))
        return await export_function(cfg)(**params)
    monkeypatch.setattr('app.services.task_queue.runner',lambda _:report)
    await delivery.execute(row)
    assert calls[0][0].doc_ids==context.doc_ids and calls[0][1]=='original'
    assert DeliveryState().owned(task_id,2,11)['status']=='Completed'
    assert DeliveryState().claim() is None


async def test_external_id_idempotency_conflict_and_type_verification(env,monkeypatch):
    cfg,context,_,_=env
    checked=[]
    def verify(task,user,tenant,kind,**kw):
        checked.append((task,user,tenant,kind))
        if task==999:raise HTTPException(409,'wrong task type')
    monkeypatch.setattr('app.services.knowledge_db.verify_task',verify)
    with activate_context(context.model_copy(update={'task_id':40})):
        report=export_function(cfg)
        first=await report('same')
        second=await report('same')
        assert first['ai_task_id']==second['ai_task_id']
        assert checked[0]==(40,11,2,'Aggregate')
        with pytest.raises(HTTPException) as error:await report('changed')
        assert error.value.status_code==409
    with activate_context(context.model_copy(update={'task_id':999})):
        with pytest.raises(HTTPException):await delivery.submit('Aggregate',{'request':'report'})


async def test_recovery_fences_old_worker_and_retry_only_narrows_scope(env):
    _,context,_,client=env
    row,_=DeliveryState().submit('Aggregate',{'request':'report','doc_ids':['sql:17','sql:25']},context)
    claimed=DeliveryState().claim()
    with DeliveryState().connect() as db:db.execute('UPDATE jobs SET lease=? WHERE id=?',(time.time()-1,row['id']))
    DeliveryState().recover()
    assert DeliveryState().owned(row['id'],2,11)['error_code']=='INTERRUPTED'
    with pytest.raises(LeaseLost):DeliveryState().finish(claimed,{})
    with activate_context(context.model_copy(update={'doc_ids':('sql:25','sql:99')})):
        response=await client.post(f"/api/tasks/{row['id']}/retry")
        assert response.status_code==202,response.text
        retry=DeliveryState().owned(response.json()['task_id'],2,11)
        assert json.loads(retry['context'])['doc_ids']==['sql:25']
        assert json.loads(retry['parameters'])['doc_ids']==['sql:25']
        again=await client.post(f"/api/tasks/{row['id']}/retry")
        assert again.json()['task_id']==retry['id']


async def test_expiry_delete_tamper_and_notifications(env):
    cfg,context,_,client=env
    result=await export_function(cfg)('report')
    task=result['ai_task_id'];name=result['artifact']['name']
    assert (await client.patch(f'/api/tasks/{task}/notify',json={'enabled':True})).status_code==200
    assert len((await client.get('/api/tasks/notifications')).json()['items'])==1
    await client.patch(f'/api/tasks/notifications/{task}/read')
    assert (await client.get('/api/tasks/notifications')).json()['items']==[]
    (Path(cfg.be_task_artifact_dir)/name).write_bytes(b'tampered')
    with pytest.raises(HTTPException) as error:await output_file_response(name)
    assert error.value.status_code==409
    with DeliveryState().connect() as db:db.execute('UPDATE artifacts SET expires=?',(time.time()-1,))
    with pytest.raises(HTTPException):await output_file_response(name)
    assert (await client.get(f'/api/tasks/{task}')).json()['download_url']==''
    delivery.cleanup()
    assert not (Path(cfg.be_task_artifact_dir)/name).exists()


async def test_workflow_failure_is_durable_without_exposing_error(env):
    _,_,_,client=env
    @ai_outputs.tracked_workflow('Aggregate')
    async def broken(request):raise ValueError('password=private-value')
    with pytest.raises(HTTPException) as error:await broken('test')
    assert 'private-value' not in str(error.value.detail)
    data=(await client.get('/api/tasks')).json()['items'][0]
    assert data['status']=='Failed' and data['error_code']=='EXECUTION_FAILED'
    assert 'private-value' not in json.dumps(data)


async def test_cancelled_inline_is_failed_not_replayed(env):
    cfg,_,_,client=env
    started=asyncio.Event()
    @ai_outputs.tracked_workflow('Aggregate')
    async def blocked(request):
        started.set();await asyncio.Event().wait()
    running=asyncio.create_task(blocked('report'));await started.wait();running.cancel()
    with pytest.raises(asyncio.CancelledError):await running
    assert (await client.get('/api/tasks')).json()['items'][0]['error_code']=='INTERRUPTED'
    assert DeliveryState().claim() is None


async def test_scope_mismatch_and_function_permission_fail_closed(env):
    _,context,who,client=env
    with use_principal(Principal(2,'11','be',replace(who,permissions=frozenset()))):
        assert (await client.post('/api/tasks',json={'kind':'Aggregate','parameters':{'request':'report'}})).status_code==403
    with activate_context(context.model_copy(update={'user_id':12})):
        assert (await client.post('/api/tasks',json={'kind':'Aggregate','parameters':{'request':'report'}})).status_code==403


async def test_source_and_delete_output_never_fall_back_to_raw_file(env):
    cfg,_,_,client=env
    file=Path(cfg.upload_dir)/'input.txt';file.write_text('source')
    from app.services.storage import register_upload,FileRef
    register_upload(FileRef('upload:input.txt',file,'upload'))
    result=await export_function(cfg)('report',file_id='upload:input.txt')
    task=result['ai_task_id']
    response=await client.get(f'/api/tasks/{task}/source')
    assert response.content==b'source'
    assert (await client.delete(f'/api/tasks/{task}/output')).status_code==204
    assert (await client.get(f'/api/tasks/{task}/result')).status_code==404
    assert (await client.get(f'/api/tasks/{task}')).json()['result'] is None


async def test_source_cannot_point_at_output_root(env):
    cfg,_,_,client=env
    path=Path(cfg.output_dir)/'someone.docx';path.write_bytes(b'private')
    response=await client.post('/api/tasks',json={'kind':'Aggregate','parameters':{'request':'report','file_id':'output:someone.docx'}})
    assert response.status_code==403


async def test_report_api_preserves_manifest_url_and_delivery_metadata(env,monkeypatch):
    from app.api.reports import aggregate
    from app.schemas.reports import AggregateRequest
    cfg,_,_,_=env
    monkeypatch.setattr('app.api.reports.run_aggregate_workflow',export_function(cfg))
    response=await aggregate(AggregateRequest(request='report'))
    assert response.download_url.startswith('/api/reports/download/task-')
    assert response.output_path=='' and response.sources and response.artifact['sha256']


async def test_cancel_or_revocation_before_publication_blocks_result(env,monkeypatch):
    cfg,_,who,client=env
    @ai_outputs.tracked_workflow('Aggregate')
    async def revoked(request):
        path=Path(cfg.output_dir)/'private__t2.docx';path.write_bytes(b'private')
        monkeypatch.setattr('app.services.knowledge_db.find_access',lambda *a:replace(who,permissions=frozenset()))
        return {'output_path':str(path)}
    with pytest.raises(HTTPException):await revoked('report')
    row=(await client.get('/api/tasks')).json()['items'][0]
    assert row['status']=='Failed' and row['download_url']==''
    with DeliveryState().connect() as db:assert db.execute('SELECT COUNT(*) FROM artifacts').fetchone()[0]==0


async def test_retry_disjoint_optional_selectors_stays_closed(env):
    from app.core.request_context import ContextFilters
    _,context,_,_=env
    previous=context.model_copy(update={'filters':ContextFilters(sources=('A',))})
    row,_=DeliveryState().submit('Aggregate',{'request':'report'},previous)
    claimed=DeliveryState().claim();DeliveryState().fail(claimed)
    with activate_context(context.model_copy(update={'filters':ContextFilters(sources=('B',))})):
        new=await delivery.retry(row['id'])
    saved=DeliveryState().owned(new['task_id'],2,11)
    assert json.loads(saved['context'])['filters']['partition_ids']==[]


async def test_default_aggregate_builds_real_docx_without_be_write_repository(env,monkeypatch):
    from docx import Document
    from app.agents.nodes import report
    from app.schemas.erp import QueryColumn,QueryResult
    cfg,_,_,client=env
    query=QueryResult(query_id='real-builder',question='Đếm hồ sơ',columns=[QueryColumn(name='total',data_type='int',label='Tổng hồ sơ')],
        rows=[[2]],row_count=1,truncated=False,schema_version='s',policy_version='p',source_tables=['public.Hrm_EmployeeProfile'])
    async def fetch(question):return query
    monkeypatch.setattr(report,'query_erp',fetch)
    @ai_outputs.tracked_workflow('Aggregate')
    async def generate(request):
        state={'request':request,'inputs':{},'params':{'ky':'2026-11','thang':11,'nam':2026,'compare_to':'2026-10','ma_don_vi':[]}}
        for node in (report.gather_data_node,report.render_node,report.validate_node,report.export_node):state.update(await node(state))
        return {**state,'template':''}
    result=await generate('Đếm hồ sơ tháng 11/2026')
    file=Path(cfg.be_task_artifact_dir)/result['artifact']['name']
    doc=Document(file)
    assert doc.tables[-1].cell(1,0).text=='2'
    assert result['sources'][0]['query_id']=='real-builder'
    assert (await client.get(f"/api/tasks/{result['ai_task_id']}/result")).content==file.read_bytes()


async def test_file_export_uses_actual_be_task_kind_and_permission(env,monkeypatch):
    cfg,context,who,_=env
    def verify(task,user,tenant,kind,**kwargs):
        assert kind in {None,'TaskExtract'}
        return {'TaskType':'TaskExtract'}
    monkeypatch.setattr('app.services.knowledge_db.verify_task',verify)
    user=replace(who,permissions=frozenset({'Ai.TaskExtract'}))
    monkeypatch.setattr('app.services.knowledge_db.find_access',lambda *a:user)
    path=Path(cfg.output_dir)/'export__t2.docx';path.write_bytes(b'export')
    with use_principal(Principal(2,'11','be',user)),activate_context(context.model_copy(update={'task_id':41})):
        result=await ai_outputs.register_file(path)
    row=DeliveryState().owned(result['ai_task_id'],2,11)
    assert row['kind']=='TaskExtract' and result['erp_task_id']==41


async def test_be_mode_cannot_open_legacy_write_engine_even_with_old_url(env,monkeypatch):
    from app.db import ai_session
    cfg,*_=env
    cfg.ai_database_url='mssql+aioodbc://not-used'
    monkeypatch.setattr(ai_session,'create_async_engine',lambda *a,**kw:pytest.fail('legacy DB reached'))
    assert not ai_session.enabled()
    with pytest.raises(ai_session.AINotConfigured):ai_session.get_engine()
    with pytest.raises(ai_session.AINotConfigured):await ai_session.tables()


async def test_changed_business_permissions_block_old_result_download(env):
    cfg,_,who,client=env
    result=await export_function(cfg)('report')
    changed=replace(who,permissions=who.permissions|{'Hrm.EmployeeProfile.View'})
    with use_principal(Principal(2,'11','be',changed)):
        response=await client.get(f"/api/tasks/{result['ai_task_id']}")
        assert response.status_code==403
        with pytest.raises(HTTPException) as error:await output_file_response(result['artifact']['name'])
        assert error.value.status_code==403


async def test_nested_workflow_still_requires_its_function_permission(env):
    called=False
    @ai_outputs.tracked_workflow('Slide')
    async def slide():
        nonlocal called
        called=True
        return {}
    @ai_outputs.tracked_workflow('Aggregate')
    async def parent(request):return await slide()
    with pytest.raises(HTTPException):await parent('report')
    assert not called


async def test_delete_json_only_output_also_revokes_result(env):
    _,_,_,client=env
    @ai_outputs.tracked_workflow('Summarize')
    async def summarize():return {'summary':'private summary'}
    result=await summarize();task=result['ai_task_id']
    assert not (await client.get(f'/api/tasks/{task}')).json()['output_deleted']
    assert (await client.delete(f'/api/tasks/{task}/output')).status_code==204
    assert (await client.get(f'/api/tasks/{task}/result')).status_code==404
    assert (await client.get(f'/api/tasks/{task}')).json()['result'] is None


async def test_validation_failure_keeps_details_and_422_through_delivery(env):
    from app.services.integration_errors import IntegrationError,envelope
    cfg,context,who,client=env
    issue={'stage':'slide_outline','issues':[{'type':'number_source_mismatch',
        'location':'Slide 2, tiêu đề','numbers':['73'],'source_ids':['P01']}]}
    @ai_outputs.tracked_workflow('Aggregate')
    async def generate(request):
        raise IntegrationError('VALIDATION_FAILED','Chưa lập được nội dung có nguồn hợp lệ',
            422,details=issue)
    with pytest.raises(IntegrationError) as exc:
        await generate('test')
    assert exc.value.status==422
    assert envelope(exc.value,'rid')['error']['details']==issue
    with DeliveryState().connect() as db:
        row=dict(db.execute('SELECT * FROM jobs ORDER BY id DESC LIMIT 1').fetchone())
    assert row['status']=='Failed' and row['error_code']=='VALIDATION_FAILED'
    detail=(await client.get('/api/tasks/'+str(row['id']))).json()
    assert detail['result']['validation']==issue


@pytest.mark.parametrize('code,status', [('MODEL_ERROR',502),('TIMEOUT',504)])
async def test_dependency_errors_survive_delivery(env,code,status):
    from app.services.integration_errors import IntegrationError
    @ai_outputs.tracked_workflow('Aggregate')
    async def generate(request):
        raise IntegrationError(code,'Lỗi phụ thuộc khi kiểm chứng',status)
    with pytest.raises(IntegrationError) as exc:
        await generate('test')
    assert exc.value.status == status
    with DeliveryState().connect() as db:
        row=dict(db.execute('SELECT * FROM jobs ORDER BY id DESC LIMIT 1').fetchone())
    assert row['status']=='Failed' and row['error_code']==code


async def test_missing_draft_reason_persisted_and_polled(env,monkeypatch):
    cfg,context,who,client=env
    who=replace(who,permissions=who.permissions|{'Ai.ReportDrafting'})
    monkeypatch.setattr('app.services.knowledge_db.find_access',lambda *a:who)
    @ai_outputs.tracked_workflow('Draft')
    async def generate(request):
        return {'request':request,'missing_input':['Mẫu SQL và phiên bản đang công bố'],'error':''}
    with use_principal(Principal(2,'11','be',who)):
        result=await generate('Báo cáo')
        assert result['incomplete'] and result['reason_code']=='MISSING_INPUT'
        row=DeliveryState().owned(result['ai_task_id'],2,11)
        stored=json.loads(row['result'])
        assert stored['reason']==result['reason']
        detail=(await client.get('/api/tasks/'+str(row['id']))).json()
        assert detail['result']['reason']==result['reason']
        # Old jobs are enriched on read without rewriting their stored payload.
        with DeliveryState().connect() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?',(json.dumps({'missing_input':['mẫu']}),row['id']))
        old=delivery.public(DeliveryState().owned(row['id'],2,11),True)
        assert old['result']['reason_code']=='MISSING_INPUT'


async def test_summary_token_limit_keeps_502_and_model_error_through_delivery(env,monkeypatch):
    from app.agents.graph import run_summary_workflow
    from app.agents.nodes import summarization
    from app.services.llm import LLMOutputLimitError
    from app.services.integration_errors import IntegrationError
    cfg,context,who,client=env
    from app.services.storage import save_upload
    source=save_upload(b'Noi dung','source.txt')
    async def fail(*args,**kwargs):raise LLMOutputLimitError('limit')
    monkeypatch.setattr(summarization,'summarize',fail)
    with pytest.raises(IntegrationError) as exc:
        await run_summary_workflow(str(source.path),source.name)
    assert exc.value.status==502 and exc.value.code=='MODEL_ERROR'
    assert 'hạn mức' in exc.value.message
    with DeliveryState().connect() as db:
        row=dict(db.execute('SELECT * FROM jobs ORDER BY id DESC LIMIT 1').fetchone())
    assert row['status']=='Failed' and row['error_code']=='MODEL_ERROR'


async def test_summary_validation_keeps_422_in_be_mode(env,monkeypatch):
    from app.agents.graph import run_summary_workflow
    from app.agents.nodes import summarization
    from app.services.integration_errors import IntegrationError
    from app.services.storage import save_upload
    source=save_upload(b'Noi dung','source.txt')
    async def fail(*args,**kwargs):raise ValueError('sensitive internal source text')
    monkeypatch.setattr(summarization,'summarize',fail)
    with pytest.raises(IntegrationError) as exc:await run_summary_workflow(str(source.path),source.name)
    assert exc.value.status==422 and exc.value.code=='VALIDATION_FAILED'
    assert 'sensitive' not in exc.value.message


async def test_multiple_sources_are_pinned_and_restored_without_internal_paths(env):
    cfg,context,who,client=env
    from app.services.storage import save_upload
    first=save_upload(b'First report','first.txt');second=save_upload(b'Second report','second.txt')
    from app.schemas.reports import AggregateRequest
    parsed=AggregateRequest(request='Compare',file_ids=[first.file_id,second.file_id])
    assert len(parsed.file_ids)==2
    @ai_outputs.tracked_workflow('Aggregate')
    async def report(request,file_ids=None,file_id='',**kwargs):
        assert len(file_ids)==2 and all(Path(p).exists() for p in file_ids)
        output=Path(cfg.output_dir)/'combined__t2.docx';output.write_bytes(b'test')
        return dict(output_path=str(output),refs=[{'file_id':p,'text':'Source'} for p in file_ids])
    result=await report('Compare',file_ids=parsed.file_ids)
    assert {ref['file_id'] for ref in result['refs']}=={first.file_id,second.file_id}
    assert '_source_files' not in result
    with DeliveryState().connect() as db:
        params=json.loads(db.execute('SELECT parameters FROM jobs ORDER BY id DESC LIMIT 1').fetchone()[0])
    assert len(params['_source_files'])==2


async def test_multiple_sources_reject_other_users_upload(env):
    from dataclasses import replace
    from app.services.storage import save_upload,StorageError
    cfg,context,who,client=env
    first=save_upload(b'A','first.txt')
    other=replace(who,user_id=12)
    with use_principal(Principal(2,'12','be',other)):
        second=save_upload(b'B','private.txt')
    with pytest.raises(StorageError):delivery.pin_file({'file_ids':[first.file_id,second.file_id]})


async def test_multiple_source_worker_checks_every_checksum(env,monkeypatch):
    from app.services.storage import save_upload
    cfg,context,who,client=env
    first=save_upload(b'A','first.txt');second=save_upload(b'B','second.txt')
    submitted=await delivery.submit('Aggregate',{'request':'Compare','nguon':'tai_lieu','file_ids':[first.file_id,second.file_id]})
    state=DeliveryState();row=state.claim(submitted['task_id'])
    params=json.loads(row['parameters'])
    Path(params['_source_files'][1]['_source_path']).write_bytes(b'tampered')
    from app.services import task_queue
    monkeypatch.setattr(task_queue,'runner',lambda *a:AsyncMock())
    with pytest.raises(ValueError,match='toàn vẹn'):await delivery._execute(row)
