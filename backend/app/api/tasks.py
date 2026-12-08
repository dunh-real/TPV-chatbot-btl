"""API UC37: tác vụ, kết quả/phiên bản, chạy lại, xóa đầu ra và thông báo riêng."""
import mimetypes
import time
from datetime import datetime, timezone
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.db.ai_session import repository
from app.schemas.tasks import TaskCreate, TaskKind, TaskStatus, TaskNotify, TaskAcknowledge
from app.services import tasks, task_queue
from app.core.config import get_settings
from app.services import report_delivery as delivery
from app.services.delivery_state import DeliveryState
from app.services.object_storage import ObjectStorage, parse_reference

def no_store(response: Response):
    response.headers['Cache-Control']='private, no-store'


router = APIRouter(prefix="/api/tasks", tags=["tasks-uc37"], dependencies=[Depends(no_store)])


def utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value


@router.get("")
async def list_tasks(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                     status: TaskStatus | None = None, kind: TaskKind | None = None,
                     since: datetime | None = None, until: datetime | None = None,
                     erp_task_id: int | None = Query(None,ge=1)):
    if since and until and utc(since) > utc(until):
        raise HTTPException(422, "Khoảng thời gian không hợp lệ")
    if get_settings().knowledge_sync_enabled:
        context,_=delivery.identity()
        rows,total=DeliveryState().list_owned(context.tenant_id,context.user_id,page,page_size,status,kind,
            utc(since).replace(tzinfo=timezone.utc).timestamp() if since else None,
            utc(until).replace(tzinfo=timezone.utc).timestamp() if until else None,erp_task_id)
        principal=delivery.identity()[1]
        rows=[r for r in rows if delivery.permitted(principal,r['kind'])]
        return dict(items=[delivery.public(r) for r in rows],total=total,page=page,page_size=page_size)
    async with repository() as repo:
        return await tasks.list_tasks(repo, page, page_size, status, kind, utc(since), utc(until))


@router.post("", status_code=202)
async def create_task(request: TaskCreate):
    try:
        if get_settings().knowledge_sync_enabled:
            return await delivery.submit(request.kind,request.parameters,request.notify_on_finish)
        async with repository() as repo:
            task_id = await task_queue.submit(repo, request.kind, request.parameters, request.notify_on_finish)
            return {"task_id": task_id, "status": "Queued", "detail_url": f"/api/tasks/{task_id}"}
    except ValidationError as exc:
        raise HTTPException(422, "Tham số không hợp lệ cho loại tác vụ") from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(422, "Không đọc được file nguồn hoặc tham số tác vụ") from exc


@router.get("/notifications")
async def notifications(limit: int = Query(30, ge=1, le=100)):
    if get_settings().knowledge_sync_enabled:
        context,principal=delivery.identity()
        rows,_=DeliveryState().list_owned(context.tenant_id,context.user_id,1,100)
        return {'items':[delivery.public(r) for r in rows if r['notify'] and not r['read_at']
            and r['status'] in tasks.TERMINAL and delivery.permitted(principal,r['kind'])][:limit]}
    async with repository() as repo:
        return {"items": await tasks.notifications(repo, limit)}


@router.patch("/notifications/{task_id}/read", status_code=204)
async def mark_read(task_id: int):
    if get_settings().knowledge_sync_enabled:
        DeliveryState().update_owned(delivery.owned(task_id),read_at=time.time())
        return Response(status_code=204)
    async with repository() as repo:
        await tasks.mark_read(repo, task_id)
    return Response(status_code=204)


@router.get("/{task_id}")
async def detail(task_id: int):
    if get_settings().knowledge_sync_enabled:
        row=delivery.owned(task_id)
        await delivery.assert_readable(row)
        return delivery.public(row,True)
    async with repository() as repo:
        return await tasks.detail(repo, task_id)


@router.post("/{task_id}/retry", status_code=202)
async def retry(task_id: int):
    if get_settings().knowledge_sync_enabled:return await delivery.retry(task_id)
    async with repository() as repo:
        new_id = await task_queue.retry(repo, task_id)
        return {"task_id": new_id, "retry_of_task_id": task_id, "status": "Queued"}


@router.patch("/{task_id}/notify")
async def notify(task_id: int, request: TaskNotify):
    if get_settings().knowledge_sync_enabled:
        DeliveryState().update_owned(delivery.owned(task_id),notify=int(request.enabled))
        return {'notify_on_finish':request.enabled}
    async with repository() as repo:
        row = await tasks.get_task(repo, task_id, locked=True)
        if row["UserId"] != repo.user_id:
            raise HTTPException(403, "Chỉ chủ tác vụ được đổi thiết lập thông báo")
        await repo.patch("Tasks", task_id, NotifyOnFinish=request.enabled)
        await tasks.audit(repo, task_id, "TaskNotifyChanged")
    return {"notify_on_finish": request.enabled}


