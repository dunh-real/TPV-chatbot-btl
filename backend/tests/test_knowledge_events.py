"""Public BE events and job contract, with real middleware and durable SQLite."""
import pytest
import httpx
from fastapi import FastAPI
from app.api.documents import router
from app.api.integration import IntegrationMiddleware
from app.api.identity import IdentityMiddleware
from app.core import runtime
from app.core.config import Settings
from app.db.erp_auth import AccountAccess
from app.services import knowledge_db, knowledge_sync
from app.services.knowledge_state import KnowledgeState
from test_knowledge_sync import event

HEADERS={'X-Access-Token':'test','X-User-Id':'11','X-Tenant-Id':'2'}

@pytest.fixture
async def client(tmp_path,monkeypatch):
    cfg=Settings(_env_file=None,knowledge_sync_enabled=True,knowledge_state_path=str(tmp_path/'sync.sqlite3'),
        public_access_token='test',agent_config_dir=str(tmp_path/'agents'),ai_database_url='',erp_database_url='')
    token=runtime.runtime_settings.set(cfg)
    access=AccountAccess(11,2,'test','Test','',permissions=frozenset({'Ai.ReportSummary.Create'}))
    monkeypatch.setattr(knowledge_db,'find_access',lambda *a:access)
    monkeypatch.setattr(knowledge_db,'verify_document',lambda *a:{})
    monkeypatch.setattr(knowledge_sync,'validate_source',lambda *a:None)
    app=FastAPI();app.include_router(router)
    app.add_middleware(IdentityMiddleware);app.add_middleware(IntegrationMiddleware)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test',headers=HEADERS) as c:yield c
    runtime.runtime_settings.reset(token)

async def test_json_upload_job_poll_and_idempotency(client):
    payload=event().model_dump(mode='json')
    response=await client.post('/api/documents/upload',json=payload)
    assert response.status_code==202,response.text
    result=response.json()
    assert result['doc_id']=='sql:17' and result['status']=='queued'
    assert (await client.post('/api/documents/upload',json=payload)).json()['job_id']==result['job_id']
    assert (await client.get('/api/documents/jobs/'+result['job_id'])).json()['status']=='queued'
    assert (await client.get('/api/documents/jobs/'+result['job_id'],headers={'X-User-Id':'12'})).status_code==404

async def test_delete_non_admin_and_no_document_sql_read(client,monkeypatch):
    def unexpected(*a):raise AssertionError('No document SQL read on delete')
    monkeypatch.setattr(knowledge_db,'verify_document',unexpected)
    response=await client.request('DELETE','/api/documents/sql:17',json={'event_id':'d1','revision':1,'reason':'Expired'})
    assert response.status_code==202,response.text

@pytest.mark.parametrize('change',[{'tenant_id':3},{'user_id':12}])
async def test_event_body_identity_matches_headers(client,change):
    r=await client.post('/api/documents/upload',json={**event().model_dump(mode='json'),**change})
    assert r.status_code==403

async def test_missing_permission_and_bad_token(client,monkeypatch):
    monkeypatch.setattr(knowledge_db,'find_access',lambda *a:AccountAccess(11,2,'test','Test',''))
    assert (await client.post('/api/documents/upload',json=event().model_dump(mode='json'))).status_code==403
    assert (await client.request('DELETE','/api/documents/sql:17',json={'event_id':'d','revision':1,'reason':'Removed'})).status_code==403
    assert (await client.post('/api/documents/upload',json={},headers={'X-Access-Token':'bad'})).status_code==401

async def test_ineligible_db_document_rejected_before_enqueue(client,monkeypatch):
    from app.services.integration_errors import IntegrationError
    def denied(*a):raise IntegrationError('PARTITION_DENIED','Not effective',403)
    monkeypatch.setattr(knowledge_db,'verify_document',denied)
    assert (await client.post('/api/documents/upload',json=event().model_dump(mode='json'))).status_code==403
    with KnowledgeState().connect() as db:assert db.execute('SELECT count(*) FROM jobs').fetchone()[0]==0

async def test_multipart_rejected_in_new_mode(client):
    assert (await client.post('/api/documents/upload',files={'file':('a.txt',b'abc')})).status_code==415

async def test_delete_id_conflict(client):
    r=await client.request('DELETE','/api/documents/sql:17',json={'doc_id':'sql:25','event_id':'d','revision':1,'reason':'Removed'})
    assert r.status_code==422


async def test_health_uses_postgres_boundary_in_knowledge_mode(client,monkeypatch):
    from app import main
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    monkeypatch.setattr(knowledge_db,'healthcheck',lambda:True)
    monkeypatch.setattr(main,'get_vector_store',lambda:SimpleNamespace(count=AsyncMock(return_value=1),collection='knowledge'))
    monkeypatch.setattr(main,'get_memory',lambda:SimpleNamespace(store=SimpleNamespace(count=AsyncMock(return_value=0),collection='test_conversations')))
    monkeypatch.setattr(main,'get_llm',lambda:SimpleNamespace(health=AsyncMock(return_value=True)))
    result=await main.health()
    assert result.database is True and result.details['business_database'] is True


async def test_upload_policy_matches_be_mode_without_storage_access(client,monkeypatch):
    from app.services import object_storage
    def forbidden(*args,**kwargs):raise AssertionError('Policy must not open MinIO')
    monkeypatch.setattr(object_storage,'ObjectStorage',forbidden)
    response=await client.get('/api/documents/upload-policy')
    assert response.status_code==200
    assert response.json()==dict(mode='be',legacy_multipart_upload=False,
        knowledge_upload='be_json_event',temporary_upload='/api/agent/upload',
        temporary_ingest=False,shared_legal_read_only=True,shared_legal_enabled=False)


async def test_upload_policy_preserves_legacy_mode(client):
    cfg=runtime.runtime_settings.get()
    cfg.knowledge_sync_enabled=False
    try:
        from app.api.documents import upload_policy
        policy=await upload_policy()
        assert policy['legacy_multipart_upload'] is True
        assert policy['knowledge_upload']=='multipart'
    finally:cfg.knowledge_sync_enabled=True
