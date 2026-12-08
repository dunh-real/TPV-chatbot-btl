"""Điểm vào FastAPI của backend TPV chatbot."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api import (agent, chat, documents, legal, mindmap, ocr, presenton_proxy,
                     presentations, reports, document_routings)
from app.api.identity import IdentityMiddleware
from app.core.config import get_settings
from app.agents.quyen import ThieuQuyen
from app.core.context import current_principal
from app.db.erp_session import dispose_erp_engine
from app.db.session import dispose_engine, healthcheck
from app.schemas.common import HealthResponse, RequestCheckResponse
from app.services.cache import get_cache
from app.services.conversation import get_memory
from app.services.llm import get_llm
from app.services.erp_discovery import watch_schema, close_discovery
from app.rag.vectorstore import get_vector_store

logger = logging.getLogger(__name__)
settings = get_settings()

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)


async def _warmup() -> None:
    """Nạp trước embedding + reranker để request đầu tiên không phải chờ."""
    import anyio

    def _load() -> None:
        from app.rag.embedding import get_embedder
        from app.rag.reranker import get_reranker

        get_embedder().encode(["khởi động"])
        get_reranker().score("khởi động", ["khởi động"])

    try:
        await anyio.to_thread.run_sync(_load)
        logger.info("Đã nạp sẵn embedding + reranker")
    except Exception as exc:  # noqa: BLE001
        logger.error("Warm-up model thất bại: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    store = get_vector_store()
    conversations = get_memory().store
    try:
        await store.ensure_collection()
        logger.info("Qdrant sẵn sàng: collection=%s", store.collection)
    except Exception as exc:  # noqa: BLE001 - vẫn cho app chạy để /health báo lỗi
        logger.error("Không khởi tạo được Qdrant: %s", exc)
    try:
        from app.db import ai_session
        if ai_session.enabled():
            await ai_session.tables()
        else:
            await conversations.ensure_collection()
        logger.info("Collection hội thoại sẵn sàng: %s", conversations.collection)
    except Exception as exc:  # noqa: BLE001
        # Không chặn app, nhưng phải kêu to: đây là bản gốc của lịch sử chat,
        # hỏng mà im lặng thì hội thoại mất mà không ai biết.
        logger.error("KHÔNG khởi tạo được collection hội thoại %s - lịch sử chat sẽ "
                     "không được lưu bền: %s", conversations.collection, exc)

    if settings.legal_versioning_enabled:
        # Bảng phiên bản VBQPPL + nguồn gốc câu trả lời (app.legal). create_all chỉ tạo
        # bảng còn thiếu, không đụng bảng/dữ liệu đang có.
        try:
            from app.db.session import create_all

            await create_all()
            logger.info("Bảng phiên bản VBQPPL sẵn sàng")
        except Exception as exc:  # noqa: BLE001
            logger.error("Không tạo được bảng phiên bản VBQPPL: %s", exc)

    if settings.warmup_models:
        await _warmup()

    schema_task = asyncio.create_task(watch_schema()) if settings.erp_database_url else None
    if settings.knowledge_sync_enabled:
        from app.services.report_delivery import serve as serve_tasks
    else:
        from app.services.task_queue import serve as serve_tasks
    task_worker = asyncio.create_task(serve_tasks()) if settings.task_worker_enabled and (settings.knowledge_sync_enabled or settings.ai_database_url) else None
    from app.services.knowledge_sync import serve as serve_knowledge
    knowledge_worker = asyncio.create_task(serve_knowledge()) if settings.knowledge_sync_enabled and settings.knowledge_worker_enabled else None
    try:
        yield
    finally:
        if knowledge_worker:
            knowledge_worker.cancel()
            with suppress(asyncio.CancelledError):
                await knowledge_worker
        if task_worker:
            task_worker.cancel()
            with suppress(asyncio.CancelledError):
                await task_worker
        if schema_task:
            schema_task.cancel()
            with suppress(asyncio.CancelledError):
                await schema_task
        await close_discovery()

    await store.close()
    await conversations.close()
    await presenton_proxy.close_client()
    await get_llm().close()
    await get_cache().close()
    await dispose_engine()
    await dispose_erp_engine()
    from app.db.ai_session import dispose
    await dispose()


app = FastAPI(
    title=settings.app_name,
    description="Multi-agent backend (LangGraph). POST /api/agent/chat tự định tuyến "
                "yêu cầu về một trong năm workflow: hỏi đáp, soát tài liệu, soạn văn bản, "
                "tổng hợp báo cáo, tạo slide.",
    version="0.1.0",
    lifespan=lifespan,
)

# Danh tính phải được đặt TRƯỚC khi handler chạy, và mọi handler đều cần nó - nên
# đây là middleware chứ không phải dependency gắn vào từng route: quên một route
# nghĩa là route đó lặng lẽ đọc số liệu của tenant mặc định.
app.add_middleware(IdentityMiddleware)
if settings.trust_identity_headers:
    logger.warning(
        "Danh tính header ở tuyến di sản ngoài biên BE vẫn đang bật. API /api/* "
        "yêu cầu shared token và user/tenant; chỉ cấp token này cho dịch vụ BE tin cậy."
    )

from app.api.integration import IntegrationMiddleware, be_headers
app.add_middleware(IntegrationMiddleware)

# Thêm sau cùng = nằm ngoài cùng, nên cả phản hồi lỗi của IdentityMiddleware
# cũng có header CORS. Ngược lại trình duyệt chỉ thấy "network error".
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-Id"],
)

# Request ID đi vào mọi dòng log trong cùng ngữ cảnh, kể cả threadpool.
_record_factory = logging.getLogRecordFactory()
def _traced_record(*args, _previous=_record_factory, **kwargs):
    record = _previous(*args, **kwargs)
    from app.core.runtime import request_id
    record.request_id = request_id.get() or "-"
    return record
logging.setLogRecordFactory(_traced_record)
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(name)s [%(request_id)s]: %(message)s"))

# Giao diện demo: phục vụ ngay từ backend để không phải dựng thêm web server và
# không phải mở CORS - mọi lời gọi API đều cùng origin với trang.
FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


class FreshStaticFiles(StaticFiles):
    """Giao diện phải luôn là bản mới nhất, không phải bản Cloudflare nhớ được.

    Mặc định Cloudflare coi .js/.css là tài nguyên tĩnh và giữ ở biên hàng chục
    phút. Với một trang web bình thường thì đó là quà; với trang demo đang sửa
    liên tục thì đó là bẫy: backend đã có mã mới mà người dùng vẫn chạy mã cũ,
    và không ai nghĩ tới cache khi đi tìm lỗi.

    `no-cache` KHÔNG phải là "đừng lưu" mà là "lưu thì lưu, nhưng phải hỏi lại
    trước khi dùng". Kèm ETag sẵn có của StaticFiles, lần hỏi lại nào không đổi
    cũng chỉ tốn một 304 rỗng - không đánh đổi băng thông để lấy tính đúng đắn.
    """

    def file_response(self, *args, **kwargs):  # type: ignore[override]
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


if FRONTEND_DIR.is_dir():
    app.mount("/ui", FreshStaticFiles(directory=FRONTEND_DIR, html=True), name="ui")
else:
    logger.warning("Không thấy thư mục giao diện %s - bỏ qua mount /ui", FRONTEND_DIR)

app.include_router(agent.router, dependencies=[Depends(be_headers)])
app.include_router(chat.router, dependencies=[Depends(be_headers)])
app.include_router(documents.router, dependencies=[Depends(be_headers)])
app.include_router(document_routings.router, dependencies=[Depends(be_headers)])
app.include_router(legal.router, dependencies=[Depends(be_headers)])
app.include_router(reports.router, dependencies=[Depends(be_headers)])
app.include_router(presentations.router, dependencies=[Depends(be_headers)])
app.include_router(mindmap.router, dependencies=[Depends(be_headers)])
app.include_router(ocr.router, dependencies=[Depends(be_headers)])
from app.api import tasks as tasks_api
app.include_router(tasks_api.router, dependencies=[Depends(be_headers)])
from app.api import admin
app.include_router(admin.router)


@app.get("/health", response_model=HealthResponse, tags=["system"])
async def health() -> HealthResponse:
    store = get_vector_store()
    qdrant_ok, points = False, 0
    try:
        points = await store.count()
        qdrant_ok = True
    except Exception as exc:  # noqa: BLE001
        logger.debug("Health check Qdrant lỗi: %s", exc)

    conversations = get_memory().store
    conversation_turns = 0
    try:
        from app.db import ai_session
        if ai_session.enabled():
            from sqlalchemy import func, select
            async with ai_session.repository() as repo:
                table = repo.table("ChatConversations")
                ids = select(table.c.Id).where(repo.scope(table), table.c.UserId == repo.user_id)
                messages = repo.table("ChatMessages")
                conversation_turns = (await repo.conn.execute(select(func.count()).select_from(messages)
                    .where(messages.c.ConversationId.in_(ids)))).scalar_one()
        else:
            conversation_turns = await conversations.count()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Health check collection hội thoại lỗi: %s", exc)

    llm_ok = await get_llm().health()
    from app.db import ai_session
    if get_settings().knowledge_sync_enabled:
        import anyio
        from app.services.knowledge_db import healthcheck as knowledge_health
        database_ok = await anyio.to_thread.run_sync(knowledge_health)
    else:
        database_ok = await ai_session.healthcheck()
    legal_ok = await healthcheck() if settings.legal_versioning_enabled else None
    from app.rag import embedding, reranker
    embedding_ok = embedding._embedder is not None
    reranker_ok = reranker._reranker is not None
    return HealthResponse(
        status="ok" if (qdrant_ok and llm_ok and embedding_ok and reranker_ok and database_ok and legal_ok is not False) else "degraded",
        qdrant=qdrant_ok,
        llm=llm_ok,
        embedding=embedding_ok,
        reranker=reranker_ok,
        database=database_ok,
        collection=store.collection,
        points=points,
        details={"business_database": database_ok, "legal_database": legal_ok,
                 "llm_model": settings.llm_model, "embedding_model": settings.embedding_model,
                 "reranker_model": settings.reranker_model,
                 "conversation_collection": conversations.collection,
                 "conversation_turns": str(conversation_turns)},
    )


@app.get("/health/request", response_model=RequestCheckResponse, tags=["system"],
         summary="Server nhận được request này ở dạng nào")
async def health_request(request: Request) -> RequestCheckResponse:
    """Soi đúng những gì server nhận được, để bên gọi tự chẩn đoán.

    `/health` trả lời "backend còn sống không", `/whoami` trả lời "backend nghĩ
    tôi là ai". Endpoint này trả lời câu thứ ba, và là câu tốn thời gian nhất khi
    tích hợp: "request của tôi tới nơi ở dạng nào".

    Lý do cần: trình duyệt bị CORS chặn KHÔNG trả về mã lỗi nào cho JavaScript -
    `fetch` chỉ ném `TypeError: Failed to fetch`. Mọi nguyên nhân khác nhau hẳn
    (server chết, sai địa chỉ, sai scheme, bị chặn origin) đều hiện ra cùng một
    câu "lỗi kết nối", nên đội giao diện không có gì để lần. Mở thẳng URL này
    trong một tab trình duyệt thì là điều hướng cùng origin, CORS không áp dụng,
    nên nó LUÔN trả lời được - kể cả khi mọi lời gọi fetch đang bị chặn.

    Không dội lại toàn bộ header: API này mở ra Internet và chưa có chốt token,
    nên một endpoint dội header là chỗ rò `Cookie`/`Authorization`. Chỉ trả về
    danh sách đã chọn, và danh sách origin đã khai thì chỉ trả cho lời gọi từ
    chính máy chủ (xem `tu_may_chu` bên dưới).
    """
    h = request.headers
    origin = h.get("origin")

    # Qua Cloudflare thì `request.client.host` luôn là 127.0.0.1 (tunnel nối vào
    # loopback), nên chỉ mình nó không phân biệt được người gọi ở đâu. Phải xét
    # thêm header của proxy.
    fwd_for, cf_ip = h.get("x-forwarded-for", ""), h.get("cf-connecting-ip", "")
    qua_proxy = bool(fwd_for or cf_ip)
    client_ip = cf_ip or fwd_for.split(",")[0].strip() or (
        request.client.host if request.client else "")
    tu_may_chu = not qua_proxy and client_ip in ("127.0.0.1", "::1", "testclient")

    scheme = h.get("x-forwarded-proto") or request.url.scheme
    cho_phep = None if origin is None else (
        "*" in settings.cors_origins or origin in settings.cors_origins)

    chuan_doan: list[str] = []
    if origin is None:
        chuan_doan.append(
            "Request không kèm header Origin, tức không phải gọi từ trang web "
            "(curl, Postman, hoặc server gọi server). CORS không áp dụng.")
    elif cho_phep:
        chuan_doan.append(f"Origin {origin} nằm trong danh sách cho phép - CORS không chặn.")
    else:
        chuan_doan.append(
            f"Origin {origin} KHÔNG có trong CORS_ORIGINS, nên trình duyệt sẽ "
            f"chặn và giao diện chỉ thấy 'Failed to fetch'. Thêm ĐÚNG chuỗi "
            f"'{origin}' vào CORS_ORIGINS trong backend/.env rồi khởi động lại "
            f"backend. Chuỗi này không có dấu '/' ở cuối và không có đường dẫn - "
            f"chép nguyên văn, đừng chép từ thanh địa chỉ.")

    if origin and origin.startswith("https://") and scheme == "http":
        chuan_doan.append(
            "Trang chạy HTTPS nhưng gọi API qua HTTP: trình duyệt chặn mixed "
            "content trước cả khi request rời máy. Đổi địa chỉ API sang https://.")

    principal = current_principal()
    if settings.trust_identity_headers and principal.source == "default":
        chuan_doan.append(
            f"Không nhận được X-Tenant-Id, đang dùng tenant mặc định "
            f"{principal.tenant_id} của .env. Số liệu trả về sẽ là của tenant này.")

    # Danh sách origin đã khai chỉ trả cho lời gọi từ chính máy chủ: biết chính
    # xác những origin nào được tin là thông tin có ích cho người tấn công, mà
    # người gỡ lỗi từ xa không cần - họ chỉ cần biết origin CỦA HỌ có qua không.
    da_khai = list(settings.cors_origins) if tu_may_chu else None
    if tu_may_chu:
        hong = [o for o in settings.cors_origins
                if o != "*" and (o.endswith("/") or o.strip() != o
                                 or "<" in o or ">" in o or o.count("/") != 2)]
        if hong:
            chuan_doan.append(
                f"CORS_ORIGINS có {len(hong)} dòng sai định dạng nên sẽ không bao "
                f"giờ khớp: {hong}. Origin chỉ gồm scheme://host[:port].")

    return RequestCheckResponse(
        origin=origin, cors_cho_phep=cho_phep, cors_da_khai=da_khai,
        host=h.get("host", ""), scheme=scheme, qua_proxy=qua_proxy,
        client_ip=client_ip, method=request.method,
        danh_tinh={"tenant_id": principal.tenant_id, "user_id": principal.user_id,
                   "source": principal.source},
        chuan_doan=chuan_doan,
        server_time=datetime.now().isoformat(timespec="seconds"),
    )


@app.exception_handler(ThieuQuyen)
async def _thieu_quyen(request: Request, exc: ThieuQuyen) -> JSONResponse:
    """Thiếu quyền là 403, không phải 500.

    Trả về cùng hình dạng `{"detail": ...}` như mọi lỗi khác, và câu chữ đã nêu
    rõ thiếu quyền nào - giao diện hiện thẳng được, không phải dịch lại.
    """
    logger.info("403 %s - %s", request.url.path, current_principal().describe())
    return JSONResponse(status_code=403, content={"detail": exc.message})


@app.exception_handler(PermissionError)
async def _sai_pham_vi(request: Request, exc: PermissionError) -> JSONResponse:
    return JSONResponse(status_code=403, content={"detail": "Không có quyền truy cập phạm vi dữ liệu này"})


from app.db.ai_session import AINotConfigured, DocumentNumberConflict


@app.exception_handler(AINotConfigured)
async def _chua_co_mssql(request: Request, exc: AINotConfigured) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(DocumentNumberConflict)
async def _trung_so_van_ban(request: Request, exc: DocumentNumberConflict) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get("/whoami", tags=["system"], summary="Backend đang thấy request này là ai")
async def whoami() -> dict[str, object]:
    """Danh tính mà backend đọc ra từ request, để đội làm giao diện tự đối chiếu.

    Không có nó thì lỗi tích hợp phổ biến nhất - gửi thiếu header rồi nhận số liệu
    của tenant mặc định - chỉ lộ ra khi ai đó thấy con số trong báo cáo là lạ.
    """
    principal = current_principal()
    return {
        "tenant_id": principal.tenant_id,
        "user_id": principal.user_id,
        # "token" = lấy từ tài khoản đăng nhập, "header" = client tự khai,
        # "default" = client không khai gì và đang dùng ERP_TENANT_ID của .env.
        "source": principal.source,
        "trust_identity_headers": settings.trust_identity_headers,
    }


@app.get("/", tags=["system"], include_in_schema=False)
async def root():
    """Vào thẳng giao diện nếu có, không thì trả về thông tin dịch vụ."""
    if FRONTEND_DIR.is_dir():
        return RedirectResponse(url="/ui/")
    return {"service": settings.app_name, "docs": "/docs", "health": "/health"}


# PHẢI đăng ký sau cùng. Proxy có một tuyến bắt ảnh ở gốc (`/{asset}`), xếp trước
# thì nó đứng chắn `/health`, `/docs`, `/openapi.json` - Starlette khớp tuyến theo
# đúng thứ tự khai báo.
app.include_router(presenton_proxy.router)
