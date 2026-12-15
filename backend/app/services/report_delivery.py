"""AI-local report jobs. BE polls results and owns all BE business-table writes."""
import asyncio
from contextlib import asynccontextmanager, nullcontext, suppress
from contextvars import ContextVar
import hashlib
import inspect
import logging
import json
import os
from pathlib import Path
import shutil
import time
import uuid

import anyio
from fastapi import HTTPException

from app.core.config import get_settings
from app.core.context import Principal, current_principal, use_principal
from app.core.request_context import ContextFilters, RequestContext, activate_context
from app.core.runtime import be_request
from app.services.delivery_state import DeliveryState, LeaseLost
from app.services import tasks

active_job = ContextVar('be_delivery_job', default=None)
_leased_job = ContextVar('be_leased_job',default=None)


def identity():
    context=be_request.get();principal=current_principal()
    if context is None or principal.access is None or (principal.tenant_id,str(principal.user_id)) != (context.tenant_id,str(context.user_id)):
        raise HTTPException(403,'Thiếu danh tính BE đã xác minh')
    return context,principal


def permitted(principal,kind):
    if kind=='File':return any(principal.can(p) for p in tasks.PERMISSIONS.values())
    return kind in tasks.PERMISSIONS and principal.can(tasks.PERMISSIONS[kind])


def access_fingerprint(access):
    return hashlib.sha256(json.dumps([sorted(access.permissions),sorted(access.denied_permissions),access.is_static_admin]).encode()).hexdigest()


def freeze_access(params):
    return {**params,'_access_fingerprint':access_fingerprint(identity()[1].access)}


def check_access_snapshot(params,access):
    if not access or params.get('_access_fingerprint')!=access_fingerprint(access):
        raise HTTPException(403,'Quyền ERP đã thay đổi; cần yêu cầu xử lý mới')


def require(kind):
    context,principal=identity()
    if not permitted(principal,kind):
        raise HTTPException(403,'Không có quyền nghiệp vụ của tác vụ')
    return context


async def verify_external(context,kind,*,starting=True):
    if context.task_id is None:return
    from app.services.knowledge_db import verify_task
    await anyio.to_thread.run_sync(lambda:verify_task(context.task_id,context.user_id,context.tenant_id,kind,starting=starting))


def schema_parameters(kind,parameters):
    from app.schemas.reports import AggregateRequest,DraftRequest
    from app.schemas.presentations import PresentationRequest
    from app.schemas.summaries import SummaryRequest
    from app.schemas.tasks import ReviewParameters
    schema={'Aggregate':AggregateRequest,'Draft':DraftRequest,'Slide':PresentationRequest,
            'Summarize':SummaryRequest,'Review':ReviewParameters,'TaskExtract':ReviewParameters}.get(kind)
    if schema is None:raise HTTPException(422,'Không hỗ trợ tạo loại tác vụ này')
    result=schema.model_validate(parameters).model_dump()
    if not result.get('file_ids'):result.pop('file_ids',None)
    for key in ('user_id','tenant_id','roles'):result.pop(key,None)
    context=be_request.get()
    if 'doc_ids' in result and context:
        if not set(result['doc_ids']).issubset(context.doc_ids):raise HTTPException(403,'Tài liệu nằm ngoài whitelist')
    return result


