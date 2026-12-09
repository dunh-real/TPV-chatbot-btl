"""PostgreSQL read-only boundary for BE identity and ingestion manifests, not text-to-SQL."""
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.db.erp_auth import AccountAccess
from app.services.integration_errors import IntegrationError


@lru_cache(maxsize=4)
def engine_for(url):
    parsed = make_url(url)
    if parsed.get_backend_name() != 'postgresql':
        raise IntegrationError('CONFIG_INVALID','Kho BE cần kết nối PostgreSQL chỉ đọc',503)
    return create_engine(parsed.set(drivername='postgresql+psycopg'), pool_size=4, max_overflow=2,
                         pool_pre_ping=True, hide_parameters=True, connect_args={'connect_timeout':10})


@contextmanager
def read_connection():
    cfg = get_settings()
    engine = engine_for(cfg.knowledge_database_url or cfg.erp_database_url)
    with engine.connect().execution_options(postgresql_readonly=True) as conn:
        with conn.begin():
            conn.execute(text("SET LOCAL statement_timeout = '10s'"))
            yield conn


def find_access(user, tenant):
    with read_connection() as conn:
        row = conn.execute(text('SELECT "Id","TenantId","UserName","Name" FROM "AbpUsers" '
            'WHERE "Id"=:uid AND "TenantId"=:tid AND NOT "IsDeleted" AND "IsActive"'),
            {'uid':int(user),'tid':tenant}).mappings().first()
        if row is None:
            return None
        roles = conn.execute(text('SELECT r."Id",r."Name",r."DisplayName",r."IsStatic" FROM "AbpRoles" r '
            'WHERE r."TenantId"=:tid AND NOT r."IsDeleted" AND ('
            'EXISTS (SELECT 1 FROM "AbpUserRoles" ur WHERE ur."RoleId"=r."Id" '
            'AND ur."UserId"=:uid AND ur."TenantId"=:tid) OR '
            'EXISTS (SELECT 1 FROM "AbpUserOrganizationUnits" uo '
            'JOIN "AbpOrganizationUnitRoles" orgrole ON orgrole."OrganizationUnitId"=uo."OrganizationUnitId" '
            'JOIN "AbpOrganizationUnits" org ON org."Id"=uo."OrganizationUnitId" '
            'WHERE uo."UserId"=:uid AND uo."TenantId"=:tid AND NOT uo."IsDeleted" '
            'AND orgrole."RoleId"=r."Id" AND orgrole."TenantId"=:tid AND NOT orgrole."IsDeleted" '
            'AND org."TenantId"=:tid AND NOT org."IsDeleted")) ORDER BY r."Id"'),
            {'uid':int(user),'tid':tenant}).mappings().all()
        role_ids = {r['Id'] for r in roles}
        params={'uid':int(user),'tid':tenant}
        for index,role in enumerate(sorted(role_ids)):
            params[f'role_{index}']=role
        role_condition=('p."UserId" IS NULL AND p."RoleId" IN ('+
            ','.join(f':role_{index}' for index in range(len(role_ids)))+')') if role_ids else 'false'
        perms = conn.execute(text('SELECT p."Name",p."IsGranted",p."RoleId",p."UserId" FROM "AbpPermissions" p '
            'WHERE p."TenantId"=:tid AND ((p."UserId"=:uid AND p."RoleId" IS NULL) OR '
            '('+role_condition+'))'),params).mappings().all()
        allowed = set()
        direct_granted,direct_denied = set(),set()
        for p in perms:
            if p['UserId'] is not None:
                (direct_granted if p['IsGranted'] else direct_denied).add(p['Name'])
            elif p['RoleId'] in role_ids and p['IsGranted']:
                allowed.add(p['Name'])
        denied = direct_denied-direct_granted
        return AccountAccess(row['Id'],row['TenantId'],row['UserName'],row['Name'] or row['UserName'],'',
            role_ids=tuple(role_ids), role_names=tuple(r['DisplayName'] or r['Name'] for r in roles),
            permissions=frozenset((allowed|direct_granted)-denied), denied_permissions=frozenset(denied),
            is_static_admin=get_settings().erp_static_admin_full_access and any(
                r['IsStatic'] and r['Name'].lower()=='admin' for r in roles))


