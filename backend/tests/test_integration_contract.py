"""Module A: HTTP boundary, real request models, isolated context and worker replay."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from app.api.integration import IntegrationMiddleware
from app.api.identity import IdentityMiddleware
from app.core import runtime
from app.core.config import Settings
from app.core.context import current_principal
from app.core.request_context import RequestContext, activate_context
from app.schemas.agent import AgentRequest
from app.schemas.chat import ChatRequest
from app.schemas.reports import AggregateRequest

HEADERS = {'X-Access-Token': 'contract-test', 'X-User-Id': '11', 'X-Tenant-Id': '2'}


@pytest.fixture
def contract_app(monkeypatch, tmp_path):
    cfg = Settings(_env_file=None, public_access_token='contract-test', admin_api_key='admin-test',
                   ai_database_url='', erp_database_url='', agent_config_dir=str(tmp_path))
    token = runtime.runtime_settings.set(cfg)
    monkeypatch.setattr('app.api.identity.resolve_access', AsyncMock(return_value=None))
    app = FastAPI()
    app.add_middleware(IdentityMiddleware)
    app.add_middleware(IntegrationMiddleware)

    async def state():
        await asyncio.sleep(.005)
        from app.db.ai_session import erp_task_id
        context = runtime.be_request.get()
        principal = current_principal()
        return {'context': context.model_dump(mode='json'), 'filters': runtime.metadata_filters.get(),
                'user': principal.user_id, 'tenant': principal.tenant_id, 'task_id': erp_task_id.get()}

    @app.post('/api/reports/aggregate')
    async def aggregate(request: AggregateRequest):
        return {**await state(), 'parsed': request.model_dump()}

    @app.post('/api/chat/qa')
    async def qa(request: ChatRequest):
        return {**await state(), 'parsed': request.model_dump()}

    @app.post('/api/agent/chat')
    async def agent(request: AgentRequest):
        return {**await state(), 'parsed': request.model_dump()}

    @app.post('/api/chat/qa/stream')
    async def stream(request: ChatRequest):
        async def events():
            yield 'event: done\ndata: ' + json.dumps(await state()) + '\n\n'
        return StreamingResponse(events(), media_type='text/event-stream')

    @app.post('/api/admin/probe')
    async def admin():
        return {'context': runtime.be_request.get()}

    @app.post('/api/agent/upload')
    async def multipart_probe():
        return await state()

    yield app
    runtime.runtime_settings.reset(token)


async def post(app, path='/api/reports/aggregate', body=None, headers=None, **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        return await client.post(path, headers=HEADERS if headers is None else headers,
                                 **({'json': body if body is not None else {'request': 'Báo cáo'}} if not kwargs else kwargs))


@pytest.mark.parametrize('token', [None, 'wrong'])
async def test_service_auth_before_identity(contract_app, token):
    headers = {} if token is None else {'X-Access-Token': token}
    response = await post(contract_app, headers=headers)
    assert response.status_code == 401
    assert response.json()['error']['code'] == 'UNAUTHORIZED'


@pytest.mark.parametrize('key,value', [('X-User-Id', None), ('X-Tenant-Id', None),
    ('X-User-Id', 'abc'), ('X-User-Id', '0'), ('X-Tenant-Id', '-1'), ('X-Erp-Task-Id', '0')])
async def test_identity_headers_required(contract_app, key, value):
    headers = dict(HEADERS)
    if value is None: headers.pop(key)
    else: headers[key] = value
    response = await post(contract_app, headers=headers)
    assert response.status_code == 422
    assert response.json()['error']['requestId'] == response.headers['x-request-id']


@pytest.mark.parametrize('body,code', [({'tenant_id': 3}, 'TENANT_MISMATCH'),
    ({'user_id': 12}, 'PARTITION_DENIED')])
async def test_body_cannot_override_identity(contract_app, body, code):
    response = await post(contract_app, body={'request': 'Báo cáo', **body})
    assert response.status_code == 403 and response.json()['error']['code'] == code


@pytest.mark.parametrize('body', [{'doc_ids': ['hash-id']}, {'doc_ids': ['sql:0']},
    {'doc_ids': 'sql:17'}, {'filters': []}, {'roles': 'Admin'}, {'user_id': True},
    {'doc_ids': ['sql:17'], 'filters': {'doc_ids': ['sql:25']}}])
async def test_invalid_scope_not_silently_ignored(contract_app, body):
    assert (await post(contract_app, body={'request': 'Báo cáo', **body})).status_code == 422


async def test_report_json_and_task_context(contract_app):
    body = {'request': 'Tổng hợp', 'user_id': 11, 'tenant_id': 2,
            'roles': ['Quản lý dữ liệu'], 'doc_ids': ['sql:17', 'sql:25', 'sql:17']}
    response = await post(contract_app, body=body, headers={**HEADERS, 'X-Erp-Task-Id': '45'})
    assert response.status_code == 200
    data = response.json()
    assert data['parsed']['roles'] == ['Quản lý dữ liệu']
    assert data['parsed']['doc_ids'] == ['sql:17', 'sql:25']
    assert data['context']['task_id'] == data['task_id'] == 45
    assert data['user'] == '11' and data['tenant'] == 2
    assert runtime.be_request.get() is None and runtime.metadata_filters.get() is None


@pytest.mark.parametrize('body', [{'question': 'Hỏi'}, {'question': 'Hỏi', 'filters': {'doc_ids': []}}])
async def test_rag_needs_nonempty_whitelist(contract_app, body):
    assert (await post(contract_app, '/api/chat/qa', body)).status_code == 422


async def test_aliases_normalized_for_real_models(contract_app):
    qa = await post(contract_app, '/api/chat/qa', {'question': 'Hỏi', 'doc_ids': ['sql:17']})
    agent = await post(contract_app, '/api/agent/chat', {'request': 'Hỏi', 'filters': {'doc_ids': ['sql:25']}})
    assert qa.json()['parsed']['filters']['doc_ids'] == ['sql:17']
    assert agent.json()['parsed']['doc_ids'] == ['sql:25']


async def test_file_only_has_closed_warehouse_and_role_never_opens_it(contract_app):
    response = await post(contract_app, body={'request': 'Tổng hợp', 'file_id': 'upload:one.docx', 'roles': ['Admin']})
    assert response.status_code == 200
    assert response.json()['filters']['doc_ids'] == []
    assert response.json()['parsed']['file_id'] == 'upload:one.docx'


async def test_context_isolation_concurrent_requests(contract_app):
    async def one(user, tenant, document):
        response = await post(contract_app, body={'request': 'Báo cáo', 'doc_ids': [document]},
            headers={**HEADERS, 'X-User-Id': str(user), 'X-Tenant-Id': str(tenant)})
        data = response.json()
        assert data['context']['user_id'] == user and data['tenant'] == tenant
        assert data['filters']['doc_ids'] == [document]
    await asyncio.gather(one(11, 2, 'sql:17'), one(22, 3, 'sql:25'))
    assert runtime.be_request.get() is None


async def test_sse_auth_before_stream_and_scope_inside_generator(contract_app):
    bad = await post(contract_app, '/api/chat/qa/stream', {'question': 'Hỏi'})
    assert bad.status_code == 422 and 'application/json' in bad.headers['content-type']
    good = await post(contract_app, '/api/chat/qa/stream', {'question': 'Hỏi', 'filters': {'doc_ids': ['sql:17']}})
    assert 'text/event-stream' in good.headers['content-type']
    assert 'sql:17' in good.text and 'event: done' in good.text
    assert runtime.be_request.get() is None


async def test_admin_key_separate_from_business_identity(contract_app):
    assert (await post(contract_app, '/api/admin/probe', headers={'X-Api-Key': 'admin-test'})).status_code == 200
    assert (await post(contract_app, '/api/admin/probe')).status_code == 401


async def test_multipart_not_consumed_as_json(contract_app):
    response = await post(contract_app, '/api/agent/upload', files={'file': ('a.txt', b'content')}, data={'ingest': 'false'})
    assert response.status_code == 200 and response.json()['filters']['doc_ids'] == []


async def test_worker_restores_snapshot_without_credentials(monkeypatch, tmp_path):
    from app.services import task_queue
    from app.db import ai_session
    from app.db.erp_auth import AccountAccess
    access = AccountAccess(11, 2, 'test', 'Test', '', permissions=frozenset({'Ai.ReportSummary.Create'}))
    monkeypatch.setattr('app.services.access.resolve_access', AsyncMock(return_value=access))
    @asynccontextmanager
    async def repository():
        yield SimpleNamespace(principal=SimpleNamespace(can=lambda _: True))
    monkeypatch.setattr(ai_session, 'repository', repository)
    monkeypatch.setattr(task_queue.tasks, 'require', lambda *a: None)
    saved = RequestContext(user_id=11, tenant_id=2, doc_ids=('sql:17',), roles=('Reader',)).model_dump(mode='json')
    observed = []
    async def run(**kwargs):
        observed.append(runtime.be_request.get())
        assert runtime.metadata_filters.get()['doc_ids'] == ['sql:17']
        assert kwargs == {'request': 'Báo cáo', 'doc_ids': ['sql:17']}
    monkeypatch.setattr(task_queue, 'runner', lambda _: run)
    cfg = Settings(_env_file=None, upload_dir=str(tmp_path))
    token = runtime.runtime_settings.set(cfg)
    try:
        await task_queue.execute({'Id': 45, 'UserId': 11, 'TenantId': 2, 'TaskType': 'Aggregate',
            'AgentCode': 'run_aggregate_workflow', 'InputJson': json.dumps({'request': 'Báo cáo',
            'doc_ids': ['sql:17'], 'user_id': 11, 'tenant_id': 2, 'roles': ['Admin'],
            '_uc37': {'request_context': saved}})})
    finally:
        runtime.runtime_settings.reset(token)
    assert observed[0].task_id == 45 and observed[0].roles == ('Reader',)
    assert runtime.be_request.get() is None


async def test_closed_scope_does_not_touch_legacy_database(monkeypatch):
    from app.services import ai_documents
    legacy = AsyncMock(side_effect=RuntimeError('DB is unavailable'))
    monkeypatch.setattr(ai_documents, '_legacy_restrict', legacy)
    with activate_context(RequestContext(user_id=11, tenant_id=2)):
        result = await ai_documents.restrict()
    assert result.must[-1].match.any == []
    assert result.must[-2].match.value == 2
    legacy.assert_not_awaited()


async def test_tool_filter_cannot_widen_authenticated_whitelist(monkeypatch):
    from app.services import ai_documents
    from qdrant_client import models
    monkeypatch.setattr(ai_documents, '_legacy_restrict', AsyncMock(return_value=None))
    monkeypatch.setattr(ai_documents, 'resolve_ids', AsyncMock(return_value=['internal17']))
    with activate_context(RequestContext(user_id=11, tenant_id=2, doc_ids=('sql:17',))):
        result = await ai_documents.restrict(models.Filter(should=[
            models.FieldCondition(key='doc_id', match=models.MatchAny(any=['internal25']))]))
    assert result.must[-1].match.any == ['internal17']
    assert result.must[-2].match.value == 2
    ai_documents.resolve_ids.assert_awaited_once_with(('sql:17',))


async def test_real_report_route_forwards_scope_file_and_history(contract_app, monkeypatch):
    from app.api import reports
    from app.db.erp_auth import AccountAccess
    access = AccountAccess(11, 2, 'test', 'Test', '', permissions=frozenset({'Ai.ReportSummary.Create'}))
    monkeypatch.setattr('app.api.identity.resolve_access', AsyncMock(return_value=access))
    # Use the real router with its permission dependency and Pydantic response.
    app = FastAPI()
    app.include_router(reports.router)
    app.add_middleware(IdentityMiddleware)
    app.add_middleware(IntegrationMiddleware)
    observed = []
    async def workflow(request, **kwargs):
        observed.append((request, kwargs, runtime.be_request.get()))
        return {'request': request}
    monkeypatch.setattr(reports, 'run_aggregate_workflow', workflow)
    response = await post(app, body={'request': 'Tổng hợp', 'user_id': 11, 'tenant_id': 2,
        'roles': ['Reader'], 'doc_ids': ['sql:17'], 'file_id': 'upload:a.docx',
        'history': [{'role': 'user', 'content': 'Kỳ trước'}]})
    assert response.status_code == 200, response.text
    assert observed[0][1]['doc_ids'] == ['sql:17']
    assert observed[0][1]['file_id'] == 'upload:a.docx'
    assert observed[0][1]['history'][0]['content'] == 'Kỳ trước'
    assert observed[0][2].roles == ('Reader',)


async def test_aggregate_graph_keeps_envelope_in_state(monkeypatch):
    from app.agents import graph
    captured = []
    async def invoke(state):
        captured.append(state)
        return state
    monkeypatch.setattr(graph, 'get_aggregate_graph', lambda: SimpleNamespace(ainvoke=invoke))
    token = runtime.test_mode.set(True)
    try:
        with activate_context(RequestContext(user_id=11, tenant_id=2, doc_ids=('sql:17',), roles=('Reader',))):
            await graph.run_aggregate_workflow('Báo cáo', doc_ids=['sql:17', 'sql:25'], file_id='upload:a.docx')
    finally:
        runtime.test_mode.reset(token)
    assert captured[0]['doc_ids'] == ['sql:17']
    assert captured[0]['file_id'] == 'upload:a.docx'
    assert captured[0]['roles'] == ['Reader'] and captured[0]['tenant_id'] == 2


async def test_submit_persists_only_validated_envelope(monkeypatch):
    from app.services import task_queue
    monkeypatch.setattr(task_queue.tasks, 'require_access', lambda *a: None)
    monkeypatch.setattr(task_queue.tasks, 'require', lambda *a: None)
    repo = SimpleNamespace(user_id=11, add=AsyncMock(return_value=45))
    context = RequestContext(user_id=11, tenant_id=2, doc_ids=('sql:17',), roles=('Reader',))
    with activate_context(context):
        result = await task_queue.submit(repo, 'Aggregate', {'request': 'Báo cáo', 'doc_ids': ['sql:17'],
            '_uc37': {'request_context': {'tenant_id': 999}}, 'token': 'do-not-store'})
    assert result == 45
    payload = json.loads(repo.add.call_args.kwargs['InputJson'])
    assert payload['_uc37']['request_context'] == context.model_dump(mode='json')
    assert 'do-not-store' not in json.dumps(payload)


def test_openapi_documents_required_headers():
    from app.main import app
    parameters = app.openapi()['paths']['/api/reports/aggregate']['post']['parameters']
    by_name = {p['name'].lower(): p for p in parameters}
    for name in ('x-access-token', 'x-user-id', 'x-tenant-id'):
        assert by_name[name]['in'] == 'header' and by_name[name]['required']
    assert not by_name['x-erp-task-id']['required']


async def test_erp_identity_cannot_move_authenticated_tenant(contract_app, monkeypatch):
    from app.db.erp_auth import AccountAccess
    monkeypatch.setattr('app.api.identity.resolve_access', AsyncMock(return_value=AccountAccess(
        11, 3, 'test', 'Test', '', permissions=frozenset())))
    response = await post(contract_app)
    assert response.status_code == 403
    assert response.json()['error']['code'] == 'TENANT_MISMATCH'


async def test_be_context_does_not_use_legacy_tenant_fallback(contract_app):
    runtime.runtime_settings.get().trust_identity_headers = False
    runtime.runtime_settings.get().erp_tenant_id = 999
    response = await post(contract_app)
    assert response.status_code == 200
    assert response.json()['tenant'] == 2 and response.json()['user'] == '11'


@pytest.mark.parametrize('media_type', ['application/problem+json', 'Application/JSON; charset=utf-8',
                                       'application/vnd.tpv+json'])
@pytest.mark.parametrize('invalid,expected', [({'tenant_id': 999}, 403), ({'user_id': 777}, 403),
    ({'doc_ids': ['invalid-id']}, 422), ({'doc_ids': ['sql:17'], 'filters': {'doc_ids': ['sql:25']}}, 422)])
async def test_all_json_media_types_validate_body(contract_app, media_type, invalid, expected):
    response = await post(contract_app, headers={**HEADERS, 'Content-Type': media_type},
        content=json.dumps({'request': 'Báo cáo', **invalid}).encode())
    assert response.status_code == expected, response.text


async def test_json_suffix_preserves_scope_and_metadata(contract_app):
    response = await post(contract_app, headers={**HEADERS, 'Content-Type': 'application/vnd.tpv+json'},
        content=json.dumps({'request': 'Báo cáo', 'roles': ['Reader'],
            'filters': {'doc_ids': ['sql:17'], 'partition_ids': [7], 'security_level_ids': []}}).encode())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['parsed']['doc_ids'] == ['sql:17']
    assert data['context']['roles'] == ['Reader']
    assert data['filters'] == {'doc_ids': ['sql:17'], 'partition_ids': [7], 'security_level_ids': []}


async def test_task_nested_whitelist_reaches_real_worker(contract_app, monkeypatch, tmp_path):
    from app.schemas.tasks import TaskCreate
    from app.services import task_queue
    from app.db import ai_session
    from app.db.erp_auth import AccountAccess
    monkeypatch.setattr(task_queue.tasks, 'require_access', lambda *a: None)
    monkeypatch.setattr(task_queue.tasks, 'require', lambda *a: None)
    repo = SimpleNamespace(user_id=11, add=AsyncMock(return_value=45))
    @contract_app.post('/api/tasks')
    async def create(request: TaskCreate):
        await task_queue.submit(repo, request.kind, request.parameters)
        return {'task_id': 45}

    response = await post(contract_app, '/api/tasks', body={'kind': 'Aggregate', 'parameters': {
        'request': 'Báo cáo', 'roles': ['Reader'], 'filters': {'doc_ids': ['sql:17', 'sql:17'],
        'partition_ids': [7], 'access_level_ids': [2], 'security_level_ids': [],
        'doc_types': ['report'], 'sources': ['one.docx'], 'token': 'do-not-store'}}})
    assert response.status_code == 200, response.text
    payload = json.loads(repo.add.call_args.kwargs['InputJson'])
    assert payload['doc_ids'] == ['sql:17']
    assert 'do-not-store' not in json.dumps(payload)
    snapshot = payload['_uc37']['request_context']
    assert snapshot['filters']['partition_ids'] == [7]
    assert snapshot['filters']['security_level_ids'] == []
    access = AccountAccess(11, 2, 'test', 'Test', '', permissions=frozenset())
    monkeypatch.setattr('app.services.access.resolve_access', AsyncMock(return_value=access))
    @asynccontextmanager
    async def repository():
        yield repo
    monkeypatch.setattr(ai_session, 'repository', repository)
    monkeypatch.setattr(runtime.runtime_settings.get(), 'upload_dir', str(tmp_path))
    observed = []
    async def run(**kwargs):
        observed.append(kwargs)
        assert kwargs['doc_ids'] == ['sql:17']
        assert runtime.be_request.get().roles == ('Reader',)
        assert runtime.metadata_filters.get() == {'doc_ids': ['sql:17'], 'partition_ids': [7],
            'access_level_ids': [2], 'security_level_ids': [], 'doc_types': ['report'], 'sources': ['one.docx']}
        from app.services.vector_metadata import restrict
        filters = restrict(None)
        by_key = {c.key: c.match.any for c in filters.must if hasattr(c.match, 'any')}
        assert by_key['partition_id'] == [7] and by_key['security_level_id'] == []
        assert by_key['source'] == ['one.docx'] and by_key['doc_type'] == ['report']
    monkeypatch.setattr(task_queue, 'runner', lambda _: run)
    await task_queue.execute({'Id': 45, 'UserId': 11, 'TenantId': 2, 'TaskType': 'Aggregate',
        'AgentCode': 'run_aggregate_workflow', 'InputJson': json.dumps(payload)})
    assert len(observed) == 1
    assert runtime.be_request.get() is None and runtime.metadata_filters.get() is None


@pytest.mark.parametrize('filters', [{'partition_ids': '7'}, {'security_level_ids': [True]},
    {'access_level_ids': ['2']}, {'sources': [99]}])
async def test_invalid_metadata_selectors_rejected(contract_app, filters):
    response = await post(contract_app, body={'request': 'Báo cáo', 'filters': filters})
    assert response.status_code == 422, response.text


def test_restored_context_keeps_empty_selectors_and_cannot_be_widened():
    context = RequestContext(user_id=11, tenant_id=2, doc_ids=('sql:17',))
    with activate_context(context, {'partition_ids': [7], 'security_level_ids': []}):
        saved = runtime.be_request.get().model_dump_json()
    restored = RequestContext.model_validate_json(saved)
    with activate_context(restored, {'partition_ids': [7, 8], 'security_level_ids': [1]}):
        assert runtime.metadata_filters.get()['partition_ids'] == [7]
        assert runtime.metadata_filters.get()['security_level_ids'] == []
    assert runtime.be_request.get() is None
