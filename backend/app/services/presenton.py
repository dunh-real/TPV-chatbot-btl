"""Client gọi Presenton - công cụ dựng bộ slide chạy trong Docker.

    tóm tắt số liệu (do code dựng) ──> Presenton ──> .pptx tải về data/output

VÌ SAO DÙNG PRESENTON THAY VÌ TỰ DỰNG

Bản tự dựng (`app.documents.pptx_builder`) vẫn còn và vẫn là đường lùi, nhưng nó
để LLM viết gạch đầu dòng, và ba lần chạy liên tiếp đều ra những câu như "Phòng
Kinh doanh và Kỹ thuật thiếu số liệu" - tên đơn vị model tự chọn, không có trong
dữ liệu. Presenton nhận một bản tóm tắt số liệu ĐÃ CHỐT và chỉ làm việc trình
bày, nên phần bịa đặt thu hẹp lại đúng bằng phần chữ dẫn dắt.

RANH GIỚI KHÔNG ĐỔI

Số liệu ERP do discovery lấy và SQL tổng hợp. Presenton không được nối vào
CSDL, không nhận câu hỏi gốc của người dùng, chỉ nhận bản tóm tắt. Và bộ slide nó
trả về vẫn bị đối chiếu số một lần nữa trước khi giao cho người dùng.

XÁC THỰC

Bản Presenton mới bắt đăng nhập trên `/api/v1/*` và trả về **cookie phiên**
(`presenton_session`), không phải bearer token. `httpx.AsyncClient` tự giữ cookie
nên chỉ cần đăng nhập một lần cho mỗi client; phiên hết hạn thì lần gọi sau nhận
401/428 và ta đăng nhập lại đúng một lần.

Tài khoản được tạo lần đầu qua `/api/v1/auth/setup` - xem `docker/presenton.yml`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.config import Settings, get_settings
from app.documents.font_slide import doi_font
from app.documents.pptx_svg import them_png_du_phong

logger = logging.getLogger(__name__)

# Mã Presenton trả về khi chưa có tài khoản nào được tạo.
_SETUP_REQUIRED = 428


class PresentonError(RuntimeError):
    """Không dựng được bộ slide bằng Presenton (mạng, xác thực, hoặc render hỏng)."""


@dataclass(slots=True)
class Deck:
    """Bộ slide Presenton vừa dựng xong."""

    presentation_id: str
    content: bytes
    remote_path: str
    edit_path: str = ""
    elapsed_seconds: float = 0.0


class PresentonClient:
    def __init__(self, settings: Settings | None = None,
                 client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings or get_settings()
        # Timeout của TỪNG request, không phải của cả lượt dựng slide: việc dựng
        # kéo dài vài phút và được theo dõi bằng vòng poll bên dưới.
        self._client = client or httpx.AsyncClient(
            base_url=self.settings.presenton_url.rstrip("/"),
            timeout=httpx.Timeout(60.0, connect=10.0),
            follow_redirects=True,
        )
        self._logged_in = False
        self._templates: dict[str, dict[str, Any]] = {}

    async def close(self) -> None:
        await self._client.aclose()

    # ---------------------------------------------------------------- auth --
    async def _login(self, *, force: bool = False) -> None:
        if self._logged_in and not force:
            return
        username = self.settings.presenton_username
        password = self.settings.presenton_password
        if not username or not password:
            # Presenton bản cũ không bắt đăng nhập; bản mới sẽ tự báo 428 ở
            # request đầu tiên và thông báo đó rõ hơn bất cứ câu đoán nào ở đây.
            self._logged_in = True
            return

        try:
            response = await self._client.post(
                "/api/v1/auth/login", json={"username": username, "password": password})
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == _SETUP_REQUIRED:
                raise PresentonError(
                    "Presenton chưa được khởi tạo tài khoản. Chạy một lần:\n"
                    f'  curl -X POST {self.settings.presenton_url}/api/v1/auth/setup '
                    f'-H "Content-Type: application/json" '
                    f"-d '{{\"username\":\"{username}\",\"password\":\"...\"}}'"
                ) from exc
            raise PresentonError(
                f"Đăng nhập Presenton thất bại ({exc.response.status_code}). "
                "Kiểm tra PRESENTON_USERNAME / PRESENTON_PASSWORD trong .env."
            ) from exc
        except httpx.HTTPError as exc:
            raise PresentonError(f"Không kết nối được Presenton: {exc}") from exc

        self._logged_in = True

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Gọi API, tự đăng nhập lại đúng một lần khi phiên hết hạn."""
        await self._login()
        response = await self._client.request(method, url, **kwargs)
        if response.status_code in (401, 403, _SETUP_REQUIRED):
            await self._login(force=True)
            response = await self._client.request(method, url, **kwargs)
        return response

    # ----------------------------------------------------------- dựng slide --
    async def generate(self, content: str, *, n_slides: int, instructions: str = "",
                       slides_markdown: list[str] | None = None,
                       template: str | None = None, language: str = "Vietnamese",
                       font: str | None = None) -> Deck:
        """Dựng bộ slide và tải file về dạng bytes. Chặn cho tới khi xong hoặc lỗi.

        `slides_markdown` là đường đang dùng: một chuỗi markdown = một slide.
        Presenton bỏ hẳn bước tự lập dàn ý, chỉ chọn layout và render - nên nội
        dung, thứ tự và số lượng slide do bên này quyết, và nó chạy nhanh hơn
        hẳn (khoảng 60 giây thay vì 4 phút).
        """
        started = time.monotonic()
        task_id = await self._start(content, n_slides=n_slides, instructions=instructions,
                                    slides_markdown=slides_markdown,
                                    template=template, language=language)
        result = await self._wait(task_id)

        remote_path = str(result.get("path") or "")
        if not remote_path:
            raise PresentonError("Presenton báo xong nhưng không trả về đường dẫn file.")

        # Ép font ngay sau khi tải: Presenton không có tham số font, và file
        # xuống đây đã là .pptx thật nên sửa ở đây là chỗ rẻ nhất.
        noi_dung = await asyncio.to_thread(them_png_du_phong, await self._download(remote_path))
        target_font = self.settings.presenton_font if font is None else font
        if target_font:
            noi_dung = await asyncio.to_thread(doi_font, noi_dung, target_font)

        return Deck(
            presentation_id=str(result.get("presentation_id") or ""),
            content=noi_dung,
            remote_path=remote_path,
            edit_path=str(result.get("edit_path") or ""),
            elapsed_seconds=round(time.monotonic() - started, 1),
        )

    async def _start(self, content: str, *, n_slides: int, instructions: str,
                     slides_markdown: list[str] | None,
                     template: str | None, language: str) -> str:
        body: dict[str, Any] = {
            "content": content,
            "n_slides": n_slides,
            "template": template or self.settings.presenton_template,
            "export_as": "pptx",
            # Đã tự soạn slide bìa thì đừng để Presenton chèn thêm một cái nữa.
            "include_title_slide": not slides_markdown,
            "language": language,
        }
        if slides_markdown:
            body["slides_markdown"] = slides_markdown
        if instructions:
            body["instructions"] = instructions

        try:
            response = await self._request(
                "POST", "/api/v1/ppt/presentation/generate/async", json=body)
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            raise PresentonError(
                f"Presenton từ chối yêu cầu ({exc.response.status_code}): "
                f"{exc.response.text[:200]}") from exc
        except httpx.HTTPError as exc:
            raise PresentonError(f"Không gọi được Presenton: {exc}") from exc

        task_id = str(data.get("id") or "")
        if not task_id:
            raise PresentonError("Presenton không trả về mã tác vụ.")
        logger.info("Presenton bắt đầu dựng slide, task=%s", task_id)
        return task_id

    async def _wait(self, task_id: str) -> dict[str, Any]:
        """Hỏi trạng thái tới khi xong. Trạng thái lỗi của Presenton là "error"."""
        deadline = time.monotonic() + self.settings.presenton_max_wait_seconds
        while True:
            if time.monotonic() > deadline:
                raise PresentonError(
                    f"Presenton chưa dựng xong sau "
                    f"{int(self.settings.presenton_max_wait_seconds)}s.")
            await asyncio.sleep(self.settings.presenton_poll_interval)

            try:
                response = await self._request(
                    "GET", f"/api/v1/ppt/presentation/status/{task_id}")
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPError as exc:
                raise PresentonError(f"Mất liên lạc với Presenton khi đang dựng: {exc}") from exc

            status = str(payload.get("status") or "")
            if status == "completed":
                return payload.get("data") or payload
            if status in ("error", "failed"):
                raise PresentonError(f"Presenton dựng slide thất bại: {_ly_do(payload)}")

    async def _download(self, remote_path: str) -> bytes:
        """Đổi đường dẫn export trên đĩa sang route file tĩnh của Presenton."""
        if remote_path.startswith("/") and not remote_path.startswith("/app_data/") and "/exports/" in remote_path:
            remote_path = "/app_data/exports/" + remote_path.split("/exports/", 1)[1]
        try:
            response = await self._request("GET", "/" + remote_path.lstrip("/"))
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PresentonError(f"Không tải được file slide từ Presenton: {exc}") from exc

        if not response.content:
            raise PresentonError("Presenton trả về file rỗng.")
        return response.content

    # ------------------------------------------- dựng thẳng (chỉ render) --
    # Đường mặc định của workflow 5 (`presenton_render_mode = "direct"`): backend
    # tự điền layout của template, Presenton chỉ lưu, render và xuất file - không
    # bước nào gọi LLM bên Presenton. Xem `app.documents.slide_deck`.
    async def _json(self, method: str, url: str, action: str, **kwargs) -> Any:
        try:
            response = await self._request(method, url, **kwargs)
            response.raise_for_status()
            return response.json() if response.content else {}
        except httpx.HTTPStatusError as exc:
            raise PresentonError(f"Presenton từ chối {action} ({exc.response.status_code}): "
                                 f"{exc.response.text[:200]}") from exc
        except httpx.HTTPError as exc:
            # Timeout của httpx không mang message: thiếu tên lỗi thì câu báo cụt "khi xuất pptx: ".
            raise PresentonError(f"Không gọi được Presenton khi {action}: "
                                 f"{type(exc).__name__} {exc}".rstrip()) from exc
        except ValueError as exc:
            raise PresentonError(f"Presenton trả về dữ liệu không đọc được khi {action}.") from exc

    async def get_template(self, name: str | None = None) -> dict[str, Any]:
        """Layout + theme của template, đọc từ chính Presenton đang chạy và giữ lại.

        Không đóng gói sẵn bản sao: layout phải khớp đúng renderer đang chạy, nâng
        cấp image Presenton thì bản sao cũ sẽ lệch mà không ai biết.
        """
        name = name or self.settings.presenton_template
        cached = self._templates.get(name)
        if cached is not None:
            return cached
        raw = await self._json("GET", f"/api/v1/ppt/template/{name}", f"đọc template {name}")
        layouts = (raw.get("layouts") or {}).get("layouts") or []
        if not layouts or not raw.get("theme"):
            raise PresentonError(f"Template {name} không có layout hoặc theme.")
        template = {"id": raw.get("id") or name, "theme": raw["theme"],
                    "layouts": {layout["id"]: layout for layout in layouts}}
        self._templates[name] = template
        return template

    async def create_blank(self) -> str:
        data = await self._json("POST", "/api/v1/ppt/presentation/create/blank", "tạo deck trống")
        if not (pid := str(data.get("id") or "")):
            raise PresentonError("Presenton không trả về mã deck.")
        return pid

    async def update_deck(self, presentation_id: str, title: str, theme: dict[str, Any],
                          slides: list[dict[str, Any]]) -> None:
        await self._json("PATCH", "/api/v1/ppt/presentation/update", "lưu slide", json={
            "id": presentation_id, "n_slides": len(slides), "title": title,
            "theme": theme, "slides": slides})

    async def upload_image(self, content: bytes, filename: str) -> str:
        """Tải ảnh (biểu đồ PNG do code vẽ) lên Presenton, trả về đường dẫn dùng trong `ui` của slide.

        Lấy phần path (`/app_data/...`) chứ không lấy URL đầy đủ: URL tuyệt đối mang host mà
        Presenton tự thấy, còn trình duyệt xuất file bên trong container cần đường dẫn cùng
        origin - giống ảnh tĩnh của template (`/app_data/templates/...`).
        """
        data = await self._json("POST", "/api/v1/ppt/images/upload", f"tải ảnh {filename}",
                                files={"file": (filename, content, "image/png")})
        url = str(data.get("file_url") or "")
        path = urlparse(url).path if url else str(data.get("path") or "")
        if not path.startswith("/"):
            raise PresentonError(f"Presenton không trả về đường dẫn ảnh khi tải {filename}: {str(data)[:200]}")
        return path

    async def get_deck(self, presentation_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/v1/ppt/presentation/{presentation_id}", "đọc lại deck")

    async def export_deck(self, presentation_id: str, export_as: str = "pptx",
                          *, font: str | None = None) -> bytes:
        """Xuất file và tải về. Với .pptx thì ép font nếu có cấu hình/yêu cầu."""
        data = await self._json("POST", f"/api/v1/ppt/presentation/{presentation_id}/export",
                                f"xuất {export_as}", json={"export_as": export_as},
                                timeout=self.settings.presenton_export_timeout)
        if not (path := str(data.get("path") or "")):
            raise PresentonError("Presenton xuất xong nhưng không trả về đường dẫn file.")
        content = await self._download(path)
        if export_as == "pptx":
            # Ảnh SVG thuần (không PNG dự phòng): PowerPoint trên Windows không hiển thị/đòi sửa file.
            content = await asyncio.to_thread(them_png_du_phong, content)
        target_font = self.settings.presenton_font if font is None else font
        if export_as == "pptx" and target_font:
            content = await asyncio.to_thread(doi_font, content, target_font)
        return content

    async def delete_deck(self, presentation_id: str) -> None:
        """Xoá deck lỗi. Không ném lỗi: xoá hụt chỉ để lại rác, không làm hỏng kết quả."""
        try:
            await self._request("DELETE", f"/api/v1/ppt/presentation/{presentation_id}")
        except httpx.HTTPError as exc:
            logger.warning("Không xoá được deck %s trên Presenton: %s", presentation_id, exc)


def _ly_do(payload: dict[str, Any]) -> str:
    """Lôi câu lỗi thật ra khỏi phản hồi lỗi của Presenton.

    Chi tiết hữu ích nằm trong `error.detail` (thường là stderr của bước export),
    còn `message` chỉ nói "Presentation generation failed" - đọc xong không biết
    hỏng ở LLM hay ở khâu render.
    """
    error = payload.get("error")
    if isinstance(error, dict):
        detail = error.get("detail") or error.get("message") or ""
        if detail:
            return str(detail)[:300]
    if error:
        return str(error)[:300]
    return str(payload.get("message") or "không rõ nguyên nhân")[:300]


_client: PresentonClient | None = None


def get_presenton() -> PresentonClient:
    global _client
    if _client is None:
        _client = PresentonClient()
    return _client


async def close_presenton() -> None:
    """Đóng client dùng chung - gọi khi tắt ứng dụng hoặc kết thúc test."""
    global _client
    if _client is not None:
        await _client.close()
        _client = None
