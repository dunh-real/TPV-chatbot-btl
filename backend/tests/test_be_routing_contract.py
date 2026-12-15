from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from fastapi import HTTPException
from app.api import document_routings as api
from app.core import config
from app.schemas.routing import RoutingRequest

@pytest.fixture(autouse=True)
def be_mode(monkeypatch):
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(knowledge_sync_enabled=True))
    def forbidden():
        raise AssertionError('legacy repository must not be called')
    monkeypatch.setattr(api, 'repository', forbidden)

@pytest.mark.asyncio
async def test_text_source_does_not_open_legacy():
    assert await api.source(RoutingRequest(ExtractedText='text'), 123) == ('text', '')

@pytest.mark.asyncio
async def test_untrusted_url_rejected():
    with pytest.raises(HTTPException) as e:
        await api.source(RoutingRequest(FileUrl='minio://bucket/key'), None)
    assert e.value.status_code == 422

@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint', [api.detail, api.rerun])
async def test_be_owns_history(endpoint):
    with pytest.raises(HTTPException) as e:
        await endpoint(1)
    assert e.value.status_code == 409

@pytest.mark.asyncio
async def test_result_returned_without_legacy_writes(monkeypatch):
    monkeypatch.setattr(api.db, 'catalogs', AsyncMock(return_value=([], [])))
    monkeypatch.setattr(api.db, 'document_types', AsyncMock(return_value=[{'code':'CONG-VAN','name':'Công văn'}]))
    monkeypatch.setattr(api.service, 'suggest', AsyncMock(return_value={}))
    monkeypatch.setattr(api.service, 'response', lambda *a, **kw: {'Status':'AI_SUGGESTED'})
    result = await api.run(RoutingRequest(), 'text', '', 123)
    assert result['ai_task_id'] == 123
    assert result['RoutingId'] == ''
    assert api.service.suggest.call_args.kwargs['document_types']==[{'code':'CONG-VAN','name':'Công văn'}]
