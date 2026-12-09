"""Module E source planning/evidence validation and E -> F delivery."""
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from docx import Document
import pytest

from test_report_delivery import env
from app.core.request_context import activate_context
from app.schemas.report_research import Calculation,ResearchDraft,ExtractedFact
from app.services import report_research as research,report_delivery as delivery
from app.services.delivery_state import DeliveryState
from app.rag.converter import LoadedDocument

TEXT='Đơn vị A, tháng 11/2026. Quân số: 20 người.'


def plan(source='file',**kw):
    return dict(subject='Báo cáo nhân sự',period='tháng 11/2026',scope='Đơn vị A',
        requests=[dict(source=source,question='Quân số Đơn vị A tháng 11/2026',purpose='Quân số',exhaustive=True)],**kw)


def extraction():
    return {'facts':[dict(evidence_id='s1',label='Quân số',value='20',raw_value='20',unit='người',
        entity='Đơn vị A',period='tháng 11/2026',quote=TEXT)]}


def draft(**kw):
    return dict(title='Báo cáo nhân sự',sections=[dict(title='Kết quả công tác',
        claims=[dict(text=TEXT,evidence_ids=['s1'],mode='quote')],fact_ids=['f1'])],**kw)


def model(monkeypatch,responses):
    calls=[]
    async def ask(schema,task,data,**kw):
        calls.append((schema.__name__,data))
        response=responses[schema.__name__]
        if isinstance(response,list):response=response.pop(0)
        if callable(response):response=response(data)
        return schema.model_validate(response)
    monkeypatch.setattr(research,'ask',ask)
    return calls


@pytest.fixture
async def file_env(env,monkeypatch):
    cfg,context,who,client=env
    file=Path(cfg.upload_dir)/'report.txt';file.write_text(TEXT)
    from app.services.storage import register_upload,FileRef
    register_upload(FileRef('upload:report.txt',file,'upload'))
    monkeypatch.setattr('app.rag.converter.get_converter',lambda:SimpleNamespace(convert=lambda path:LoadedDocument(path.read_text(),[0])))
    yield env,file


