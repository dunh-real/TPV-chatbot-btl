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
    async def labels(data,*args):
        for col in data['columns']:
            col['role']='nhom' if col['data_type']=='text' else 'so'
        return data
    monkeypatch.setattr('app.documents.nhan_cot.gan_nhan_cot',labels)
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


async def test_empty_followup_preserves_first_query_and_does_not_invent_zero(env,monkeypatch):
    from app.schemas.report_research import SourceRequest
    from app.core.context import Principal,use_principal
    user,fetch=await setup_db(env,monkeypatch)
    first=fetch.return_value
    empty=first.model_copy(update={'query_id':'empty-followup','rows':[],'row_count':0})
    fetch.side_effect=[first,empty]
    r=research.Research('Nhân sự tháng này',[],'',{})
    operations=[SourceRequest(source='database',question='Quân số hiện tại',purpose='Quân số'),
        SourceRequest(source='database',question='Biến động trong tháng',purpose='Biến động',required=False)]
    with use_principal(Principal(2,'11',access=user)):
        await research.gather(r,operations,['database'])
    assert len(r.queries)==2 and r.queries[0]['row_count']==1 and r.queries[1]['row_count']==0
    assert len(r.facts)==1 and next(iter(r.facts.values()))['value']=='20'
    assert r.coverage[-1]['status']=='empty' and not r.required_errors
    assert all(c.kwargs['allow_empty'] for c in fetch.await_args_list)
    assert any('không tự diễn giải thành số không' in w for w in r.warnings)


@pytest.mark.parametrize('code,status',[('PERMISSION_DENIED',403),('MODEL_ERROR',502),('TIMEOUT',504)])
async def test_optional_followup_never_downgrades_permission_or_dependency_errors(env,monkeypatch,code,status):
    from app.schemas.report_research import SourceRequest
    from app.services.integration_errors import IntegrationError
    user,fetch=await setup_db(env,monkeypatch)
    r=research.Research('Nhân sự',[],'',{})
    r.add('database','Có dữ liệu đã được phép',{'query_id':'first'},True)
    fetch.side_effect=IntegrationError(code,'Lỗi nguồn',status)
    with pytest.raises(IntegrationError) as exc:
        await research.gather(r,[SourceRequest(source='database',question='Bổ sung',purpose='Bổ sung',required=False)],['database'])
    assert exc.value.code==code and len(r.evidence)==1


async def test_optional_no_matching_discovery_keeps_existing_evidence(env,monkeypatch):
    from app.schemas.report_research import SourceRequest
    from app.services.integration_errors import IntegrationError
    _,fetch=await setup_db(env,monkeypatch)
    r=research.Research('Nhân sự',[],'',{})
    r.add('database','Có dữ liệu đã được phép',{'query_id':'first'},True)
    fetch.side_effect=IntegrationError('NO_CONTEXT','Không có dữ liệu phù hợp',422)
    await research.gather(r,[SourceRequest(source='database',question='Bổ sung',purpose='Bổ sung',required=False)],['database'])
    assert len(r.evidence)==1 and not r.required_errors
    assert r.coverage[-1]['status']=='no_data' and r.warnings


def test_needs_input_preserves_safe_query_provenance_and_explicit_state():
    from app.schemas.reports import AggregateResponse
    r=research.Research('Nhân sự',[],'',{})
    r.queries=[{'query_id':'q1','source_tables':['public.Dms_Employee'],'source_columns':['count'],
        'conditions':['tenant scoped'],'row_count':1,'rows':[[20]],'truncated':False}]
    result=research.needs_input('Nhân sự',['Cần làm rõ phạm vi'],research=r)
    public=AggregateResponse(**result)
    assert public.incomplete and public.reason_code=='MISSING_INPUT'
    assert public.final_answer and public.data['queries'][0]['query_id']=='q1'
    assert 'rows' not in public.data['queries'][0]
    assert r.queries[0]['rows']==[[20]]
    assert not public.download_url and not public.output_path


async def test_file_mode_reads_both_files_before_planner_clarification(file_env,monkeypatch):
    env,first=file_env
    cfg,context,who,_=env
    second=Path(cfg.upload_dir)/'second.txt';second.write_text('Đơn vị A, tháng 12/2026. Kết quả: 25 người.')
    from app.services.storage import register_upload,FileRef
    register_upload(FileRef('upload:second.txt',second,'upload'))
    r=research.Research('So sánh hai kỳ',[],'upload:report.txt',{})
    r.source_mode='tai_lieu';r.file_ids=['upload:second.txt']
    await research.load_attachment(r)
    monkeypatch.setattr(research,'ask',AsyncMock(side_effect=AssertionError('No preview-only clarification')))
    p=await research.plan(r,['file'])
    await research.gather(r,p.requests,['file'])
    assert len(r.coverage)==2 and all(c['complete'] for c in r.coverage)
    assert {e.locator['file_id'] for e in r.evidence}=={'upload:report.txt','upload:second.txt'}
    assert any('25 người' in e.text for e in r.evidence)


