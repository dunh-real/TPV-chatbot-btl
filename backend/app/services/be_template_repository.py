"""Read published templates through the read-only ERP connection."""
from contextlib import asynccontextmanager
from sqlalchemy import MetaData, Table
from app.db.erp_session import get_erp_engine
from app.db.ai_repository import AIRepository

@asynccontextmanager
async def repository():
    names = ('AI_ReportTemplate', 'AI_TemplateVersions', 'Dms_Employee',
             'AI_UserGroups', 'AI_UserGroupMembers')
    async with get_erp_engine().connect() as conn:
        async with conn.begin():
            def reflect(c):
                metadata = MetaData()
                return {n: Table(n, metadata, autoload_with=c, resolve_fks=False) for n in names}
            repo = AIRepository(conn, await conn.run_sync(reflect))
            # Expose only the read operations required by template services.
            class Reader:
                templates = repo.templates
                template_version = repo.template_version
            yield Reader()