def pin_file(parameters):
    """Keep an immutable, private source copy in upload root across API restarts."""
    if parameters.get('file_ids'):
        ids=list(dict.fromkeys([*([parameters['file_id']] if parameters.get('file_id') else []),*parameters['file_ids']]))
        if len(ids)>10:raise HTTPException(422,'Chỉ nhận tối đa 10 tệp đính kèm')
        pinned=[pin_file({'file_id':value}) for value in ids]
        return {**parameters,'file_id':'','file_ids':[p['_source_path'] for p in pinned],
                '_source_files':[{k:p[k] for k in ('_source_path','_source_checksum','_source_file_id')} for p in pinned]}
    file_id=parameters.get('file_id') or parameters.get('file_path')
    if not file_id:return parameters
    from app.services import storage
    source=storage.resolve(file_id,kinds=('upload',))
    if source.kind!='upload' or not source.path.resolve().is_relative_to(Path(get_settings().upload_dir).resolve()):
        raise HTTPException(403,'Nguồn phải là file upload đã tiếp nhận')
    storage.owned_upload(source)
    context,_=identity()
    folder=Path(get_settings().upload_dir)/'be_tasks'/str(context.tenant_id)/str(context.user_id)
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    content_hash=checksum(source.path)
    target=folder/(content_hash+source.suffix)
    if not target.exists():
        temporary=folder/(uuid.uuid4().hex+'.tmp')
        try:
            shutil.copyfile(source.path,temporary);temporary.chmod(0o600)
            if checksum(temporary)!=content_hash:raise HTTPException(409,'File nguồn thay đổi trong lúc tiếp nhận')
            os.replace(temporary,target)
        finally:temporary.unlink(missing_ok=True)
    elif checksum(target)!=content_hash:raise HTTPException(409,'Bản lưu file nguồn không toàn vẹn')
    return {**parameters,'_source_path':str(target.resolve()),'_source_checksum':content_hash,
            '_source_file_id':source.file_id,'file_id':str(target.resolve())}


def checksum(path):
    digest=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):digest.update(block)
    return digest.hexdigest()


async def submit(kind,parameters,notify=False):
    context=require(kind)
    await verify_external(context,kind)
    params=schema_parameters(kind,parameters)
    params=await anyio.to_thread.run_sync(lambda:pin_file(params))
    params=freeze_access(params)
    row,_=DeliveryState().submit(kind,params,context,notify=notify)
    return {'task_id':row['id'],'erp_task_id':row['external'],'status':row['status'],
            'detail_url':f"/api/tasks/{row['id']}"}


def owned(task_id):
    context,_=identity()
    row=DeliveryState().owned(task_id,context.tenant_id,context.user_id)
    require(row['kind'])
    if context.task_id is not None and context.task_id!=row['external']:raise HTTPException(404,'Task ID không khớp')
    return row


def public(row,detail=False):
    state=DeliveryState()
    with state.connect() as db:
        artifact=db.execute('SELECT * FROM artifacts WHERE job=? AND deleted=0 AND expires>?',
                            (row['id'],time.time())).fetchone()
    result=json.loads(row['result']) if detail and row['result'] else None
    if row['status']=='Completed' and row['kind'] in {'Aggregate','Draft','Slide','File'} and not artifact:result=None
    if result is not None and row['kind']=='Draft' and row['status'] in {'Completed','Cancelled'}:
        from app.services.draft_status import describe_result
        result=describe_result(result)
    if result is not None and not artifact:
        result={**result,'download_url':'','output_file_url':'','artifact':None}
    value=dict(id=row['id'],task_id=row['id'],erp_task_id=row['external'],kind=row['kind'],status=row['status'],
        progress=row['progress'],stage=row['stage'],created_at=row['created'],updated_at=row['updated'],
        retry_of_task_id=row['retry_of'],notify_on_finish=bool(row['notify']),
        can_retry=row['status']=='Failed' and row['kind'] in tasks.OPERATIONS and bool(json.loads(row['parameters']).get('request') or json.loads(row['parameters']).get('_source_path')),output_deleted=row['status']=='Completed' and (row['result'] is None or (row['kind'] in {'Aggregate','Draft','Slide','File'} and not bool(artifact))),
        download_url=f"/api/reports/download/{artifact['name']}" if artifact else '',
        error_code=row['error_code'],acknowledged_at=row['acknowledged'],
        scope_policy='request_snapshot',request_id=json.loads(row['context']).get('request_id',''))
    if detail:value.update(result=result)
    return value


