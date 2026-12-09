"""PostgreSQL policy tests; optional real DB via TEST_POSTGRES_URL (disposable DB only)."""
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from app.core.config import get_settings
from app.core.context import Principal
from app.db.erp_auth import AccountAccess
from app.services.erp_sql_policy import SQLPolicy
from app.services.erp_sql_catalog import AuthorizedCatalog, SchemaStore
from app.services.erp_discovery import GuardedExecutor, run_discovery, save_sql_log
from app.services.postgres_readonly import read_transaction
from app.tools.base import ToolError

POLICY=Path(__file__).parents[1]/'config/erp_sql_policy.postgres.json'


def principal(tenant=2, admin=False, permissions=('Hrm.EmployeeProfile.View','Dms.WorkDepartment')):
    return Principal(tenant,'11',access=AccountAccess(11,tenant,'test','Test','',
        permissions=frozenset(permissions),is_static_admin=admin))


def snapshot():
    columns={'Id':'INTEGER','TenantId':'INTEGER','IsDeleted':'BOOLEAN','WorkDepartmentId':'INTEGER',
             'WorkPositionId':'INTEGER','FullName':'TEXT','HireDate':'DATE','IdentityNumber':'TEXT',
             'BankAccountNumber':'TEXT','Address':'TEXT'}
    tables={}
    for name in ['Hrm_EmployeeProfile','Dms_WorkDepartment']:
        cols=columns if name.startswith('Hrm') else {'Id':'INTEGER','TenantId':'INTEGER','IsDeleted':'BOOLEAN','DisplayName':'TEXT'}
        tables['public.'+name.lower()]={'name':'public.'+name,'schema':'public','table':name,
            'columns':{n.lower():{'name':n,'type':t,'nullable':True} for n,t in cols.items()},
            'primary_key':['Id'],'relations':[]}
    return {'database':{'dialect':'postgresql'},'tables':tables,'schema_version':'test'}


def policy():return SQLPolicy(snapshot(),POLICY,principal())


def test_postgres_quoted_projection_and_bound_values():
    sql,_,params,tables=policy().secure('SELECT p."Id" FROM "public"."Hrm_EmployeeProfile" p WHERE p."TenantId"=999 OR p."FullName"=\'bí mật\'',10)
    assert '"public"."Hrm_EmployeeProfile"' in sql
    assert '"Id" AS "id"' in sql and '"TenantId" = :__erp_tenant' in sql
    assert 'bí mật' not in sql and 999 in params.values()
    assert params['__erp_tenant']==2 and tables==['public.Hrm_EmployeeProfile']
    assert 'TOP' not in sql and 'LIMIT' in sql


@pytest.mark.parametrize('sql',[
    'WITH x AS (DELETE FROM "Hrm_EmployeeProfile" RETURNING *) SELECT * FROM x',
    'SELECT * FROM "Hrm_EmployeeProfile"; DELETE FROM "Hrm_EmployeeProfile"',
    'SELECT * INTO copy FROM "Hrm_EmployeeProfile"',
    'SELECT pg_sleep(10) FROM "Hrm_EmployeeProfile"',
    'SELECT pg_read_file(\'/etc/passwd\') FROM "Hrm_EmployeeProfile"',
    'SELECT set_config(\'search_path\',\'x\',false) FROM "Hrm_EmployeeProfile"',
    'SELECT public.count(*) FROM "Hrm_EmployeeProfile"',
    'SELECT * FROM pg_catalog.pg_authid',
    'SELECT * FROM "Hrm_EmployeeProfile" FOR UPDATE',
    'SELECT "Address" AS harmless FROM "Hrm_EmployeeProfile"',
    'WITH x AS (SELECT * FROM "Hrm_EmployeeProfile") SELECT "IdentityNumber" FROM x',
    'SELECT "BankAccountNumber" FROM "Hrm_EmployeeProfile"',
    'SELECT :__erp_tenant FROM "Hrm_EmployeeProfile"',
    'COPY "Hrm_EmployeeProfile" TO STDOUT',
])
def test_postgres_rejects_unsafe_sql(sql):
    with pytest.raises(ToolError):policy().secure(sql,10)