def test_numeric_subgroups_do_not_create_conflicts(env):
    r=research.Research('Thống kê',[],'',{})
    r.facts={
        'f1':dict(label='Số cán bộ',unit='người',entity='Phòng A; Đại học',period='hiện tại',value='6'),
        'f2':dict(label='Số cán bộ',unit='người',entity='Phòng A; Thạc sĩ',period='hiện tại',value='2')}
    assert research.reconcile(r)==[]


def test_document_does_not_contain_technical_query_provenance(env):
    from app.schemas.report_research import EvidenceReview
    r=research.Research('Nhân sự',[],'',{})
    r.add('database','{"so_luong":20}',{'query_id':'private-query-id','row_index':0},True)
    r.queries=[dict(query_id='private-query-id',question='Nhân sự',columns=[dict(name='so_luong',label='Số cán bộ',unit='người',data_type='int')],rows=[[20]],row_count=1,truncated=False,schema_version='s',policy_version='p',source_tables=['public.PrivateTable'],conditions=['TenantId = secret'],warnings=['SQL đã kiểm tra quyền'])]
    d=ResearchDraft.model_validate(dict(title='Báo cáo',sections=[dict(title='Kết quả',claims=[dict(text='Dữ liệu nhân sự',evidence_ids=['s1'])])]))
    sections,refs,_=research.render_sections(d,r,{},[],EvidenceReview(supported=True,sufficient=True),{'s1'})
    import json
    content=json.dumps(sections,ensure_ascii=False)
    assert 'private-query-id' not in content and 'public.PrivateTable' not in content and 'secret' not in content
    assert 'SQL' not in content
    assert any(x.get('query_id')=='private-query-id' for x in refs)


def test_explicit_fraction_binds_numerator_not_invented_denominator_label():
    c=ExtractedFact(evidence_id='s1',label='hoàn thành',value='44',raw_value='44',unit='nhiệm vụ',
        entity='Đơn vị A',period='tháng 10/2026',quote='Đơn vị A, tháng 10/2026 đã hoàn thành 44/49 nhiệm vụ.')
    assert research.source_fact_bound(c)
    assert not research.source_fact_bound(c.model_copy(update={'raw_value':'49','value':'49','label':'tổng số'}))
    assert research.normalized_number('89,8')==Decimal('89.8')
    with pytest.raises(ValueError):research.normalized_number('1,234')


async def test_invalid_extracted_fact_is_repaired_without_discarding_valid_fact(file_env,monkeypatch):
    env,_=file_env
    r=research.Research('Báo cáo',[],'',{})
    r.add('file',TEXT,{'file_id':'upload:report.txt'},True)
    good=extraction()['facts'][0]
    wrong={**good,'entity':'Không có trong nguồn'}
    calls=model(monkeypatch,{'Extraction':[{'facts':[good,wrong]},{'facts':[good]}]})
    await research.extract(r,'tháng 11/2026')
    assert len(r.facts)==1 and len(calls)==2
    assert calls[1][1]['repair_feedback']


def test_file_title_may_use_evidence_period_but_not_an_unrelated_year():
    r=research.Research('Tổng hợp báo cáo từ file',[],'',{})
    r.add('file','Kết quả tháng 11 năm 2026. Có nội dung báo cáo.',{'file_id':'upload:source.txt'},True)
    d=ResearchDraft.model_validate(dict(title='Báo cáo tháng 11/2026',sections=[dict(title='Kết quả',claims=[dict(text='Có nội dung báo cáo.',mode='quote',evidence_ids=['s1'])])]))
    research.validate_draft(d,r,[])
    d.title='Báo cáo năm 2027'
    with pytest.raises(ValueError):research.validate_draft(d,r,[])


async def test_composer_quote_id_binds_original_text_without_retyping(file_env,monkeypatch):
    env,_=file_env
    r=research.Research('Báo cáo',[],'',{})
    r.add('file',TEXT,{'file_id':'upload:report.txt'},True)
    model(monkeypatch,{'ResearchDraft':dict(title='Báo cáo',sections=[dict(title='Kết quả',claims=[dict(mode='quote',quote_unit_id='q1',evidence_ids=['s1'])])])})
    p=research.ResearchPlan.model_validate(plan())
    d=await research.compose(r,p,[],None)
    assert d.sections[0].claims[0].text in TEXT
    research.validate_draft(d,r,[])