def sources(result,context,params):
    found=[];seen=set()
    def add(item):
        key=json.dumps(item,sort_keys=True,default=str)
        if key not in seen:found.append(item);seen.add(key)
        if len(found)>5000:raise ValueError('Too many source references')
    def walk(value):
        if isinstance(value,dict):
            if isinstance(value.get('locator'),dict) and value.get('snippet'):
                walk({**value['locator'],'text':value['snippet']})
            if value.get('query_id') and value.get('source_tables'):
                add({k:value[k] for k in ('query_id','source_tables','source_columns','conditions','row_count','truncated','warnings','scope_tenant_id','observed_at') if k in value})
            elif value.get('doc_id') and (value.get('text') or value.get('quote')):
                doc=str(value['doc_id'])
                if doc.startswith('sql:') and doc not in context.doc_ids:raise PermissionError('Nguồn ngoài snapshot quyền')
                if not doc.startswith('sql:') and not get_settings().shared_legal_search_enabled:
                    raise PermissionError('Nguồn luật chưa được bật')
                add({k:value[k] for k in ('doc_id','text','quote','page','section','point_id','chunk_index') if k in value})
            elif value.get('file_id') and (value.get('text') or value.get('quote')):
                add({k:value[k] for k in ('file_id','text','quote','page','section') if k in value})
            for item in value.values():walk(item)
        elif isinstance(value,list):
            for item in value:walk(item)
    walk(result)
    if params.get('_source_file_id'):add({'file_id':params['_source_file_id']})
    for item in params.get('_source_files',[]):add({'file_id':item['_source_file_id']})
    return found


def clean(value):
    hidden={'output_path','file_path','_source_path','_source_checksum','_source_file_id','_source_files','storage_bucket',
            'storage_object_key','source_url','output_file_url','lease_token','_uc37','token','access_token','secret_key','password'}
    if isinstance(value,dict):return {k:clean(v) for k,v in value.items() if k.lower() not in hidden}
    if isinstance(value,list):return [clean(v) for v in value]
    return value


def publish_artifact(row,result):
    if not result.get('output_path'):return None
    from app.services.storage import resolve_output
    source=resolve_output(str(result['output_path'])).path
    if source.stat().st_size>get_settings().be_task_max_artifact_bytes:raise ValueError('Artifact too large')
    folder=Path(get_settings().be_task_artifact_dir).resolve();folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    name=f"task-{row['id']}-{uuid.uuid4().hex}{source.suffix}"
    target=folder/name;temporary=folder/(name+'.tmp')
    try:
        shutil.copyfile(source,temporary);temporary.chmod(0o600);os.replace(temporary,target)
    finally:temporary.unlink(missing_ok=True)
    return dict(name=name,sha256=checksum(target),size=target.stat().st_size,
                expires_at=time.time()+get_settings().be_task_artifact_ttl_seconds)


