from types import SimpleNamespace
import pytest
from app.services import erp_discovery as service
from app.services.integration_errors import IntegrationError
from app.services.text2sql import extract_sql, NoSuitableSchema
from app.tools.base import NoAuthorizedData, NoMatchingData


def test_model_may_abstain_without_executing_sql():
    with pytest.raises(NoSuitableSchema):extract_sql('{"status":"no_data"}')


@pytest.mark.parametrize('failure,status,code',[
    (NoAuthorizedData('Chưa có quyền dữ liệu'),403,'PARTITION_DENIED'),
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
