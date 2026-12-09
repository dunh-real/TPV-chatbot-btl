from types import SimpleNamespace
import pytest
from app.services import erp_discovery as service
from app.services.integration_errors import IntegrationError
from app.services.text2sql import extract_sql, NoSuitableSchema
from app.tools.base import NoAuthorizedData, NoMatchingData


def test_model_may_abstain_without_executing_sql():
    with pytest.raises(NoSuitableSchema):extract_sql('{"status":"no_data"}')


@pytest.mark.parametrize('failure,status,code',[
    (NoAuthorizedData('Chưa có quyền dữ liệu'),403,'PERMISSION_DENIED'),
    (NoMatchingData('Thiếu nguồn'),422,'NO_CONTEXT'),
])
@pytest.mark.asyncio
async def test_query_errors_are_not_http500(monkeypatch,failure,status,code):
    def fail(*args,**kwargs):raise failure
    monkeypatch.setattr(service,'run_discovery',fail)
    with pytest.raises(IntegrationError) as exc:await service.query_erp('kiểm thử')
    assert (exc.value.status,exc.value.code)==(status,code)


@pytest.mark.asyncio
async def test_empty_rows_return_no_data_but_count_zero_is_valid(monkeypatch):
    monkeypatch.setattr(service,'run_discovery',lambda *a,**k:SimpleNamespace(row_count=0))
    with pytest.raises(IntegrationError) as exc:await service.query_erp('câu hỏi')
    assert exc.value.status==422 and exc.value.message=='Không có dữ liệu phù hợp'
    result=SimpleNamespace(row_count=1,rows=[[0]])
    monkeypatch.setattr(service,'run_discovery',lambda *a,**k:result)
    assert await service.query_erp('đếm') is result


def test_pipeline_abstention_never_calls_executor():
    from app.services.text2sql import DiscoveryPipeline
    from unittest.mock import Mock
    message=SimpleNamespace(content='{"status":"no_data"}',tool_calls=[])
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kw:SimpleNamespace(choices=[SimpleNamespace(message=message,finish_reason='stop')]))))
    executor=Mock()
    result=DiscoveryPipeline(client,SimpleNamespace(dialect='postgres',lookup_columns=[]),
                             executor,'test','system').run('ZZTEST')
    assert not result['exec_ok'] and result['error_type']=='no_data'
    executor.validate.assert_not_called()
    executor.execute.assert_not_called()


@pytest.mark.parametrize('kind',['connection','timeout','status'])
def test_model_failure_is_not_sql_policy_failure(kind):
    import httpx
    from openai import APIConnectionError,APITimeoutError,BadRequestError
    from app.services.text2sql import DiscoveryPipeline
    request=httpx.Request('POST','http://private.invalid/v1/chat/completions')
    error={'connection':APIConnectionError(request=request),
           'timeout':APITimeoutError(request=request),
           'status':BadRequestError('secret driver detail',response=httpx.Response(400,request=request),body={})}[kind]
    def fail(**kwargs):raise error
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fail)))
    result=DiscoveryPipeline(client,SimpleNamespace(dialect='postgres',lookup_columns=[]),
        None,'test','system').run('Số cán bộ')
    assert result['error_type']=={'connection':'model_unreachable','timeout':'timeout','status':'model_error'}[kind]
    assert not result['attempts'] and result['error_class']==type(error).__name__
    assert 'secret' not in result['error'] and 'private.invalid' not in result['error']


@pytest.mark.parametrize('failure',[
    IntegrationError('PERMISSION_DENIED','Không có quyền nguồn',403),
    IntegrationError('MODEL_UNREACHABLE','Không kết nối được mô hình',502),
])
async def test_query_dependency_and_permission_errors_pass_through(monkeypatch,failure):
    def fail(*a,**kw):raise failure
    monkeypatch.setattr(service,'run_discovery',fail)
    with pytest.raises(IntegrationError) as exc:await service.query_erp('Số cán bộ')
    assert exc.value is failure


def test_asset_abstention_has_actionable_message(database):
    from test_erp_discovery import Model,response,identity
    from app.core.config import get_settings
    connection,store=database
    with pytest.raises(NoMatchingData,match='chưa hỗ trợ dữ liệu tài sản'):
        service.run_discovery('Báo cáo tài sản',principal=identity(),connection=connection,store=store,
            client=Model(response('{"status":"no_data"}')))


# Reuse the isolated SQLite ERP fixture, never a business database.
from test_erp_discovery import database


@pytest.mark.parametrize('tag',['sql','tsql','postgresql','postgres','pgsql'])
def test_sql_language_fences_and_reasoning_are_removed_before_ast(tag):
    content=f'<think>private reasoning</think>\n```{tag}\nSELECT COUNT(*) FROM "Dms_Employee"\n```'
    assert extract_sql(content)=='SELECT COUNT(*) FROM "Dms_Employee"'


def test_structured_sql_envelope_is_unwrapped_but_still_requires_sql_policy():
    assert extract_sql('{"sql":"SELECT 1"}')=='SELECT 1'