def verify_document(event, tenant):
    with read_connection() as conn:
        row = conn.execute(text('SELECT "Id","TenantId","PartitionId","FolderId","FileUrl",'
            '"FileHashSha256","LifecycleStatus","ApprovalStatus","IsDeleted" '
            'FROM "AI_KnowledgeDocuments" WHERE "TenantId"=:tenant AND "Id"=:id'),
            {'tenant':tenant,'id':int(event.doc_id[4:])}).mappings().first()
        if row is None or row['IsDeleted'] or row['LifecycleStatus']!='Effective' or row['ApprovalStatus'] not in {'Approved','NotRequired'}:
            raise IntegrationError('PARTITION_DENIED','Tài liệu BE chưa đủ điều kiện Effective/phê duyệt',403)
        from app.services.object_storage import parse_reference
        bucket,key = parse_reference(row['FileUrl'])
        if (bucket,key,row['PartitionId'],row['FolderId']) != (event.bucket,event.object_key,event.partition_id,event.folder_id):
            raise IntegrationError('PARTITION_DENIED','Tham chiếu file/kho/thư mục không khớp tài liệu BE',409)
        if row['FileHashSha256'] and row['FileHashSha256'].lower()!=event.sha256.lower():
            raise IntegrationError('INVALID_REQUEST','Checksum không khớp bản ghi BE',409)
        return dict(row)


def manifest_page(tenant, after=0, limit=100):
    """Read only eligible rows; no bucket enumeration or DDL."""
    with read_connection() as conn:
        return [dict(r) for r in conn.execute(text('SELECT * FROM "AI_KnowledgeDocuments" '
            'WHERE "TenantId"=:tenant AND "Id">:after AND NOT "IsDeleted" '
            'AND "LifecycleStatus"=\'Effective\' AND "ApprovalStatus" IN (\'NotRequired\',\'Approved\') '
            'ORDER BY "Id" LIMIT :limit'),{'tenant':tenant,'after':after,'limit':limit}).mappings()]


def is_eligible(tenant, document):
    with read_connection() as conn:
        return bool(conn.execute(text('SELECT 1 FROM "AI_KnowledgeDocuments" WHERE "TenantId"=:tenant '
            'AND "Id"=:id AND NOT "IsDeleted" AND "LifecycleStatus"=\'Effective\' '
            'AND "ApprovalStatus" IN (\'NotRequired\',\'Approved\')'),{'tenant':tenant,'id':document}).scalar())


def event_from_row(row, tenant, user, event_id, revision):
    """Map the BE manifest; resolve catalog codes, never invent a security rank."""
    from app.schemas.knowledge import KnowledgeUpsert
    from app.services.object_storage import parse_reference
    bucket,key = parse_reference(row['FileUrl'])
    with read_connection() as conn:
        part = conn.execute(text('SELECT "PartitionType","OwnerUserId","UserGroupId" FROM "AI_DataPartitions" '
            'WHERE "Id"=:pid AND "TenantId"=:tenant AND NOT "IsDeleted"'),
            {'pid':row['PartitionId'],'tenant':tenant}).mappings().one()
        codes = {}
        for field in ('DocumentType','Field','SecurityLevel','AccessLevel'):
            value = row.get(field+'Code')
            if value is None and row.get(field+'CategoryId'):
                value = conn.execute(text('SELECT "Code" FROM "AI_Categories" WHERE "Id"=:id '
                    'AND "TenantId"=:tenant AND NOT "IsDeleted"'),
                    {'id':row[field+'CategoryId'],'tenant':tenant}).scalar()
            codes[field] = value
    def string(value):
        return value.isoformat() if hasattr(value,'isoformat') else str(value) if value is not None else None
    return KnowledgeUpsert(doc_id=f"sql:{row['Id']}",tenant_id=tenant,user_id=user,event_id=event_id,revision=revision,
        bucket=bucket,object_key=key,file_name=row['FileName'],file_ext=row['FileName'].rsplit('.',1)[-1],
        file_size=row['FileSizeBytes'],sha256=row['FileHashSha256'],title=row['Title'],
        partition_id=row['PartitionId'],partition_type=part['PartitionType'],owner_user_id=part['OwnerUserId'],
        user_group_id=part['UserGroupId'],folder_id=row.get('FolderId'),doc_code=row.get('DocCode'),
        issuing_agency=row.get('IssuingAgency'),issued_date=string(row.get('IssuedDate')),
        document_type=codes['DocumentType'],field=codes['Field'],security_level=codes['SecurityLevel'],
        access_level=codes['AccessLevel'],effective_from=string(row.get('EffectiveFrom')),
        effective_to=string(row.get('EffectiveTo')),keywords=row.get('Keywords'),
        version_group_id=string(row.get('VersionGroupId')),version_no=row.get('VersionNo') or 1,
        created_by=row.get('CreatorUserId'),created_time=string(row.get('CreationTime')),
        lifecycle_status=row['LifecycleStatus'],approval_status=row['ApprovalStatus'])