@router.delete("/{task_id}/output", status_code=204)
async def delete_output(task_id: int):
    if get_settings().knowledge_sync_enabled:
        row=delivery.owned(task_id)
        from app.agents.quyen import QUYEN_TAC_VU_XOA
        if not delivery.identity()[1].can(QUYEN_TAC_VU_XOA):raise HTTPException(403,'Thiếu quyền xóa đầu ra')
        DeliveryState().delete_output(row)
        return Response(status_code=204)
    async with repository() as repo:
        await tasks.delete_output(repo, task_id)
    return Response(status_code=204)


async def stream(reference, filename):
    from app.api.documents import _OriginalResponse
    try:
        bucket, key = parse_reference(reference)
        content = await anyio.to_thread.run_sync(lambda: ObjectStorage().open(bucket, key))
    except Exception as exc:
        raise HTTPException(502, "Không đọc được file trên kho lưu trữ") from exc
    return _OriginalResponse(content, media_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
                 "Cache-Control": "private, no-store"})


@router.get("/{task_id}/result")
async def result(task_id: int, version_id: int | None = None):
    if get_settings().knowledge_sync_enabled:
        row=delivery.owned(task_id)
        if version_id is not None:raise HTTPException(422,'Phiên bản AI được phân biệt bằng task_id/retry_of_task_id')
        await delivery.assert_readable(row)
        data=delivery.public(row,True)
        if row['status']!='Completed':raise HTTPException(409,'Tác vụ chưa hoàn tất')
        if data['download_url']:
            return await delivery.artifact_response(data['download_url'].rsplit('/',1)[-1])
        if data['result'] is None:raise HTTPException(404,'Không có kết quả')
        return JSONResponse(data['result'],headers={'Cache-Control':'private, no-store'})
    async with repository() as repo:
        row = await tasks.get_task(repo, task_id)
        if tasks.metadata(row).get("output_deleted"):
            raise HTTPException(404, "Đầu ra đã được xóa")
        if row["Status"] != "Completed":
            raise HTTPException(409, "Tác vụ chưa có kết quả hoàn thành")
        reference, content = row["OutputFileUrl"], row["ResultJson"]
        if version_id is not None:
            owner, owner_id = await tasks.output_owner(repo, row)
            table = repo.table("OutputVersions")
            versions = await repo.rows("OutputVersions", table.c.Id == version_id,
                table.c.OwnerType == owner,
                table.c.OwnerId == owner_id)
            if not versions:
                raise HTTPException(404, "Không tìm thấy phiên bản của tác vụ")
            reference, content = versions[0]["FileUrl"], versions[0]["ContentJson"]
    if reference:
        return await stream(reference, row["TextSearch"] or f"task-{task_id}.bin")
    return JSONResponse(tasks.clean(tasks.load(content)), headers={
        "Content-Disposition": f'attachment; filename="task-{task_id}.json"', "Cache-Control": "private, no-store"})


@router.get("/{task_id}/source")
async def source(task_id: int):
    if get_settings().knowledge_sync_enabled:
        return await delivery.source_response(delivery.owned(task_id))
    async with repository() as repo:
        row = await tasks.get_task(repo, task_id)
        reference = tasks.payload(row).get("source_url")
        if not reference:
            owner, owner_id = await tasks.output_owner(repo, row)
            refs = repo.table("SourceReferences")
            sources = await repo.rows("SourceReferences", refs.c.OwnerType == owner, refs.c.OwnerId == owner_id)
            reference = next((s["ExternalSourceRef"] for s in sources
                if (s["ExternalSourceRef"] or '').startswith(('s3:', 'minio:'))), None)
        if not reference:
            raise HTTPException(404, "Tác vụ không có file nguồn được lưu bền")
        name = tasks.payload(row).get("source_name") or tasks.payload(row).get("file_name") or "source.bin"
    return await stream(reference, name)


@router.get("/{task_id}/template")
async def template(task_id: int):
    if get_settings().knowledge_sync_enabled:
        delivery.owned(task_id)
        raise HTTPException(404,'Phiên bản mẫu do BE quản lý, chưa có contract tải mẫu qua AI')
    async with repository() as repo:
        row = await tasks.get_task(repo, task_id)
        if tasks.metadata(row).get("output_deleted"):
            raise HTTPException(404, "Đầu ra đã được xóa")
        data = await tasks.latest_output(repo, row)
        if not isinstance(data, dict) or not data.get("template_id") or not data.get("template_version"):
            raise HTTPException(404, "Không có phiên bản mẫu được ghi nhận")
        table = repo.table("TemplateVersions")
        versions = await repo.rows("TemplateVersions", table.c.TemplateId == data["template_id"],
                                   table.c.VersionNo == data["template_version"])
        if not versions:
            raise HTTPException(404, "Không tìm thấy phiên bản mẫu đã sử dụng")
    return await stream(versions[0]["FileUrl"], versions[0]["FileName"])


@router.post("/{task_id}/ack")
async def acknowledge(task_id: int, request: TaskAcknowledge):
    if not get_settings().knowledge_sync_enabled:
        raise HTTPException(409,'ACK bàn giao chỉ dùng trong chế độ BE')
    row=delivery.owned(task_id)
    await delivery.assert_readable(row)
    DeliveryState().acknowledge(row,request.sha256)
    return {'task_id':task_id,'acknowledged':True}