def test_pii_deny_overrides_admin_and_policy_allow(tmp_path):
    document=json.loads(POLICY.read_text())
    document['admin_columns']['public.Hrm_EmployeeProfile']=['Address','IdentityNumber','BankAccountNumber']
    path=tmp_path/'policy.json';path.write_text(json.dumps(document))
    secured=SQLPolicy(snapshot(),path,principal(admin=True))
    assert not {'address','identitynumber','bankaccountnumber'} & set(secured.tables['public.hrm_employeeprofile']['columns'])
    for sql in ['SELECT * FROM "Hrm_EmployeeProfile"','WITH x AS (SELECT * FROM "Hrm_EmployeeProfile") SELECT * FROM x']:
        output,*_=secured.secure(sql,100)
        assert 'IdentityNumber' not in output and 'BankAccountNumber' not in output


def test_no_tenant_column_is_not_public():
    snap=snapshot();del snap['tables']['public.hrm_employeeprofile']['columns']['tenantid']
    with pytest.raises(ToolError):SQLPolicy(snap,POLICY,principal())


@pytest.fixture
def pg(tmp_path, monkeypatch):
    url=os.environ.get('TEST_POSTGRES_URL')
    if not url:pytest.skip('TEST_POSTGRES_URL points to a disposable test database')
    from sqlalchemy.engine import make_url
    if make_url(url).database != 'module_d':
        pytest.fail('Chỉ chạy fixture DDL trong database tạm tên module_d')
    engine=create_engine(url)
    with engine.connect() as conn:
        conn.execute(text('CREATE TABLE "Hrm_EmployeeProfile" ("Id" int, "TenantId" int, "IsDeleted" boolean, "WorkDepartmentId" int, "FullName" text, "IdentityNumber" text)'))
        conn.execute(text('CREATE TABLE "Dms_WorkDepartment" ("Id" int, "TenantId" int, "IsDeleted" boolean, "DisplayName" text)'))
        conn.execute(text("INSERT INTO \"Hrm_EmployeeProfile\" VALUES (1,2,false,1,'A','PII'),(2,2,false,1,'B','PII'),(1,3,false,1,'other tenant','PII'),(3,NULL,false,1,'host','PII')"))
        conn.execute(text("INSERT INTO \"Dms_WorkDepartment\" VALUES (1,2,false,'Phòng 100%_Việt'),(1,3,false,'other tenant')"))
        conn.commit()
        monkeypatch.setattr(get_settings(),'erp_postgres_policy_file',str(POLICY))
        monkeypatch.setattr(get_settings(),'erp_postgres_semantic_file','')
        monkeypatch.setattr(get_settings(),'erp_sql_log_dir',str(tmp_path/'logs'))
        yield conn,SchemaStore(tmp_path/'schema.json',300)
        conn.rollback()
        conn.execute(text('DROP TABLE "Hrm_EmployeeProfile", "Dms_WorkDepartment"'))
        conn.commit()
    engine.dispose()


@pytest.mark.parametrize('sql',[
    'SELECT p."Id",d."Id" AS department FROM "Hrm_EmployeeProfile" p JOIN "Dms_WorkDepartment" d ON d."Id"=p."WorkDepartmentId" ORDER BY p."Id"',
    'WITH x AS (SELECT * FROM "Hrm_EmployeeProfile") SELECT "Id" FROM x ORDER BY "Id"',
    'SELECT "Id" FROM "Hrm_EmployeeProfile" WHERE "Id" IN (SELECT "Id" FROM "Hrm_EmployeeProfile") ORDER BY "Id"',
    'SELECT "Id" FROM "Hrm_EmployeeProfile" WHERE "TenantId"=3 OR 1=1 ORDER BY "Id"',
])
def test_real_postgres_join_cte_subquery_tenant(pg,sql):
    conn,store=pg
    with read_transaction(conn):
        snap=store.refresh(conn)
        p=SQLPolicy(snap,POLICY,principal(),connection=conn)
        result=GuardedExecutor(conn,p,100).execute(sql)
        assert result['ok'],result
        assert [r[0] for r in result['rows']]==[1,2]
        assert result['conditions'] and result['source_columns']
        assert conn.execute(text('SHOW transaction_read_only')).scalar()=='on'


