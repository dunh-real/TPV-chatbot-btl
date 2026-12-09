"""Read submitted BE task metadata; never write or infer submission from AI cache."""
from sqlalchemy import MetaData, Table, select
from app.core.context import current_principal
from app.db.erp_session import get_erp_engine
from app.services.integration_errors import IntegrationError

async def completed_drafts():
    principal = current_principal()
    if (not principal.user_id or principal.access is None or type(principal.tenant_id) is not int
            or principal.access.tenant_id != principal.tenant_id):
        raise IntegrationError('PARTITION_DENIED', 'Cần danh tính ERP hợp lệ', 403)
    async with get_erp_engine().connect() as conn:
        async with conn.begin():
            table = await conn.run_sync(lambda c: Table('AI_Tasks', MetaData(), autoload_with=c, resolve_fks=False))
            terms = [table.c.TenantId == principal.tenant_id, table.c.IsDeleted == False,
                     table.c.RelatedEntityType == 'AI_DocumentDrafts', table.c.Status == 'Completed']
            if not principal.is_admin:
                terms.append(table.c.UserId == int(principal.user_id))
            return list((await conn.execute(select(table.c.Id, table.c.ResultJson,
                table.c.RelatedEntityId, table.c.OutputFileUrl).where(*terms))).mappings())
