"""BE lifecycle events. Version metadata is descriptive; revision orders events."""
from datetime import datetime
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from app.core.request_context import BEIdentity, DocumentId


class KnowledgeEvent(BEIdentity):
    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(min_length=1, max_length=160)
    revision: int = Field(gt=0, strict=True)
    time: datetime | None = None


class KnowledgeUpsert(KnowledgeEvent):
    doc_id: DocumentId
    bucket: str = Field(min_length=1, max_length=63)
    object_key: str = Field(min_length=1, max_length=2048)
    file_name: str = Field(min_length=1, max_length=255)
    file_ext: str = ""
    file_size: int = Field(ge=0, strict=True)
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    partition_id: int = Field(gt=0, strict=True)
    partition_type: Literal["Common", "Group", "Personal"]
    owner_user_id: StrictInt | None = None
    user_group_id: StrictInt | None = None
    folder_id: StrictInt | None = None
    title: str = Field(min_length=1, max_length=2000)
    doc_code: str | None = None
    issuing_agency: str | None = None
    issued_date: str | None = None
    document_type: str | None = None
    field: str | None = None
    security_level: str | None = None
    access_level: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    keywords: str | list[str] | None = None
    version_group_id: str | int | None = None
    version_no: int = Field(default=1, gt=0)
    created_by: StrictInt | None = None
    created_time: str | None = None
    lifecycle_status: Literal["Effective"] = "Effective"
    approval_status: Literal["NotRequired", "Approved"] = "NotRequired"

    @model_validator(mode="after")
    def safe_paths(self):
        if (self.object_key.startswith("/") or "\\" in self.object_key or
            any(part in {".", ".."} for part in self.object_key.split("/"))):
            raise ValueError("object_key không hợp lệ")
        if PurePosixPath(self.file_name).name != self.file_name or "\\" in self.file_name:
            raise ValueError("file_name phải là tên file, không phải đường dẫn")
        return self


class KnowledgeDelete(KnowledgeEvent):
    doc_id: DocumentId | None = None
    reason: Literal["Deleted", "Expired", "Archived", "Removed"]


class KnowledgeJob(BaseModel):
    job_id: str
    doc_id: DocumentId
    status: Literal['queued','processing','indexed','deleted','failed']
    revision: int
    chunk_count: int = 0
    attempts: int = 0
    error_code: str | None = None
    message: str | None = None


def inline_schema(model):
    """Inline Pydantic local refs when embedding a schema in requestBody OpenAPI."""
    schema = model.model_json_schema()
    defs = schema.pop('$defs',{})
    def expand(value):
        if isinstance(value,list):return [expand(v) for v in value]
        if isinstance(value,dict):
            if '$ref' in value:return expand(defs[value['$ref'].rsplit('/',1)[-1]])
            return {k:expand(v) for k,v in value.items()}
        return value
    return expand(schema)