async def test_composer_does_not_drop_long_quote_lines(file_env,monkeypatch):
    env,_=file_env
    r=research.Research('Báo cáo',[],'',{})
    text='a'*6001
    r.add('file',text,{'file_id':'upload:report.txt'},True)
    seen=[]
    def draft_from_context(data):
        seen.extend(data['evidence'][0]['quote_units'])
        return dict(title='Báo cáo',sections=[dict(title='Kết quả',claims=[dict(mode='quote',quote_unit_id='q3',evidence_ids=['s1'])])])
    model(monkeypatch,{'ResearchDraft':draft_from_context})
    await research.compose(r,research.ResearchPlan.model_validate(plan()),[],None)
    assert ''.join(u['text'] for u in seen)==text


def test_confirmed_enum_display_is_config_driven(env,tmp_path,monkeypatch):
    cfg,*_=env
    path=tmp_path/'semantic.yaml';path.write_text('display_columns:\n  level:\n    aliases: [education_level]\n    label: Trình độ\n    role: nhom\n    value_labels:\n      "4": Bậc đã xác nhận A\n')
    monkeypatch.setattr(cfg,'erp_postgres_semantic_file',str(path))
    data={'columns':[{'name':'education_level'}],'rows':[[4],[99]]}
    research.apply_display_metadata(data)
    assert data['columns'][0]['role']=='nhom'
    assert data['rows']==[['Bậc đã xác nhận A'],['Chưa xác định (mã 99)']]


def test_be_confirmed_education_enum_all_codes_and_existing_labels(env,monkeypatch):
    cfg,*_=env
    monkeypatch.setattr(cfg,'erp_postgres_semantic_file',str(Path(__file__).parents[1]/'config/erp_semantic.postgres.yaml'))
    data={'columns':[{'name':'trinh_do_hoc_van'}],
        'rows':[[i] for i in range(7)]+[[99],[None],['Đại học']]}
    research.apply_display_metadata(data)
    assert [row[0] for row in data['rows']]==[
        'Chưa xác định','Trung học phổ thông','Trung cấp','Cao đẳng','Đại học','Thạc sĩ','Tiến sĩ',
        'Chưa xác định (mã 99)',None,'Đại học']
    assert data['columns'][0]['role']=='nhom'
    research.apply_display_metadata(data)
    assert data['rows'][4]==['Đại học']


def test_document_identifier_title_requires_exact_source():
    r=research.Research('Theo báo cáo 458/BC-BTL',[],'',{})
    r.add('file','Báo cáo 458/BC-BTL. Nội dung công tác.',{},True)
    d=ResearchDraft.model_validate(dict(title='Theo Báo cáo 458/BC-BTL',sections=[dict(title='Kết quả',claims=[dict(text='Nội dung công tác.',mode='quote',evidence_ids=['s1'])])]))
    research.validate_draft(d,r,[])
    d.title='Theo Báo cáo 459/BC-BTL'
    with pytest.raises(ValueError):research.validate_draft(d,r,[])


def test_file_tables_and_concise_source_appendix(env):
    from app.schemas.report_research import EvidenceReview
    r=research.Research('Tổng hợp',[],'',{})
    text='Kết quả công tác.\n\n| Cơ quan | Kết quả |\n| --- | --- |\n| A | 17 |\n\nNội dung không được trích.'
    r.add('file',text,{'file_name':'Bao_cao_'+'a'*32+'.docx'},True)
    d=ResearchDraft.model_validate(dict(title='Báo cáo',sections=[dict(title='Kết quả',claims=[dict(text='Kết quả công tác.',mode='quote',evidence_ids=['s1'])])]))
    sections,_,_=research.render_sections(d,r,{},[],EvidenceReview(supported=True,sufficient=True),{'s1'})
    assert any(s.get('table',{}).get('rows')==[['A','17']] for s in sections if s.get('table'))
    appendix=next(s for s in sections if s['id']=='sources')['paragraphs'][0]
    assert 'Nội dung không được trích' not in appendix and '| ---' not in appendix
    assert 'a'*32 not in appendix and 'Bao_cao.docx' in appendix


async def test_quote_units_keep_semicolon_context(file_env,monkeypatch):
    r=research.Research('Báo cáo',[],'',{})
    text='Hoàn thành nhiệm vụ; còn nội dung cần tiếp tục.'
    r.add('file',text,{},True)
    model(monkeypatch,{'ResearchDraft':dict(title='Báo cáo',sections=[dict(title='Kết quả',claims=[dict(mode='quote',quote_unit_id='q1',evidence_ids=['s1'])])])})
    d=await research.compose(r,research.ResearchPlan.model_validate(plan()),[])
    assert d.sections[0].claims[0].text==text


def test_reconcile_does_not_merge_distinct_entities_with_equal_counts(env):
    r=research.Research('Thống kê',[],'',{})
    r.facts={str(i):dict(label='Số cán bộ',entity=entity,unit='người',period='',value='6') for i,entity in enumerate(['Đơn vị A; Đại học','Đơn vị B; Đại học'])}
    research.reconcile(r)
    assert r.facts['0']['equivalence_key']!=r.facts['1']['equivalence_key']