@asynccontextmanager
async def lease(row):
    lease_context=_leased_job.set(row['id'])
    parent=asyncio.current_task();lost=[]
    async def pulse():
        try:
            while True:
                await asyncio.sleep(max(1,get_settings().task_lease_seconds//3))
                DeliveryState().heartbeat(row)
        except Exception as exc:
            lost.append(exc);parent.cancel()
    heartbeat=asyncio.create_task(pulse())
    try:
        try:yield
        except asyncio.CancelledError:
            if lost:
                parent.uncancel();raise LeaseLost('Không gia hạn được lease') from lost[0]
            raise
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):await heartbeat
        _leased_job.reset(lease_context)


async def perform(row,function,args,kwargs):
    state=DeliveryState();params=json.loads(row['parameters']);context=RequestContext.model_validate_json(row['context'])
    token=active_job.set(row)
    from app.agents.progress import collecting,_emitter
    upstream=_emitter.get()
    stages={'plan':(10,'planning'),'step_start':(20,'gathering_sources'),
            'step_progress':(35,'processing'),'step_retry':(35,'retrying_step'),'step_done':(60,'synthesizing')}
    def progress(event,data):
        if event=='delivery_stage':
            allowed={'planning':10,'reading_files':20,'gathering_sources':25,'querying_database':30,'synthesizing':65,'checking_result':80,'exporting':95}
            if data.get('stage') in allowed:state.progress(row,allowed[data['stage']],data['stage'])
        if event in stages:state.progress(row,*stages[event])
        if upstream:upstream(event,data)
    try:
        async with (nullcontext() if _leased_job.get()==row['id'] else lease(row)):
            state.progress(row,5,'running')
            with collecting(progress):
                result=await asyncio.wait_for(function(*args,**kwargs),get_settings().task_execution_timeout_seconds)
            if not isinstance(result,dict):raise ValueError('Workflow must return an object')
            if row['kind']=='Draft':
                from app.services.draft_status import describe_result
                result=describe_result(result)
            if result.get('missing_input'):
                await recheck_access(row,context,params)
                output=clean(result)
                output.update(ai_task_id=row['id'],erp_task_id=row['external'],download_url='',output_file_url='',artifact=None,
                              scope_policy='request_snapshot')
                state.finish(row,output,needs_input=True)
                return output
            if result.get('error') or result.get('validation',{}).get('status')=='failed':
                raise ValueError('Workflow did not produce a validated result')
            if row['kind'] in {'Aggregate','Draft','Slide','File'} and not result.get('output_path'):
                raise ValueError('Workflow did not produce an artifact')
            state.progress(row,85,'checking_result')
            id_map={item['_source_path']:item['_source_file_id'] for item in params.get('_source_files',[])}
            if params.get('_source_path'):id_map[params['_source_path']]=params['_source_file_id']
            def restore_ids(value):
                if isinstance(value,dict):return {k:restore_ids(v) for k,v in value.items()}
                if isinstance(value,list):return [restore_ids(v) for v in value]
                if isinstance(value,str):return id_map.get(value,value)
                return value
            result=restore_ids(result)
            refs=sources(result,context,params)
            await recheck_access(row,context,params)
            state.progress(row,95,'exporting')
            artifact=await anyio.to_thread.run_sync(lambda:publish_artifact(row,result))
            output=clean(result)
            url=f"/api/reports/download/{artifact['name']}" if artifact else ''
            if artifact:output.update(file_name=artifact['name'],file_id='output:'+artifact['name'])
            output.update(ai_task_id=row['id'],erp_task_id=row['external'],download_url=url,
                          output_file_url=url,sources=refs,artifact=artifact,scope_policy='request_snapshot')
            state.finish(row,output,artifact)
            return output
    except BaseException as exc:
        from app.services.integration_errors import IntegrationError
        if isinstance(exc, IntegrationError):
            state.fail(row, exc.code, validation=exc.details if exc.code == 'VALIDATION_FAILED' else None)
            raise
        logging.getLogger(__name__).error('Delivery failed task_id=%s request_id=%s exception_type=%s',row['id'],context.request_id,type(exc).__name__)
        if not isinstance(exc,LeaseLost):state.fail(row,'INTERRUPTED' if isinstance(exc,asyncio.CancelledError) else 'EXECUTION_FAILED')
        if isinstance(exc,(asyncio.CancelledError,LeaseLost)):raise
        raise HTTPException(500,{'code':'EXECUTION_FAILED','task_id':row['id'],'request_id':context.request_id}) from None
    finally:active_job.reset(token)


async def inline(function,kind,args,kwargs):
    if active_job.get() is not None:
        require(kind)
        return await function(*args,**kwargs)
    context=require(kind)
    if kind=='File' and context.task_id:
        from app.services.knowledge_db import verify_task
        task=await anyio.to_thread.run_sync(lambda:verify_task(context.task_id,context.user_id,context.tenant_id,None))
        kind=task['TaskType']
        require(kind)
    await verify_external(context,kind)
    parameters=dict(inspect.signature(function).bind(*args,**kwargs).arguments)
    parameters=await anyio.to_thread.run_sync(lambda:pin_file(parameters))
    parameters=freeze_access(parameters)
    from app.db.ai_session import notify_on_finish
    row,created=DeliveryState().submit(kind,parameters,context,origin='inline',notify=notify_on_finish.get())
    if not created:
        if row['status']=='Completed':
            saved=public(row,True)['result']
            if saved is None:raise HTTPException(410,'Sản phẩm đã hết hạn hoặc bị xóa; cần tác vụ BE mới')
            return saved
        raise HTTPException(409,'Tác vụ đã nhận; hãy polling trạng thái hoặc gọi retry nếu lỗi')
    row=DeliveryState().claim(row['id'])
    bound=inspect.signature(function).bind(*args,**kwargs)
    if parameters.get('_source_path'):
        key='file_path' if 'file_path' in bound.arguments else 'file_id'
        bound.arguments[key]=parameters['_source_path']
    if parameters.get('_source_files'):bound.arguments['file_ids']=parameters['file_ids']
    return await perform(row,function,bound.args,bound.kwargs)


async def retry(task_id):
    previous=owned(task_id)
    if not public(previous)['can_retry']:raise HTTPException(409,'Tác vụ không hỗ trợ chạy lại với dữ liệu đã giữ')
    current=require(previous['kind']);old=RequestContext.model_validate_json(previous['context'])
    filters=old.filters.model_dump(exclude_none=True)
    for key,values in current.filters.model_dump(exclude_none=True).items():
        if key in {'sources','doc_types'} and not values:continue
        filters[key]=tuple(v for v in filters[key] if v in values) if key in filters else values
    if any(key in filters and not filters[key] for key in ('sources','doc_types')):
        filters['partition_ids']=()  # Empty optional strings must not reopen a prior selector.
    context=current.model_copy(update={'task_id':current.task_id or old.task_id,
        'doc_ids':tuple(d for d in old.doc_ids if d in current.doc_ids),'filters':ContextFilters.model_validate(filters)})
    await verify_external(context,previous['kind'])
    params=freeze_access(json.loads(previous['parameters']))
    if 'doc_ids' in params:params['doc_ids']=[d for d in params['doc_ids'] if d in context.doc_ids]
    row,_=DeliveryState().submit(previous['kind'],params,context,notify=bool(previous['notify']),retry_of=previous['id'])
    return {'task_id':row['id'],'retry_of_task_id':task_id,'status':row['status'],'detail_url':f"/api/tasks/{row['id']}"}


async def execute(row):
    async with lease(row):
        await _execute(row)


async def _execute(row):
    context=RequestContext.model_validate_json(row['context'])
    from app.services.knowledge_db import find_access
    access=await anyio.to_thread.run_sync(lambda:find_access(row['user'],row['tenant']))
    if access is None or access.tenant_id!=row['tenant']:raise PermissionError('Tài khoản không còn hợp lệ')
    with use_principal(Principal(row['tenant'],str(row['user']),'be',access)),activate_context(context):
        require(row['kind']);await verify_external(context,row['kind'])
        from app.services.task_queue import runner
        function=runner(tasks.OPERATIONS[row['kind']])
        params=json.loads(row['parameters'])
        check_access_snapshot(params,access)
        params.pop('_access_fingerprint',None)
        source_files=params.pop('_source_files',[])
        if source_files:
            from app.services.storage import resolve
            for item in source_files:
                path=resolve(item['_source_path'],kinds=('upload',)).path
                if await anyio.to_thread.run_sync(lambda:checksum(path))!=item['_source_checksum']:
                    raise ValueError('File nguồn không toàn vẹn')
            params['file_ids']=[item['_source_path'] for item in source_files]
        source=params.pop('_source_path',None);digest=params.pop('_source_checksum',None);params.pop('_source_file_id',None)
        if source:
            from app.services.storage import resolve
            path=resolve(source,kinds=('upload',)).path
            if await anyio.to_thread.run_sync(lambda:checksum(path))!=digest:raise ValueError('File nguồn không toàn vẹn')
            params['file_id']=str(path)
            if row['kind'] in {'Review','Summarize','TaskExtract'}:
                params.pop('file_id',None);params.update(file_path=str(path),file_name=path.name)
        await perform(row,function,(),params)


def cleanup():
    folder=Path(get_settings().be_task_artifact_dir).resolve()
    for item in DeliveryState().expired():
        path=folder/item['name']
        if path.resolve().is_relative_to(folder):path.unlink(missing_ok=True)
    # Unpublished copies from a crash/lease loss become unreachable immediately;
    # collect only files owned by this module after the configured retention.
    if folder.exists():
        with DeliveryState().connect() as db:
            known={r[0] for r in db.execute('SELECT name FROM artifacts WHERE deleted=0 AND expires>?',(time.time(),))}
        for path in folder.glob('task-*'):
            if path.name not in known and path.is_file() and path.stat().st_mtime<time.time()-get_settings().be_task_artifact_ttl_seconds:
                path.unlink(missing_ok=True)


async def serve():
    while True:
        row=None
        try:
            state=DeliveryState();state.recover();cleanup();row=state.claim()
            if row is None:
                await asyncio.sleep(get_settings().task_worker_poll_seconds);continue
            await execute(row)
        except asyncio.CancelledError:
            if row:DeliveryState().fail(row,'INTERRUPTED')
            raise
        except Exception:
            if row:DeliveryState().fail(row)
            await asyncio.sleep(get_settings().task_worker_poll_seconds)


async def artifact_response(name):
    from fastapi.responses import FileResponse
    from app.api.files import MEDIA_TYPES
    context,_=identity()
    if Path(name).name!=name:raise HTTPException(404,'Không tìm thấy sản phẩm')
    state=DeliveryState();artifact=state.artifact(name,context.tenant_id,context.user_id)
    require(artifact['kind'])
    check_access_snapshot(json.loads(artifact['parameters']),identity()[1].access)
    saved=RequestContext.model_validate_json(artifact['context'])
    if context.task_id is not None and context.task_id!=saved.task_id:raise HTTPException(404,'Task ID không khớp')
    await verify_external(saved,artifact['kind'],starting=False)
    folder=Path(get_settings().be_task_artifact_dir).resolve();path=folder/name
    if not path.resolve().is_relative_to(folder) or not path.is_file():raise HTTPException(404,'Không tìm thấy sản phẩm')
    if await anyio.to_thread.run_sync(lambda:checksum(path)) != artifact['checksum']:
        raise HTTPException(409,'File bàn giao không toàn vẹn')
    state.artifact(name,context.tenant_id,context.user_id,count=True)
    return FileResponse(path,media_type=MEDIA_TYPES.get(path.suffix,'application/octet-stream'),filename=name,
        headers={'Cache-Control':'private, no-store','X-Content-SHA256':artifact['checksum']})


async def source_response(row):
    from fastapi.responses import FileResponse
    from app.services.storage import resolve
    await assert_readable(row)
    params=json.loads(row['parameters']);source=params.get('_source_path')
    if not source:raise HTTPException(404,'Không có file nguồn được giữ lại')
    path=resolve(source,kinds=('upload',)).path
    if await anyio.to_thread.run_sync(lambda:checksum(path))!=params['_source_checksum']:raise HTTPException(409,'File nguồn không toàn vẹn')
    return FileResponse(path,filename=Path(params.get('_source_file_id','source.bin')).name,
                        headers={'Cache-Control':'private, no-store'})


async def assert_readable(row):
    check_access_snapshot(json.loads(row['parameters']),identity()[1].access)
    await verify_external(RequestContext.model_validate_json(row['context']),row['kind'],starting=False)


async def recheck_access(row,context,params):
    from app.services.knowledge_db import find_access
    access=await anyio.to_thread.run_sync(lambda:find_access(context.user_id,context.tenant_id))
    if access is None or access.user_id!=context.user_id or access.tenant_id!=context.tenant_id:
        raise PermissionError('Tài khoản không còn hợp lệ')
    check_access_snapshot(params,access)
    if not permitted(Principal(context.tenant_id,str(context.user_id),'be',access),row['kind']):
        raise PermissionError('Quyền nghiệp vụ đã thay đổi')
    await verify_external(context,row['kind'])
