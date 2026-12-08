"""Gắn danh tính vào từng request HTTP.

Đây là middleware ASGI thuần chứ không phải `BaseHTTPMiddleware`: `BaseHTTPMiddleware`
chạy ứng dụng phía dưới trong một task khác, nên `ContextVar` đặt ở đó không đi
xuống tới endpoint một cách chắc chắn. Viết thẳng ở tầng ASGI thì handler chạy
NGAY TRONG ngữ cảnh đã đặt, và điều đó đúng cho cả `/chat/stream` - streaming chỉ
là một `send` kéo dài, không phải một task mới.
"""

from __future__ import annotations

import logging

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

import dataclasses

from app.core.context import IdentityError, resolve_principal, use_principal
from app.services.access import resolve_access

logger = logging.getLogger(__name__)


class IdentityMiddleware:
    """Đọc danh tính từ request và đặt vào ngữ cảnh cho toàn bộ lời gọi bên dưới."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        if scope.get("path", "").startswith("/api/admin/"):
            # Admin dùng shared key; lượt test tự xác minh tài khoản dữ liệu ở endpoint.
            await self.app(scope, receive, send)
            return
        try:
            from app.core.runtime import be_request
            from app.core.context import Principal
            context = be_request.get()
            principal = (Principal(tenant_id=context.tenant_id, user_id=str(context.user_id), source="be")
                         if context else resolve_principal(headers))
            if not scope.get("path", "").startswith("/health"):
                principal = await _kem_quyen(principal)
            if context and (principal.tenant_id != context.tenant_id or principal.user_id != str(context.user_id)):
                from app.services.integration_errors import IntegrationError
                raise IntegrationError("TENANT_MISMATCH", "Danh tính ERP không khớp danh tính BE", 403)
            if headers.get("x-tenant-id") and principal.access is not None and int(headers["x-tenant-id"]) != principal.tenant_id:
                from app.services.integration_errors import IntegrationError
                raise IntegrationError("TENANT_MISMATCH", "Tenant trong header không khớp tài khoản ERP", 403)
        except IdentityError as exc:
            await JSONResponse(status_code=400, content={"detail": str(exc)})(
                scope, receive, send
            )
            return

        with use_principal(principal):
            from app.db.ai_session import notify_on_finish, erp_task_id
            raw_task = headers.get("x-erp-task-id", "")
            if raw_task and (not raw_task.isdigit() or int(raw_task) <= 0):
                await JSONResponse(status_code=400, content={"detail": "X-Erp-Task-Id phải là số nguyên dương"})(scope, receive, send)
                return
            erp_token = erp_task_id.set(int(raw_task) if raw_task else None)
            notification_token = notify_on_finish.set(headers.get("x-notify-on-finish", "").lower() == "true")
            _ghi_log_nguon(headers, scope)
            logger.debug("%s %s - %s", scope.get("method"), scope.get("path"),
                         principal.describe())
            try:
                await self.app(scope, receive, send)
            finally:
                notify_on_finish.reset(notification_token)
                erp_task_id.reset(erp_token)


# Đường dẫn bị thăm dò liên tục; ghi log chúng thì phần đáng đọc bị đẩy trôi.
_IM_LANG = ("/health", "/favicon.ico", "/ui/", "/static/", "/docs", "/openapi.json")


def _ghi_log_nguon(headers: dict[str, str], scope: Scope) -> None:
    """Ghi lại request đến TỪ ĐÂU, không chỉ tới đường dẫn nào.

    Log truy cập của uvicorn chỉ có IP và đường dẫn. Qua Cloudflare thì IP nào
    cũng như nhau, nên khi đội giao diện báo "không kết nối được" mà bên này
    nhìn log thì không phân biệt nổi: request của họ chưa tới, hay tới rồi bị
    CORS chặn, hay tới từ một giao diện khác. Ba nguyên nhân đó cần ba cách sửa.

    `Origin` là thứ trả lời được câu đó, và nó chỉ đáng ghi ở tuyến `/api` -
    `/health` bị thăm dò vài lần một phút.
    """
    path = str(scope.get("path") or "")
    if not path.startswith("/api") or path.startswith(_IM_LANG):
        return
    origin = headers.get("origin")
    if origin is None:
        # Không có Origin = không phải trình duyệt, hoặc điều hướng cùng origin.
        nguon = "không có Origin (không phải gọi chéo từ trình duyệt)"
    else:
        from app.core.config import get_settings

        cho_phep = get_settings().cors_origins
        ok = "*" in cho_phep or origin in cho_phep
        nguon = f"Origin={origin} ({'được phép' if ok else 'BỊ CORS CHẶN'})"
    logger.info("%s %s <- %s", scope.get("method"), path, nguon)


async def _kem_quyen(principal):
    """Gắn quyền đọc từ ERP vào danh tính, và lấy luôn tenant của tài khoản.

    Tenant phải theo TÀI KHOẢN chứ không theo header: người demo chọn một tài
    khoản thuộc tenant khác với `ERP_TENANT_ID` mặc định thì số liệu họ thấy phải
    là của tenant tài khoản đó. Để lệch hai thứ này là cách chắc chắn nhất để
    người dùng đọc số liệu của công ty khác mà không ai nhận ra.
    """
    if not principal.user_id:
        return principal
    from app.core.config import get_settings
    if get_settings().knowledge_sync_enabled or get_settings().erp_database_url.startswith("postgresql"):
        import anyio
        from app.services.knowledge_db import find_access
        access = await anyio.to_thread.run_sync(lambda: find_access(principal.user_id, principal.tenant_id))
    else:
        access = await resolve_access(principal.user_id)
    if access is None:
        return principal
    return dataclasses.replace(
        principal,
        access=access,
        tenant_id=access.tenant_id if access.tenant_id is not None else principal.tenant_id,
    )