def healthcheck():
    try:
        with read_connection() as conn:
            return conn.execute(text('SELECT 1')).scalar()==1
    except Exception:
        return False


def verify_task(task_id, user, tenant, kind, *, starting=True):
    """BE owns task creation/status. AI verifies identity/type through SELECT only."""
    with read_connection() as conn:
        row = conn.execute(text('SELECT "Id","TaskType","Status" FROM "AI_Tasks" '
            'WHERE "Id"=:task AND "TenantId"=:tenant AND "UserId"=:user AND NOT "IsDeleted"'),
            {'task':task_id,'tenant':tenant,'user':user}).mappings().first()
    if row is None:
        raise IntegrationError('PARTITION_DENIED','Không tìm thấy tác vụ BE của tài khoản',404)
    if kind is not None and row['TaskType'] != kind:
        raise IntegrationError('INVALID_REQUEST','Loại tác vụ BE không khớp nghiệp vụ',409)
    if row['Status']=='Cancelled' or (starting and row['Status']=='Completed'):
        raise IntegrationError('INVALID_REQUEST','Tác vụ BE đã kết thúc',409)
    return dict(row)


def summary_source(doc_id):
    """Read one current original under the BE whitelist, independent of vector indexing."""
    from app.core.runtime import be_request, agent_config
    from app.services.object_storage import parse_reference
    context = be_request.get()
    if context is None or doc_id not in context.doc_ids:
        return None
    with read_connection() as conn:
        row = conn.execute(text('SELECT * FROM "AI_KnowledgeDocuments" '
            'WHERE "Id"=:id AND "TenantId"=:tenant AND NOT "IsDeleted" '
            'AND "LifecycleStatus"=\'Effective\' AND "ApprovalStatus" IN (\'Approved\',\'NotRequired\')'),
            {'id':int(doc_id[4:]),'tenant':context.tenant_id}).mappings().first()
        if row is None:
            return None
        doc_type = row.get('DocumentTypeCode')
        if doc_type is None and row.get('DocumentTypeCategoryId'):
            doc_type = conn.execute(text('SELECT "Code" FROM "AI_Categories" '
                'WHERE "Id"=:id AND "TenantId"=:tenant AND NOT "IsDeleted"'),
                {'id':row['DocumentTypeCategoryId'],'tenant':context.tenant_id}).scalar()
    metadata = {
        'partition_id':row['PartitionId'],
        'access_level_id':row.get('AccessLevelCategoryId'),
        'security_level_id':row.get('SecurityLevelCategoryId'),
        'source':row['FileName'],
        'doc_type':doc_type or row['FileName'].rsplit('.',1)[-1],
    }
    keys = {'partition_ids':'partition_id','access_level_ids':'access_level_id',
        'security_level_ids':'security_level_id','sources':'source','doc_types':'doc_type'}
    for name, values in context.filters.model_dump(exclude_none=True).items():
        if (values or name.endswith('_ids')) and metadata[keys[name]] not in values:
            return None
    config = agent_config.get()
    if config and config.allowedPartitionIds is not None and row['PartitionId'] not in config.allowedPartitionIds:
        return None
    bucket,key = parse_reference(row['FileUrl'])
    return {**metadata,'storage_bucket':bucket,'storage_object_key':key,
        'checksum_sha256':row['FileHashSha256'],'original_filename':row['FileName'],
        'file_size_bytes':row['FileSizeBytes']}
