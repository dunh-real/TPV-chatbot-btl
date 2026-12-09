"""Resolve a document reference inside the BE whitelist, never by global lookup."""
from sqlalchemy import text, bindparam
from app.core.runtime import be_request
from app.db.business_types import DocumentInfo
from app.services.knowledge_db import read_connection, summary_source
from app.services.integration_errors import IntegrationError


def find_document(key):
    context = be_request.get()
    if context is None or not context.doc_ids:
        return None
    ids = [int(value[4:]) for value in context.doc_ids]
    statement = text('SELECT "Id", "DocCode", "Title", "IssuingAgency", "IssuedDate" '
        'FROM "AI_KnowledgeDocuments" WHERE "TenantId"=:tenant AND "Id" IN :ids '
        'AND NOT "IsDeleted" AND "LifecycleStatus"=\'Effective\' '
        'AND "ApprovalStatus" IN (\'Approved\',\'NotRequired\') '
        'AND ("Id"=:id OR "DocCode"=:key)').bindparams(bindparam('ids', expanding=True))
    number = int(key[4:]) if key.startswith('sql:') and key[4:].isdigit() else -1
    with read_connection() as conn:
        rows = conn.execute(statement, {'tenant':context.tenant_id, 'ids':ids,
                                       'id':number, 'key':key}).mappings().all()
    rows = [r for r in rows if summary_source(f"sql:{r['Id']}") is not None]
    if len(rows) > 1:
        raise IntegrationError('INVALID_REQUEST', 'Mã văn bản trùng; cần dùng doc_id dạng sql:{Id}', 409)
    if not rows:
        return None
    row = rows[0]
    return DocumentInfo(ma_van_ban=row['DocCode'] or f"sql:{row['Id']}",
        ten_van_ban=row['Title'], noi_gui=row['IssuingAgency'] or '',
        ngay_van_ban=row['IssuedDate'], doc_id=f"sql:{row['Id']}")