def test_real_postgres_lookup_empty_preview_and_discovery(pg, monkeypatch):
    from test_erp_discovery import Model,response
    conn,store=pg
    with read_transaction(conn):
        snap=store.refresh(conn);p=SQLPolicy(snap,POLICY,principal(),connection=conn)
        catalog=AuthorizedCatalog(snap,p);catalog.executor=GuardedExecutor(conn,p,100)
        assert catalog.lookup_values('Dms_WorkDepartment','DisplayName','%_Việt')['values']==['Phòng 100%_Việt']
        assert catalog.executor.execute('SELECT "Id" FROM "Hrm_EmployeeProfile" WHERE "Id"=99')['rows']==[]
    monkeypatch.setattr(get_settings(),'erp_text2sql_max_rows',1)
    model=Model(response('SELECT "Id" FROM "Hrm_EmployeeProfile" ORDER BY "Id"'))
    result=run_discovery('Danh sách',principal=principal(),client=model,connection=conn,store=store)
    assert result.truncated and result.result_status=='preview' and result.rows==[[1]]
    assert 'PostgreSQL' in model.requests[0]['messages'][0]['content']
    assert result.source_columns and result.conditions


def test_real_postgres_readonly_and_timeout(pg, monkeypatch):
    from sqlalchemy.exc import DBAPIError
    conn,_=pg
    with pytest.raises(DBAPIError):
        with read_transaction(conn):conn.execute(text('INSERT INTO "Hrm_EmployeeProfile" ("Id") VALUES (99)'))
    conn.rollback()
    monkeypatch.setattr(get_settings(),'erp_text2sql_query_timeout',0.01)
    with pytest.raises(DBAPIError) as error:
        with read_transaction(conn):conn.execute(text('SELECT pg_sleep(1)'))
    assert error.value.orig.sqlstate=='57014'
    conn.rollback()


def test_sql_log_omits_question_sql_literals_and_driver_errors(tmp_path):
    save_sql_log(tmp_path,'q','secret question',2,'11',{'sql':'secret SQL','error':'secret DB value','exec_ok':False})
    content=(tmp_path/'q.json').read_text()
    assert 'secret' not in content


def test_real_postgres_error_can_be_repaired_without_aborted_transaction(pg):
    from test_erp_discovery import Model,response
    conn,store=pg
    # A legal but invalid numeric expression aborts a PostgreSQL transaction unless
    # each attempt has its own savepoint. The next attempt must still succeed.
    model=Model(response('SELECT "Id" / 0 AS broken FROM "Hrm_EmployeeProfile"'),
                response('SELECT COUNT(*) AS total FROM "Hrm_EmployeeProfile"'))
    result=run_discovery('Đếm hồ sơ',principal=principal(),client=model,connection=conn,store=store)
    assert result.rows==[[2]] and len(model.requests)==2
    assert 'division by zero' not in str(model.requests)


async def test_real_postgres_async_session_is_readonly(pg, monkeypatch):
    from app.db import erp_session
    monkeypatch.setattr(get_settings(),'erp_database_url',os.environ['TEST_POSTGRES_URL'])
    await erp_session.dispose_erp_engine()
    try:
        async with erp_session.erp_session_scope() as session:
            assert (await session.execute(text('SHOW transaction_read_only'))).scalar()=='on'
            assert int((await session.execute(text('SHOW statement_timeout'))).scalar().replace('s','')) > 0
    finally:await erp_session.dispose_erp_engine()


def test_real_postgres_engine_defaults_to_readonly(pg, monkeypatch):
    from app.services.erp_discovery import get_sql_engine
    monkeypatch.setattr(get_settings(),'erp_database_url',os.environ['TEST_POSTGRES_URL'])
    get_sql_engine.cache_clear()
    try:
        with get_sql_engine().connect() as conn:
            assert conn.execute(text('SHOW transaction_read_only')).scalar()=='on'
    finally:
        get_sql_engine().dispose()
        get_sql_engine.cache_clear()


async def test_postgres_identity_uses_tenant_scoped_access(monkeypatch):
    from app.api.identity import _kem_quyen
    monkeypatch.setattr(get_settings(),'erp_database_url','postgresql+psycopg://not-used')
    monkeypatch.setattr(get_settings(),'knowledge_sync_enabled',False)
    who=principal()
    def find(user,tenant):
        assert (user,tenant)==('11',2)
        return who.access
    monkeypatch.setattr('app.services.knowledge_db.find_access',find)
    assert (await _kem_quyen(Principal(2,'11'))).access==who.access


