from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.core import config
from app.core.runtime import be_request
from app.services import be_documents
from app.db.repository import DocumentRepository


def test_document_lookup_closed_without_whitelist(monkeypatch):
    def forbidden():
        raise AssertionError('must not read database without whitelist')
    monkeypatch.setattr(be_documents, 'read_connection', forbidden)
    token = be_request.set(None)
    try:
        assert be_documents.find_document('secret') is None
    finally:
        be_request.reset(token)


def test_lookup_bound_to_tenant_whitelist_and_selectors(monkeypatch):
    calls = []
    class Connection:
        def execute(self, statement, params):
            calls.append(params)
            assert 'SELECT' in str(statement)
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: [
                dict(Id=69, DocCode='ABC', Title='title', IssuingAgency='', IssuedDate=None)]))
    @contextmanager
    def connect():
        yield Connection()
    monkeypatch.setattr(be_documents, 'read_connection', connect)
    monkeypatch.setattr(be_documents, 'summary_source', lambda doc: None)
    token = be_request.set(SimpleNamespace(tenant_id=2, doc_ids=['sql:69']))
    try:
        assert be_documents.find_document('ABC') is None
        assert calls == [dict(tenant=2, ids=[69], id=-1, key='ABC')]
        monkeypatch.setattr(be_documents, 'summary_source', lambda doc: {'source':'ok'})
        assert be_documents.find_document('ABC').doc_id == 'sql:69'
    finally:
        be_request.reset(token)


@pytest.mark.asyncio
async def test_document_repository_uses_be_reader(monkeypatch):
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(knowledge_sync_enabled=True))
    monkeypatch.setattr(be_documents, 'find_document', lambda key: 'BE:'+key)
    assert await DocumentRepository().get('sql:69') == 'BE:sql:69'


@pytest.mark.asyncio
async def test_register_uses_be_completed_tasks(monkeypatch):
    from app.services import report_register, be_report_register
    monkeypatch.setattr(config, 'get_settings', lambda: SimpleNamespace(knowledge_sync_enabled=True))
    monkeypatch.setattr(report_register, '_resolve_units', AsyncMock(return_value=['A']))
    monkeypatch.setattr(report_register, '_valid_units', AsyncMock(return_value={'A':'Unit A'}))
    reader = AsyncMock(return_value=[dict(Id=1, ResultJson='{"ma_don_vi":"A","params":{"ky":"2026-11"}}',
                                       RelatedEntityId=4, OutputFileUrl='')])
    monkeypatch.setattr(be_report_register, 'completed_drafts', reader)
    result = await report_register.get_reporting_status(None, '2026-11')
    assert result['units_reported'] == 1
    reader.assert_awaited_once()