async def test_file_only_answer_docx_and_no_forced_other_sources(file_env,monkeypatch):
    (cfg,_,_,_),file=file_env
    forbidden=AsyncMock(side_effect=AssertionError('unnecessary DB call'))
    monkeypatch.setattr('app.services.erp_discovery.query_erp',forbidden)
    calls=model(monkeypatch,{'ResearchPlan':plan(),'Extraction':extraction(),'ResearchDraft':draft(),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    result=await research.run('Báo cáo quân số tháng 11/2026',file_id='upload:report.txt')
    assert result['validation']['status']=='passed' and result['data']['facts'][0]['value']=='20'
    assert result['coverage'][0]['complete']
    assert result['refs'][0]['file_id']=='upload:report.txt'
    doc=Document(result['output_path'])
    for paragraph in [p for s in result['sections'] for p in s['paragraphs']]:
        assert paragraph in result['final_answer']
        assert paragraph in '\n'.join(p.text for p in doc.paragraphs)
    assert [c[0] for c in calls]==['ResearchPlan','Extraction','ResearchDraft','EvidenceReview']
    forbidden.assert_not_awaited()


async def test_new_graph_runs_research_and_background_f_publishes_docx(file_env,monkeypatch):
    (cfg,context,_,client),_=file_env
    model(monkeypatch,{'ResearchPlan':plan(),'Extraction':extraction(),'ResearchDraft':draft(),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    accepted=await client.post('/api/tasks',json={'kind':'Aggregate','parameters':{
        'request':'Báo cáo quân số tháng 11/2026','file_id':'upload:report.txt'}})
    assert accepted.status_code==202,accepted.text
    row=DeliveryState().claim();await delivery.execute(row)
    detail=(await client.get(f"/api/tasks/{row['id']}")).json()
    assert detail['status']=='Completed' and detail['progress']==100
    result=detail['result']
    assert result['final_answer'] and result['sources'][0]['file_id']=='upload:report.txt'
    assert cfg.upload_dir not in result['final_answer'] and cfg.output_dir not in str(result)
    assert result['download_url'].startswith('/api/reports/download/task-')
    downloaded=await client.get(f"/api/tasks/{row['id']}/result")
    assert downloaded.status_code==200 and downloaded.content[:2]==b'PK'
    assert Document(Path(cfg.be_task_artifact_dir)/result['artifact']['name']).paragraphs


async def test_missing_period_is_clarification_without_file_or_db(env,monkeypatch):
    _,context,_,client=env
    model(monkeypatch,{'ResearchPlan':dict(subject='Quân số',clarification='Bạn cần kỳ báo cáo nào?')})
    from app.agents.graph import run_aggregate_workflow
    result=await run_aggregate_workflow('Báo cáo quân số',doc_ids=['sql:17'])
    assert result['missing_input']==['Bạn cần kỳ báo cáo nào?'] and result['download_url']==''
    task=(await client.get(f"/api/tasks/{result['ai_task_id']}")).json()
    assert task['status']=='Cancelled' and task['stage']=='needs_input'
    assert task['result']['clarification_questions']
    assert not list(Path(env[0].be_task_artifact_dir).glob('*'))


async def test_knowledge_exhaustive_uses_all_authorized_chunks(env,monkeypatch):
    _,context,_,_=env
    model(monkeypatch,{'ResearchPlan':plan('knowledge'),'Extraction':extraction(),'ResearchDraft':draft(),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    calls=[]
    async def scroll(doc):
        calls.append(doc)
        return [dict(text=TEXT,chunk_index=0,page=2)]
    monkeypatch.setattr('app.rag.vectorstore.get_vector_store',lambda:SimpleNamespace(scroll_document=scroll))
    monkeypatch.setattr('app.services.retrieval_scope.allowed_metadata',lambda ids:{d:{'chunk_count':1} for d in ids})
    result=await research.run('Tổng hợp tài liệu đã chọn',doc_ids=['sql:17','sql:99'])
    assert calls==['sql:17'] and result['coverage'][0]['complete']
    assert all(ref.get('doc_id','sql:17')=='sql:17' for ref in result['refs'])


async def test_knowledge_over_budget_does_not_silently_use_topk(env,monkeypatch):
    cfg,_,_,_=env;cfg.report_research_max_documents=1
    model(monkeypatch,{'ResearchPlan':plan('knowledge')})
    result=await research.run('Tổng hợp tất cả tài liệu',doc_ids=['sql:17','sql:25'])
    assert result['missing_input'] and not result['output_path']


def test_numeric_fact_must_bind_label_value_and_unit_not_number_elsewhere():
    from app.services.report_research import source_fact_bound
    wrong=ExtractedFact(**{**extraction()['facts'][0],'raw_value':'11','value':'11'})
    assert not source_fact_bound(wrong)
    assert source_fact_bound(ExtractedFact(**extraction()['facts'][0]))
    with pytest.raises(ValueError):research.normalized_number('1.234')


def test_math_rejects_duplicate_populations_conflicts_and_zero_division():
    def fact(i,entity,value):
        return dict(id=i,evidence_id=i,label='Quân số',value=value,unit='người',period='2026-11',entity=entity,
            origin='database',identity=['q',i,'quantity'],equivalence_key=['quân số','người',entity,'2026-11'])
    facts={'f1':fact('f1','A','20'),'f2':fact('f2','B','10')}
    spec=Calculation(id='c1',label='Tổng quân số',operation='sum',operands=['f1','f2'])
    assert research.compute([spec],facts,[])['c1']['value']=='30'
    facts['f2']['equivalence_key']=facts['f1']['equivalence_key']
    with pytest.raises(ValueError):research.compute([spec],facts,[])
    facts['f2']=fact('f2','B','0')
    with pytest.raises(ValueError):research.compute([spec.model_copy(update={'operation':'percentage'})],facts,[])
    with pytest.raises(ValueError):research.compute([spec],facts,[{'fact_ids':['f1']}])


def test_summary_numeric_invention_and_bad_citations_rejected():
    r=research.Research('report',[],'',{});r.add('file',TEXT,{'file_id':'upload:x'},True)
    invalid=ResearchDraft(title='Báo cáo',sections=[{'title':'Kết quả','claims':[{'text':'Quân số là 999 người','evidence_ids':['s1']}]}])
    with pytest.raises(ValueError):research.validate_draft(invalid,r,[])
    invalid.sections[0].claims[0].text='Có chuyển biến'
    invalid.sections[0].claims[0].evidence_ids=['s999']
    with pytest.raises(ValueError):research.validate_draft(invalid,r,[])


async def test_model_cannot_choose_database_without_available_rights(file_env,monkeypatch):
    model(monkeypatch,{'ResearchPlan':plan('database')})
    result=await research.run('report',file_id='upload:report.txt')
    assert result['missing_input'] and not result['output_path']


async def setup_db(env,monkeypatch,rows=None,truncated=False):
    from dataclasses import replace
    from app.core.context import Principal,use_principal
    from app.schemas.erp import QueryColumn,QueryResult
    cfg,context,who,client=env
    cfg.erp_database_url='postgresql+psycopg://not-used'
    cfg.erp_postgres_policy_file=str(Path(__file__).parents[1]/'config/erp_sql_policy.postgres.json')
    user=replace(who,permissions=who.permissions|{'Ai.DataSource.HumanResource'})
    result=QueryResult(query_id='q1',question='Quân số tháng 11/2026',columns=[
        QueryColumn(name='entity',data_type='text',label='Đơn vị'),
        QueryColumn(name='quantity',data_type='int',label='Quân số',unit='người')],
        rows=rows if rows is not None else [['Đơn vị A',20]],row_count=len(rows) if rows is not None else 1,truncated=truncated,
        schema_version='s',policy_version='p',source_tables=['public.Hrm_EmployeeProfile'],
        conditions=['TenantId = :__erp_tenant'])
    fetch=AsyncMock(return_value=result)
    monkeypatch.setattr('app.services.erp_discovery.query_erp',fetch)
    return user,fetch


async def test_database_only_full_table_and_bound_fact(env,monkeypatch):
    from app.core.context import Principal,use_principal
    user,fetch=await setup_db(env,monkeypatch)
    model(monkeypatch,{'ResearchPlan':plan('database'),
        'ResearchDraft':dict(title='Báo cáo',sections=[dict(title='Quân số',fact_ids=['f1'])]),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    with use_principal(Principal(2,'11','be',user)):
        result=await research.run('Quân số tháng 11/2026')
    assert result['data']['facts'][0]['value']=='20' and result['coverage'][0]['complete']
    assert result['data']['queries'][0]['query_id']=='q1'
    assert any(s['table'] for s in result['sections'])
    assert 'Quân số Đơn vị A tháng 11/2026' in fetch.call_args.args[0]


async def test_mixed_sources_keep_conflicts_and_never_sum_them(file_env,monkeypatch):
    from app.core.context import Principal,use_principal
    env,_=file_env
    user,_=await setup_db(env,monkeypatch,rows=[['Đơn vị A',21]])
    combined=plan();combined['requests']+=plan('database')['requests']
    model(monkeypatch,{'ResearchPlan':combined,'Extraction':extraction(),
        'ResearchDraft':dict(title='Báo cáo',sections=[dict(title='Quân số cần đối chiếu',fact_ids=['f1','f2'])]),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    with use_principal(Principal(2,'11','be',user)):
        result=await research.run('Đối chiếu quân số tháng 11/2026',file_id='upload:report.txt')
    assert result['has_discrepancy'] and result['discrepancies'][0]['values']==['21','20']
    assert 'chưa xác định nguồn ưu tiên' in result['final_answer']
    assert not result['data']['calculations']


async def test_file_insufficient_then_planner_requests_database(file_env,monkeypatch):
    from app.core.context import Principal,use_principal
    env,_=file_env
    user,fetch=await setup_db(env,monkeypatch)
    calls=model(monkeypatch,{'ResearchPlan':[plan(),plan('database')],'Extraction':extraction(),
        'ResearchDraft':[draft(),dict(title='Báo cáo',sections=[dict(title='Kết quả',fact_ids=['f1','f2'])])],
        'EvidenceReview':[dict(supported=True,sufficient=False,missing=['Cần đối chiếu dữ liệu nghiệp vụ']),
                          dict(supported=True,sufficient=True)]})
    with use_principal(Principal(2,'11','be',user)):
        result=await research.run('Đối chiếu quân số tháng 11/2026',file_id='upload:report.txt')
    assert result['output_path'] and fetch.await_count==1
    assert len([c for c in calls if c[0]=='ResearchPlan'])==2


async def test_truncated_sql_does_not_become_report(env,monkeypatch):
    from app.core.context import Principal,use_principal
    user,_=await setup_db(env,monkeypatch,truncated=True)
    model(monkeypatch,{'ResearchPlan':plan('database')})
    with use_principal(Principal(2,'11','be',user)):
        result=await research.run('Danh sách nhân sự tháng 11/2026')
    assert result['missing_input'] and not result['output_path']


async def test_empty_database_is_not_invented_zero(env,monkeypatch):
    from app.core.context import Principal,use_principal
    user,_=await setup_db(env,monkeypatch,rows=[])
    model(monkeypatch,{'ResearchPlan':plan('database'),
        'ResearchDraft':dict(title='Báo cáo',sections=[dict(title='Kết quả tra cứu',claims=[
            dict(text='Không có dòng phù hợp với truy vấn.',mode='quote',evidence_ids=['s1'])])]),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    with use_principal(Principal(2,'11','be',user)):
        result=await research.run('Liệt kê hồ sơ tháng 11/2026')
    assert result['output_path'] and result['data']['facts']==[] and result['data']['queries'][0]['rows']==[]
    assert 'Không có dòng' in result['final_answer']


async def test_semantic_reviewer_rejects_unbacked_text_after_bounded_repairs(file_env,monkeypatch):
    model(monkeypatch,{'ResearchPlan':plan(),'Extraction':extraction(),'ResearchDraft':draft(),
        'EvidenceReview':dict(supported=False,sufficient=True,issues=['Lời kết luận chưa có bằng chứng'])})
    result=await research.run('Báo cáo tháng 11/2026',file_id='upload:report.txt')
    assert result['missing_input'] and not result['output_path']


async def test_reasoning_and_prompt_injection_do_not_become_report(file_env,monkeypatch):
    from app.schemas.report_research import ResearchPlan
    monkeypatch.setattr(research,'get_llm',lambda:SimpleNamespace(chat_json=AsyncMock(return_value={
        'subject':'<think>secret</think>Báo cáo','requests':[]})))
    with pytest.raises(ValueError):await research.ask(ResearchPlan,'test',{})


def test_plain_text_has_no_fabricated_page_number():
    assert list(research.blocks('Text without pagination'))==[('Text without pagination',None)]


async def test_agent_report_branch_exposes_answer_and_typed_refs(file_env,monkeypatch):
    from app.agents.graph import report_branch
    from app.schemas.common import ReferenceModel
    model(monkeypatch,{'ResearchPlan':plan(),'Extraction':extraction(),'ResearchDraft':draft(),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    result=await report_branch({'file_id':'upload:report.txt'},'Quân số tháng 11/2026')
    assert '[1]' in result['answer'] and '[s1]' not in result['answer']
    assert result['result']['download_url']
    assert ReferenceModel.model_validate(result['refs'][0]).locator['file_id']=='upload:report.txt'


async def test_long_file_ranked_context_is_marked_partial(file_env,monkeypatch):
    env,path=file_env;cfg=env[0];cfg.report_research_file_full_chars=10
    class Source:
        def __init__(self,ref):pass
        async def __aenter__(self):return self
        async def __aexit__(self,*a):pass
        async def retrieve(self,*a):return [{'text':TEXT,'locator':{'chunk_index':3}}]
    monkeypatch.setattr('app.services.report_sources.ReportSource',Source)
    p=plan();p['requests'][0]['exhaustive']=False
    model(monkeypatch,{'ResearchPlan':p,'Extraction':extraction(),'ResearchDraft':draft(),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    result=await research.run('Tóm tắt nội dung liên quan quân số',file_id='upload:report.txt')
    assert result['coverage'][0]['complete'] is False and result['warnings']


def test_markdown_fact_binds_exact_column_and_row():
    quote='| Đơn vị | Kỳ | Quân số (người) |\n|---|---|---|\n|Đơn vị A|11/2026|20|'
    candidate=ExtractedFact(evidence_id='s1',label='Quân số',raw_value='20',value='20',unit='người',entity='Đơn vị A',period='11/2026',quote=quote)
    assert research.source_fact_bound(candidate)
    assert not research.source_fact_bound(candidate.model_copy(update={'label':'Kỳ'}))


async def test_role_context_never_opens_database_permission(env):
    cfg,context,_,_=env
    cfg.erp_database_url='postgresql+psycopg://not-used'
    cfg.erp_postgres_policy_file=str(Path(__file__).parents[1]/'config/erp_sql_policy.postgres.json')
    with activate_context(context.model_copy(update={'roles':('Admin',)})):
        r=research.Research('report',[],'',{})
        assert 'database' not in research.available_sources(r)


async def test_personal_repository_selector_only_narrows_be_whitelist(env,monkeypatch):
    model_plan=plan('knowledge');model_plan['requests'][0].update(partition_types=['Personal'],own_personal=True)
    model(monkeypatch,{'ResearchPlan':model_plan,'Extraction':extraction(),'ResearchDraft':draft(),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    monkeypatch.setattr('app.services.retrieval_scope.allowed_metadata',lambda ids:{d:{
        'chunk_count':1,'partition_type':'Personal','owner_user_id':11 if d=='sql:17' else 12} for d in ids})
    calls=[]
    async def scroll(doc):
        calls.append(doc);return [{'text':TEXT,'chunk_index':0}]
    monkeypatch.setattr('app.rag.vectorstore.get_vector_store',lambda:SimpleNamespace(scroll_document=scroll))
    result=await research.run('Tổng hợp kho cá nhân của tôi',doc_ids=['sql:17','sql:25','sql:99'])
    assert result['output_path'] and calls==['sql:17']


async def test_postgres_research_to_background_delivery_with_real_query(env,monkeypatch):
    import os
    from contextlib import contextmanager
    from dataclasses import replace
    from sqlalchemy import create_engine,text
    from sqlalchemy.engine import make_url
    from app.core.context import Principal,use_principal
    from app.services.erp_discovery import get_sql_engine
    from test_erp_discovery import Model,response
    url=os.environ.get('TEST_POSTGRES_URL')
    if not url:pytest.skip('TEST_POSTGRES_URL is a disposable local PostgreSQL database')
    if make_url(url).database!='module_d':pytest.fail('Disposable module_d database only')
    cfg,context,who,client=env
    cfg.erp_database_url=url
    cfg.erp_postgres_policy_file=str(Path(__file__).parents[1]/'config/erp_sql_policy.postgres.json')
    cfg.erp_postgres_semantic_file='';cfg.erp_schema_file=str(Path(cfg.upload_dir)/'schema.json')
    cfg.erp_sql_log_dir=str(Path(cfg.upload_dir)/'sql_logs')
    user=replace(who,permissions=who.permissions|{'Ai.DataSource.HumanResource'})
    monkeypatch.setattr('app.services.knowledge_db.find_access',lambda *a:user)
    engine=create_engine(url)
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "Hrm_EmployeeProfile" ("Id" int,"TenantId" int,"IsDeleted" boolean)'))
        connection.execute(text('INSERT INTO "Hrm_EmployeeProfile" VALUES (1,2,false),(2,2,false),(3,3,false)'))
    sql_model=Model(response('SELECT COUNT(*) AS total FROM "Hrm_EmployeeProfile"'))
    @contextmanager
    def sql_client(**kwargs):yield sql_model
    monkeypatch.setattr('app.services.erp_discovery.OpenAI',sql_client)
    model(monkeypatch,{'ResearchPlan':plan('database'),
        'ResearchDraft':dict(title='Báo cáo',sections=[dict(title='Kết quả truy vấn',fact_ids=['f1'])]),
        'EvidenceReview':dict(supported=True,sufficient=True)})
    get_sql_engine.cache_clear()
    try:
        with use_principal(Principal(2,'11','be',user)):
            accepted=await client.post('/api/tasks',json={'kind':'Aggregate','parameters':{'request':'Đếm hồ sơ tháng 11/2026'}})
            assert accepted.status_code==202,accepted.text
            row=DeliveryState().claim();await delivery.execute(row)
            detail=(await client.get(f"/api/tasks/{row['id']}")).json()
            assert detail['status']=='Completed'
            assert detail['result']['data']['queries'][0]['rows']==[[2]]
            assert detail['result']['sources'][0]['query_id']
            assert (await client.get(f"/api/tasks/{row['id']}/result")).content[:2]==b'PK'
    finally:
        get_sql_engine().dispose();get_sql_engine.cache_clear()
        with engine.begin() as connection:connection.execute(text('DROP TABLE "Hrm_EmployeeProfile"'))
        engine.dispose()


async def test_upload_ownership_and_same_filename_cannot_cross_users(env):
    from dataclasses import replace
    from app.core.context import Principal,use_principal
    from app.services import storage
    cfg,context,who,_=env
    first=storage.save_upload(b'owner A','same.txt')
    assert storage.owned_upload(storage.resolve(first.file_id)).path==first.path
    with use_principal(Principal(2,'12','be',replace(who,user_id=12))):
        second=storage.save_upload(b'owner B','same.txt')
        assert first.file_id!=second.file_id
        with pytest.raises(storage.StorageError):storage.owned_upload(storage.resolve(first.file_id))
    assert first.path.read_bytes()==b'owner A'
    ref=storage.save_upload(b'long','a'*240+'.txt')
    assert storage.resolve(ref.file_id).path==ref.path


async def test_explicit_database_source_without_permission_is_403(env,monkeypatch):
    from app.services.integration_errors import IntegrationError
    cfg,_,_,_=env;cfg.erp_database_url='postgresql+psycopg://not-used'
    cfg.erp_postgres_policy_file=str(Path(__file__).parents[1]/'config/erp_sql_policy.postgres.json')
    monkeypatch.setattr(research,'ask',AsyncMock(side_effect=AssertionError('planner must not run')))
    with pytest.raises(IntegrationError) as exc:await research.run('Số cán bộ',nguon='csdl')
    assert exc.value.status==403 and exc.value.code=='PERMISSION_DENIED'


@pytest.mark.parametrize('code,status',[('MODEL_UNREACHABLE',502),('PERMISSION_DENIED',403),('NO_CONTEXT',422)])
async def test_database_errors_are_not_missing_input(env,monkeypatch,code,status):
    from app.core.context import Principal,use_principal
    from app.services.integration_errors import IntegrationError
    cfg,_,_,_=env
    user,fetch=await setup_db(env,monkeypatch)
    error=IntegrationError(code,'Nguồn CSDL chưa hỗ trợ dữ liệu tài sản' if code=='NO_CONTEXT' else 'Lỗi nguồn',status)
    fetch.side_effect=error
    model(monkeypatch,{'ResearchPlan':plan('database')})
    with use_principal(Principal(2,'11',access=user)),pytest.raises(IntegrationError) as exc:
        await research.run('Số cán bộ',nguon='csdl')
    assert exc.value is error


async def test_explicit_database_source_does_not_read_attachments(file_env,monkeypatch):
    from app.core.context import Principal,use_principal
    from app.services.integration_errors import IntegrationError
    env,file=file_env;user,fetch=await setup_db(env,monkeypatch)
    monkeypatch.setattr(research,'load_attachment',AsyncMock(side_effect=AssertionError('file must not be read')))
    async def check(r,op):
        assert op.source=='database' and r.file_id=='' and r.doc_ids==[]
        raise IntegrationError('NO_CONTEXT','test finished before generation',422)
    monkeypatch.setattr(research,'gather_database',check)
    monkeypatch.setattr(research,'ask',AsyncMock(side_effect=AssertionError('planner must not run')))
    with use_principal(Principal(2,'11',access=user)),pytest.raises(IntegrationError):
        await research.run('Số cán bộ',file_id='upload:report.txt',nguon='csdl')


def test_aggregate_source_schema_defaults_and_rejects_unknown_source():
    from app.schemas.reports import AggregateRequest
    from pydantic import ValidationError
    assert AggregateRequest(request='report').nguon=='auto'
    assert AggregateRequest(request='report',nguon='csdl').model_dump()['nguon']=='csdl'
    with pytest.raises(ValidationError):AggregateRequest(request='report',nguon='arbitrary')


async def test_database_quote_repair_uses_bound_facts_without_weakening_citations(env,monkeypatch):
    from app.core.context import Principal,use_principal
    user,fetch=await setup_db(env,monkeypatch)
    bad=dict(title='Báo cáo',sections=[dict(title='Quân số',claims=[dict(
        text='Đơn vị A có quân số 20 người',mode='quote',evidence_ids=['s1'])])])
    good=dict(title='Báo cáo',sections=[dict(title='Quân số',fact_ids=['f1'])])
    calls=model(monkeypatch,{'ResearchPlan':plan('database'),'ResearchDraft':[bad,good],
        'EvidenceReview':dict(supported=True,sufficient=True)})
    with use_principal(Principal(2,'11',access=user)):
        result=await research.run('Quân số hiện tại',nguon='csdl')
    drafts=[data for name,data in calls if name=='ResearchDraft']
    assert result['output_path'] and result['data']['facts'][0]['value']=='20'
    assert len(drafts)==2 and 'nguyên văn' in drafts[1]['feedback']['validation_error']


@pytest.mark.parametrize('supported',[True,False])
async def test_sql_prose_mode_normalization_still_requires_semantic_review(env,monkeypatch,supported):
    from app.core.context import Principal,use_principal
    user,_=await setup_db(env,monkeypatch)
    value=dict(title='Báo cáo',sections=[dict(title='Thống kê',fact_ids=['f1'],claims=[dict(
        text='Bảng tổng hợp trình bày số liệu nhân sự theo đơn vị',mode='quote',evidence_ids=['s1'])])])
    calls=model(monkeypatch,{'ResearchPlan':plan('database'),'ResearchDraft':value,
        'EvidenceReview':dict(supported=supported,sufficient=supported,issues=[] if supported else ['Diễn giải chưa đủ căn cứ'])})
    with use_principal(Principal(2,'11',access=user)):
        result=await research.run('Thống kê hiện tại',nguon='csdl')
    assert any(name=='EvidenceReview' and data['draft']['sections'][0]['claims'][0]['mode']=='summary' for name,data in calls)
    assert bool(result['output_path'])==supported


async def test_review_issues_override_supported_flag_and_numeric_feedback_reaches_repair(env,monkeypatch):
    from app.core.context import Principal,use_principal
    user,_=await setup_db(env,monkeypatch)
    value=dict(title='Báo cáo',sections=[dict(title='Thống kê',fact_ids=['f1'])])
    issue='So sánh 20 với 30 chưa được nguồn hỗ trợ'
    calls=model(monkeypatch,{'ResearchPlan':plan('database'),'ResearchDraft':value,
        'EvidenceReview':[dict(supported=True,sufficient=True,issues=[issue]),dict(supported=True,sufficient=True)]})
    with use_principal(Principal(2,'11',access=user)):
        result=await research.run('Thống kê hiện tại',nguon='csdl')
    drafts=[data for name,data in calls if name=='ResearchDraft']
    assert len(drafts)==2 and drafts[1]['feedback']['issues']==[issue]
    assert result['output_path']
    assert issue not in str(result['sections'])


async def test_current_database_plan_does_not_ask_for_period(env,monkeypatch):
    from app.core.context import Principal,use_principal
    user,_=await setup_db(env,monkeypatch)
    r=research.Research('Số cán bộ theo phòng ban và chức danh hiện tại',[],'',{},source_mode='csdl')
    monkeypatch.setattr(research,'ask',AsyncMock(side_effect=AssertionError('unnecessary planner')))
    with use_principal(Principal(2,'11',access=user)):
        p=await research.plan(r,['database'])
    assert not p.clarification and p.requests[0].source=='database'
    assert r.observed.isoformat() in p.requests[0].question


async def test_requested_month_title_can_export_without_unbound_business_numbers(env,monkeypatch):
    from app.core.context import Principal,use_principal
    user,_=await setup_db(env,monkeypatch)
    value=dict(title='Báo cáo tháng 12/2026',sections=[dict(title='Kết quả tháng 12/2026',fact_ids=['f1'])])
    model(monkeypatch,{'ResearchDraft':value,'EvidenceReview':dict(supported=True,sufficient=True)})
    with use_principal(Principal(2,'11',access=user)):
        result=await research.run('Tổng hợp cán bộ tháng 12/2026',nguon='csdl')
    assert result['output_path']


async def test_failed_review_keeps_safe_sql_provenance(env,monkeypatch):
    from app.core.context import Principal,use_principal
    user,_=await setup_db(env,monkeypatch)
    model(monkeypatch,{'ResearchPlan':plan('database'),
        'ResearchDraft':dict(title='Báo cáo',sections=[dict(title='Kết quả',fact_ids=['f1'])]),
        'EvidenceReview':dict(supported=False,sufficient=False,missing=['Cần nguồn lịch sử'])})
    with use_principal(Principal(2,'11',access=user)):
        result=await research.run('Báo cáo hiện tại',nguon='csdl')
    assert not result['output_path'] and result['missing_input']
    assert result['sources'][0]['query_id']=='q1' and result['coverage']
    assert 'rows' not in result['data']['queries'][0]
    assert 'lịch sử' in result['final_answer']


@pytest.mark.parametrize('supported',[True,False])
async def test_database_bad_prose_falls_back_to_bound_facts_and_still_reviews(env,monkeypatch,supported):
    from app.core.context import Principal,use_principal
    user,_=await setup_db(env,monkeypatch)
    bad=dict(title='Báo cáo',sections=[dict(title='Quân số',claims=[dict(text='Có 999 người',mode='summary',evidence_ids=['s1'])])])
    calls=model(monkeypatch,{'ResearchPlan':{**plan('database'),'requests':[]},'ResearchDraft':bad,'EvidenceReview':dict(supported=supported,sufficient=supported)})
    with use_principal(Principal(2,'11',access=user)):
        result=await research.run('Quân số hiện tại',nguon='csdl')
    assert bool(result['output_path'])==supported and '999' not in result['final_answer']
    reviews=[data for name,data in calls if name=='EvidenceReview']
    assert len(reviews)==1 and reviews[0]['draft']['sections'][0]['fact_ids']==['f1']
    assert len([1 for name,_ in calls if name=='ResearchDraft'])==2


async def test_mixed_report_does_not_send_attachment_asset_request_to_sql_guard(env,monkeypatch):
    from app.schemas.report_research import SourceRequest
    user,fetch=await setup_db(env,monkeypatch)
    r=research.Research('Tổng hợp nhân sự từ CSDL và tài sản từ file',[],'',{})
    op=SourceRequest(source='database',question='Số cán bộ hiện tại',purpose='Nhân sự')
    await research.gather_database(r,op)
    assert fetch.call_args.args==('Số cán bộ hiện tại',)
