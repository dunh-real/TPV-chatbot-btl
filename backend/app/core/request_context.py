"""Trusted BE request envelope; roles describe context and never grant permissions."""
from contextlib import contextmanager
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError

from app.core import runtime
from app.services.integration_errors import IntegrationError

DocumentId = Annotated[str, Field(pattern=r"^sql:[1-9][0-9]*$", max_length=160)]


class BEIdentity(BaseModel):
    user_id: Annotated[StrictInt, Field(gt=0)] | None = None
    tenant_id: Annotated[StrictInt, Field(ge=0)] | None = None
    roles: list[StrictStr] = Field(default_factory=list, max_length=100)


class ContextFilters(BaseModel):
    """Only supported retrieval selectors are persisted; never arbitrary request data."""
    model_config = ConfigDict(frozen=True)
    partition_ids: tuple[StrictInt, ...] | None = None
    access_level_ids: tuple[StrictInt, ...] | None = None
    security_level_ids: tuple[StrictInt, ...] | None = None
    sources: tuple[StrictStr, ...] | None = None
    doc_types: tuple[StrictStr, ...] | None = None


class RequestContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    user_id: Annotated[StrictInt, Field(gt=0)]
    tenant_id: Annotated[StrictInt, Field(ge=0)]
    roles: tuple[str, ...] = ()
    doc_ids: tuple[DocumentId, ...] = ()
    filters: ContextFilters = Field(default_factory=ContextFilters)
    task_id: Annotated[StrictInt, Field(gt=0)] | None = None
    request_id: str = ""


def positive_header(headers, key, *, allow_zero=False, required=True):
    raw = headers.get(key)
    if raw is None and not required:
        return None
    if raw is None:
        raise IntegrationError("INVALID_REQUEST", f"Thiếu header {key}", 422)
    if not raw.isascii() or not raw.isdigit() or (int(raw) == 0 and not allow_zero):
        raise IntegrationError("INVALID_REQUEST", f"{key} phải là số nguyên {'không âm' if allow_zero else 'dương'}", 422)
    return int(raw)


def document_ids(values):
    from pydantic import TypeAdapter
    try:
        return tuple(dict.fromkeys(TypeAdapter(list[DocumentId]).validate_python(values)))
    except ValidationError as exc:
        raise IntegrationError("INVALID_REQUEST", "doc_ids phải là danh sách ID dạng sql:{Id}", 422) from exc


def build_context(headers, payload, path, request_id):
    user = positive_header(headers, "x-user-id")
    tenant = positive_header(headers, "x-tenant-id", allow_zero=True)
    task = positive_header(headers, "x-erp-task-id", required=False)
    data = payload if isinstance(payload, dict) else {}
    try:
        identity = BEIdentity.model_validate(data)
    except ValidationError as exc:
        raise IntegrationError("INVALID_REQUEST", "user_id, tenant_id hoặc roles sai định dạng", 422) from exc
    if "user_id" in data and identity.user_id != user:
        raise IntegrationError("PARTITION_DENIED", "user_id trong body không khớp header", 403)
    if "tenant_id" in data and identity.tenant_id != tenant:
        raise IntegrationError("TENANT_MISMATCH", "tenant_id trong body không khớp header", 403)
    if path == "/api/tasks" and isinstance(data.get("parameters"), dict):
        return build_context(headers, data["parameters"], "/api/reports/aggregate", request_id)
    filters = data.get("filters", {})
    if not isinstance(filters, dict):
        raise IntegrationError("INVALID_REQUEST", "filters phải là object", 422)
    top = document_ids(data["doc_ids"]) if "doc_ids" in data else None
    nested = document_ids(filters["doc_ids"]) if "doc_ids" in filters else None
    if top is not None and nested is not None and set(top) != set(nested):
        raise IntegrationError("INVALID_REQUEST", "doc_ids và filters.doc_ids không khớp", 422)
    ids = nested if nested is not None else top or ()
    attachment = path in {"/api/chat/qa", "/api/chat/qa/stream"} and isinstance(data.get("file_id"), str) and bool(data["file_id"].strip())
    if path in {"/api/chat/qa", "/api/chat/qa/stream", "/api/chat/search", "/api/documents/search"} and not ids and not attachment:
        raise IntegrationError("INVALID_REQUEST", "Tra cứu kho cần danh sách doc_ids được BE cấp quyền, không rỗng", 422)
    try:
        selectors = ContextFilters.model_validate(filters)
    except ValidationError as exc:
        raise IntegrationError("INVALID_REQUEST", "Bộ lọc metadata sai định dạng", 422) from exc
    return RequestContext(user_id=user, tenant_id=tenant, roles=tuple(identity.roles),
                          doc_ids=ids, filters=selectors, task_id=task, request_id=request_id)


@contextmanager
def activate_context(context, filters=None):
    """Also usable by workers: no credential is serialized in this context."""
    if context is not None and filters is not None:
        incoming = ContextFilters.model_validate(filters)
        merged = context.filters.model_dump(exclude_none=True)
        for key, values in incoming.model_dump(exclude_none=True).items():
            merged[key] = tuple(v for v in merged[key] if v in values) if key in merged else values
        context = context.model_copy(update={"filters": ContextFilters.model_validate(merged)})
    context_token = runtime.be_request.set(context)
    trace_token = runtime.request_id.set(context.request_id if context else runtime.request_id.get())
    values = (context.filters.model_dump(mode="json", exclude_none=True)
              if context is not None else dict(filters or {}))
    if context is not None:
        values["doc_ids"] = list(context.doc_ids)
    filter_token = runtime.metadata_filters.set(values if context is not None or filters else None)
    try:
        yield context
    finally:
        runtime.metadata_filters.reset(filter_token)
        runtime.be_request.reset(context_token)
        runtime.request_id.reset(trace_token)