def test_bad_sentence_is_removed_without_losing_valid_content(env):
    r=research.Research('Báo cáo',[],'',{})
    r.add('file','Kết quả được ghi nhận.',{},True)
    d=ResearchDraft.model_validate(dict(title='Báo cáo',sections=[dict(title='Kết quả',claims=[dict(text='Kết quả được ghi nhận.',mode='quote',evidence_ids=['s1']),dict(text='Có 999 người',evidence_ids=['s1'])])]))
    d=research.prune_invalid_claims(d,r,[])
    assert len(d.sections[0].claims)==1
    research.validate_draft(d,r,[])


def test_source_table_dedup_and_furniture_filter(env):
    from app.schemas.report_research import EvidenceReview
    r=research.Research('Tổng hợp',[],'',{})
    table='| Cơ quan | Số lượng |\n| --- | --- |\n| A | 17 |'
    furniture='| CƠ QUAN | CỘNG HÒA XÃ HỘI |\n| --- | --- |\n| Số 1 | Độc lập - Tự do |'
    r.add('file',table+'\n\n'+furniture,{'file_id':'a'},True)
    r.add('file',table,{'file_id':'a'},True)
    d=ResearchDraft.model_validate(dict(title='Báo cáo',sections=[dict(title='Kết quả',claims=[dict(text='Nội dung',evidence_ids=['s1'])])]))
    ss,_,_=research.render_sections(d,r,{},[],EvidenceReview(supported=True,sufficient=True),{'s1'})
    assert sum(bool(s['table']) for s in ss)==1


def test_explicit_completion_comparison_uses_literal_pair_and_decimal(env):
    from app.schemas.report_research import EvidenceReview
    r=research.Research('So sánh tỷ lệ hoàn thành',[],'',{})
    for month,completed,total in [(10,44,49),(11,47,52)]:
        r.add('file',f'Tháng {month}/2026. Hoàn thành {completed}/{total} nhiệm vụ.',{'file_id':str(month)},True)
    research.extract_explicit_completion(r);research.reconcile(r)
    assert len(r.facts)==4
    d=ResearchDraft.model_validate(dict(title='Báo cáo',sections=[dict(title='Kết quả',fact_ids=list(r.facts))]))
    ss,_,_=research.render_sections(d,r,{},[],EvidenceReview(supported=True,sufficient=True),{'s1','s2'})
    comparison=next(s['table'] for s in ss if s['id']=='completion_comparison')
    assert comparison['rows']==[['tháng 10/2026','44','49','89,8%'],['tháng 11/2026','47','52','90,4%']]


def test_completion_period_ignores_future_plan_month(env):
    r=research.Research('So sánh',[],'',{})
    r.add('file','Hà Nội, ngày 31 tháng 10 năm 2026\nKết quả tháng 10 và phương hướng tháng 11/2026\nI. KẾT QUẢ THÁNG 10\nHoàn thành 44/49 nhiệm vụ.\nII. PHƯƠNG HƯỚNG\nTiếp tục thực hiện.',{},True)
    research.extract_explicit_completion(r)
    assert len(r.facts)==2 and {f['period'] for f in r.facts.values()}=={'tháng 10/2026'}


def test_completion_binding_uses_heading_not_prior_month_comparison_in_body(env):
    r=research.Research('So sánh',[],'',{})
    r.add('file','Ngày 30 tháng 11 năm 2026\nKết quả tháng 11 và phương hướng tháng 12/2026\nI. KẾT QUẢ THÁNG 11\nTrong tháng 11/2026 kết quả được so với tháng 10.\nHoàn thành 47/52 nhiệm vụ.\nII. PHƯƠNG HƯỚNG',{},True)
    research.extract_explicit_completion(r)
    assert len(r.facts)==2 and {f['period'] for f in r.facts.values()}=={'tháng 11/2026'}


async def test_semantic_rejected_sentence_is_removed_and_reviewed_again(file_env,monkeypatch):
    (cfg,_,_,_),_=file_env
    value=draft()
    value['sections'][0]['claims'].append(dict(text='Đơn vị có chất lượng vượt trội',mode='summary',evidence_ids=['s1']))
    calls=model(monkeypatch,{'ResearchPlan':plan(),'Extraction':extraction(),'ResearchDraft':value,
        'EvidenceReview':[dict(supported=False,sufficient=True,issues=['Nhận xét chưa đủ căn cứ'],rejected_claims=[dict(section_index=0,claim_index=1)]),dict(supported=True,sufficient=True)]})
    result=await research.run('Báo cáo quân số tháng 11/2026',file_id='upload:report.txt')
    assert result['output_path'] and 'vượt trội' not in result['final_answer']
    assert len([1 for name,_ in calls if name=='EvidenceReview'])==2
