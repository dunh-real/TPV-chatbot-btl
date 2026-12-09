from unittest.mock import AsyncMock
import httpx
import pytest
from fastapi import FastAPI,Depends
from app.api import presentations
from app.api.identity import IdentityMiddleware
from app.api.integration import IntegrationMiddleware,be_headers
from app.core import runtime
from app.core.config import Settings
from app.db.erp_auth import AccountAccess
from app.services.presentation_options import catalogue,resolve_options
from app.schemas.presentations import PresentationRequest
from app.services.integration_errors import IntegrationError

HEADERS={'X-Access-Token':'options-test','X-User-Id':'3','X-Tenant-Id':'2'}

@pytest.fixture
async def client(monkeypatch,tmp_path):
    cfg=Settings(_env_file=None,knowledge_sync_enabled=True,public_access_token='options-test',
                 agent_config_dir=str(tmp_path),presenton_template='modern',presenton_font='Times New Roman')
    token=runtime.runtime_settings.set(cfg)
    monkeypatch.setattr('app.services.knowledge_db.find_access',lambda *a:AccountAccess(
        3,2,'test','Test','',permissions=frozenset({'Ai.Slide.Create'})))
    app=FastAPI()
    app.include_router(presentations.router,dependencies=[Depends(be_headers)])
    app.add_middleware(IdentityMiddleware)
    app.add_middleware(IntegrationMiddleware)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:yield c
    finally:runtime.runtime_settings.reset(token)


@pytest.mark.asyncio
async def test_options_and_defaults_match_creation(client,monkeypatch):
    response=await client.get('/api/presentations/options',headers=HEADERS)
    assert response.status_code==200
    result=response.json()
    assert result['defaults']==resolve_options()
    for field,key in [('template','templates'),('theme','themes'),('font','fonts')]:
        assert result['defaults'][field] in {r['id'] for r in result[key]}
        for entry in result[key]:
            PresentationRequest(request='test',**{field:entry['id']})
    assert '' in {f['id'] for f in result['fonts']}
    assert result['themes'][0]['colors']
    assert 'description' not in result['fonts'][0]


@pytest.mark.asyncio
@pytest.mark.parametrize('headers',[{}, {'X-Access-Token':'wrong','X-User-Id':'3','X-Tenant-Id':'2'},
                                    {'X-Access-Token':'options-test','X-Tenant-Id':'2'}])
async def test_options_requires_identity(client,headers):
    r=await client.get('/api/presentations/options',headers=headers)
    assert r.status_code in {401,422}


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value',[
    ('template','unknown'),('theme','unknown'),('font','unknown'),('font',123),
    ('template','../modern'),('theme','https://example.com'),('font','x'*101),('theme',''),
])
async def test_invalid_options_return_vietnamese_envelope_before_model(client,monkeypatch,field,value):
    call=AsyncMock();monkeypatch.setattr(presentations,'run_presentation_workflow',call)
    r=await client.post('/api/presentations/create',headers=HEADERS,json={'request':'test',field:value})
    assert r.status_code==422
    assert r.json()['error']['code']=='INVALID_REQUEST'
    assert 'không' in r.json()['error']['message']
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_omitted_values_and_explicit_empty_font(client,monkeypatch):
    call=AsyncMock(return_value={'request':'test'})
    monkeypatch.setattr(presentations,'run_presentation_workflow',call)
    r=await client.post('/api/presentations/create',headers=HEADERS,json={'request':'test'})
    assert r.status_code==200 and call.call_args.kwargs=={'inputs':{}}
    r=await client.post('/api/presentations/create',headers=HEADERS,json={'request':'test','font':''})
    assert r.status_code==200 and call.call_args.kwargs['font']==''
    assert resolve_options()['font']=='Times New Roman'
    assert resolve_options(font='')['font']==''


@pytest.mark.asyncio
async def test_options_requires_slide_permission(client,monkeypatch):
    monkeypatch.setattr('app.services.knowledge_db.find_access',lambda *a:AccountAccess(3,2,'test','Test',''))
    response=await client.get('/api/presentations/options',headers=HEADERS)
    assert response.status_code==403


def test_background_job_uses_same_validation():
    from app.services.report_delivery import schema_parameters
    with pytest.raises(IntegrationError) as exc:
        schema_parameters('Slide',{'request':'test','template':'not-supported'})
    assert exc.value.status==422