def test_be_task_validation_reads_owner_tenant_kind_and_status_only(pg, monkeypatch):
    from contextlib import contextmanager
    from app.services import knowledge_db
    from app.services.integration_errors import IntegrationError
    conn,_=pg
    conn.execute(text('CREATE TABLE "AI_Tasks" ("Id" int,"TenantId" int,"UserId" int,"TaskType" text,"Status" text,"IsDeleted" boolean)'))
    conn.execute(text("INSERT INTO \"AI_Tasks\" VALUES (7,2,11,'Aggregate','Processing',false),(8,2,11,'Aggregate','Completed',false),(9,2,11,'Aggregate','Cancelled',false)"))
    conn.commit()
    @contextmanager
    def read():
        with read_transaction(conn):yield conn
    monkeypatch.setattr(knowledge_db,'read_connection',read)
    try:
        assert knowledge_db.verify_task(7,11,2,'Aggregate')['Id']==7
        for args in [(7,12,2,'Aggregate'),(7,11,3,'Aggregate'),(7,11,2,'Draft'),(8,11,2,'Aggregate')]:
            with pytest.raises(IntegrationError):knowledge_db.verify_task(*args)
        assert knowledge_db.verify_task(8,11,2,'Aggregate',starting=False)['Status']=='Completed'
        with pytest.raises(IntegrationError):knowledge_db.verify_task(9,11,2,'Aggregate',starting=False)
    finally:
        conn.rollback();conn.execute(text('DROP TABLE "AI_Tasks"'));conn.commit()


def test_postgres_production_path_closes_transaction_during_model_wait(pg, monkeypatch):
    from test_erp_discovery import Model,response
    from app.services.erp_discovery import get_sql_engine
    monkeypatch.setattr(get_settings(),'erp_database_url',os.environ['TEST_POSTGRES_URL'])
    get_sql_engine.cache_clear()
    engine=get_sql_engine()
    _,store=pg
    class Checked(Model):
        def create(self,**kwargs):
            assert engine.pool.checkedout()==0
            return super().create(**kwargs)
    try:
        result=run_discovery('Đếm hồ sơ',principal=principal(),client=Checked(response('SELECT COUNT(*) AS total FROM "Hrm_EmployeeProfile"')),store=store)
        assert result.rows==[[2]] and engine.pool.checkedout()==0
    finally:
        engine.dispose();get_sql_engine.cache_clear()


def test_be_permission_mapping_has_no_assets_or_viewmine():
    document=json.loads(POLICY.read_text())
    assert set(document['tables']) == {'public.'+n for n in [
        'Dms_Employee','Dms_TenantInfo','Dms_WorkDepartment','Dms_WorkPosition',
        'Hrm_EmployeeProfile','Hrm_EmployeeStatus']}
    assert 'ViewMine' not in json.dumps(document)
    assert 'Asm.' not in json.dumps(document)
    assert all(not r['permissions_any'][0].startswith('AiData.') for r in document['tables'].values())


@pytest.mark.parametrize('grants',[(),('AiData.Hrm.EmployeeProfile.View',),('Hrm.EmployeeProfile.ViewMine',),('Asm.Asset.View',)])
def test_old_permissions_do_not_grant_postgres_data(grants):
    from app.tools.base import NoAuthorizedData
    with pytest.raises(NoAuthorizedData):SQLPolicy(snapshot(),POLICY,principal(permissions=grants))


def test_department_permission_does_not_grant_personnel_profiles():
    result=SQLPolicy(snapshot(),POLICY,principal(permissions=('Dms.WorkDepartment',)))
    assert set(result.tables)=={'public.dms_workdepartment'}
    assert result.rules['public.dms_workdepartment']['scope']=='tenant'
    assert not result.rules['public.dms_workdepartment']['row_filters']


def test_postgres_admin_uses_effective_abp_permissions():
    result=SQLPolicy(snapshot(),POLICY,principal(admin=True,permissions=()))
    assert set(result.tables)=={'public.hrm_employeeprofile','public.dms_workdepartment'}
    assert all(rule['scope']=='tenant' for rule in result.rules.values())


def test_postgres_admin_direct_deny_still_blocks_table():
    from dataclasses import replace
    who=principal(admin=True,permissions=())
    access=replace(who.access,denied_permissions=frozenset({'Hrm.EmployeeProfile.View'}))
    result=SQLPolicy(snapshot(),POLICY,replace(who,access=access))
    assert set(result.tables)=={'public.dms_workdepartment'}


def test_postgres_non_admin_without_grants_is_denied():
    from app.tools.base import NoAuthorizedData
    with pytest.raises(NoAuthorizedData):
        SQLPolicy(snapshot(),POLICY,principal(admin=False,permissions=()))
