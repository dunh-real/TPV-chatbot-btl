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


def principal(tenant=2, admin=False, permissions=('Ai.DataSource.HumanResource',)):
    return Principal(tenant,'11',access=AccountAccess(11,tenant,'test','Test','',
        permissions=frozenset(permissions),is_static_admin=admin))


def snapshot():
    columns={'Id':'INTEGER','TenantId':'INTEGER','IsDeleted':'BOOLEAN','WorkDepartmentId':'INTEGER',
             'EmployeeId':'INTEGER','WorkPositionId':'INTEGER','FullName':'TEXT','HireDate':'DATE','IdentityNumber':'TEXT',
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
        with pytest.raises(ToolError):secured.secure(sql,100)
    with pytest.raises(ToolError):secured.secure('SELECT "IdentityNumber" FROM "Hrm_EmployeeProfile"',100)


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
        conn.execute(text("INSERT INTO \"Hrm_EmployeeProfile\" VALUES (1,2,false,1,'A','PII'),(2,2,false,1,'B','PII'),(1,3,false,1,'other tenant','PII'),(3,NULL,false,1,'host','PII'),(9,2,true,1,'deleted','PII')"))
        conn.execute(text("INSERT INTO \"Dms_WorkDepartment\" VALUES (1,2,false,'Phòng 100%_Việt'),(1,3,false,'other tenant'),(2,2,true,'deleted department')"))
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
    'WITH x AS (SELECT "Id" FROM "Hrm_EmployeeProfile") SELECT "Id" FROM x ORDER BY "Id"',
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
        'Dms_Employee','Dms_WorkDepartment','Dms_WorkPosition',
        'Hrm_EmployeeProfile','Hrm_EmployeeStatus']}
    assert 'ViewMine' not in json.dumps(document)
    assert 'Asm.' not in json.dumps(document)
    assert all(not r['permissions_any'][0].startswith('AiData.') for r in document['tables'].values())


@pytest.mark.parametrize('grants',[(),('AiData.Hrm.EmployeeProfile.View',),('Hrm.EmployeeProfile.ViewMine',),('Asm.Asset.View',),('Hrm.EmployeeProfile.View',),('Dms.Employee',),('Dms.WorkDepartment',),('Dms.WorkPosition',),('Dms.Employee','Dms.WorkDepartment','Dms.WorkPosition','Hrm.EmployeeProfile.View')])
def test_old_permissions_do_not_grant_postgres_data(grants):
    from app.tools.base import NoAuthorizedData
    with pytest.raises(NoAuthorizedData):SQLPolicy(snapshot(),POLICY,principal(permissions=grants))


def test_source_permission_grants_all_authorized_personnel_tables():
    result=SQLPolicy(snapshot(),POLICY,principal())
    assert set(result.tables)=={'public.hrm_employeeprofile','public.dms_workdepartment'}
    assert all(r['permissions_any']==['Ai.DataSource.HumanResource'] and
               r['scope_permissions']=={'tenant':['Ai.DataSource.HumanResource']}
               for r in json.loads(POLICY.read_text())['tables'].values())


def test_postgres_admin_uses_effective_abp_permissions():
    result=SQLPolicy(snapshot(),POLICY,principal(admin=True,permissions=()))
    assert set(result.tables)=={'public.hrm_employeeprofile','public.dms_workdepartment'}
    assert all(rule['scope']=='tenant' for rule in result.rules.values())


def test_postgres_admin_direct_deny_still_blocks_table():
    from dataclasses import replace
    who=principal(admin=True,permissions=())
    access=replace(who.access,denied_permissions=frozenset({'Ai.DataSource.HumanResource'}))
    from app.tools.base import NoAuthorizedData
    with pytest.raises(NoAuthorizedData):SQLPolicy(snapshot(),POLICY,replace(who,access=access))


def test_postgres_non_admin_without_grants_is_denied():
    from app.tools.base import NoAuthorizedData
    with pytest.raises(NoAuthorizedData):
        SQLPolicy(snapshot(),POLICY,principal(admin=False,permissions=()))


@pytest.mark.parametrize('sql',[
    'SELECT * FROM "Hrm_EmployeeProfile"',
    'SELECT p.* FROM "Hrm_EmployeeProfile" p',
    'WITH x AS (SELECT * FROM "Hrm_EmployeeProfile") SELECT count(*) FROM x',
    'SELECT count(p.*) FROM "Hrm_EmployeeProfile" p',
    'SELECT "Id" FROM "Hrm_EmployeeProfile" WHERE EXISTS (SELECT * FROM "Dms_WorkDepartment")',
])
def test_postgres_wildcards_rejected_before_expansion(sql):
    with pytest.raises(ToolError,match='SELECT \\*'):policy().secure(sql,10)


def test_count_star_and_cte_explicit_columns_are_accepted():
    for sql in ['SELECT COUNT(*) AS total FROM "Hrm_EmployeeProfile"',
                'WITH x AS (SELECT "Id" FROM "Hrm_EmployeeProfile") SELECT COUNT(*) FROM x']:
        output,_,_,_=policy().secure(sql,10)
        assert 'COUNT(*)' in output and '"IsDeleted" = FALSE' in output


@pytest.mark.parametrize('sql',[
    'SELECT p."Id" FROM "Hrm_EmployeeProfile" p LEFT JOIN "Dms_WorkDepartment" d ON p."WorkDepartmentId"=d."Id"',
    'WITH x AS (SELECT "Id" FROM "Hrm_EmployeeProfile") SELECT x."Id" FROM x UNION ALL SELECT "Id" FROM "Hrm_EmployeeProfile"',
    'SELECT "Id" FROM "Hrm_EmployeeProfile" WHERE "Id" IN (SELECT "Id" FROM "Dms_WorkDepartment")',
])
def test_tenant_and_soft_delete_injected_into_every_physical_source(sql):
    output,_,params,_=policy().secure(sql,10)
    assert output.count('"TenantId" = :__erp_tenant')==2
    assert output.count('"IsDeleted" = FALSE')==2
    assert params['__erp_tenant']==2


def test_missing_soft_delete_column_fails_closed():
    snap=snapshot();del snap['tables']['public.hrm_employeeprofile']['columns']['isdeleted']
    with pytest.raises(ToolError,match='IsDeleted'):SQLPolicy(snap,POLICY,principal())


@pytest.mark.parametrize('column',['CreationTime','DeletionTime','EthnicId','IdentityNumber'])
@pytest.mark.parametrize('clause',['SELECT {c} FROM "Hrm_EmployeeProfile"',
                                  'SELECT "Id" FROM "Hrm_EmployeeProfile" WHERE {c} IS NOT NULL',
                                  'SELECT COUNT(*) FROM "Hrm_EmployeeProfile" GROUP BY {c}'])
def test_unapproved_columns_blocked_in_all_expressions(column,clause):
    snap=snapshot();snap['tables']['public.hrm_employeeprofile']['columns'][column.lower()]={'name':column,'type':'INTEGER','nullable':True}
    p=SQLPolicy(snap,POLICY,principal(admin=True))
    with pytest.raises(ToolError):p.secure(clause.format(c='"'+column+'"'),10)


def test_source_provenance_includes_mandatory_soft_delete():
    p=policy();conditions=p.query_conditions('SELECT "Id" FROM "Hrm_EmployeeProfile"',['public.Hrm_EmployeeProfile'])
    assert 'public.Hrm_EmployeeProfile.IsDeleted = false' in conditions


def test_rejected_sql_audit_has_identity_and_hash_without_literals(caplog):
    from app.core import runtime
    token=runtime.request_id.set('policy-regression')
    try:
        with pytest.raises(ToolError):policy().secure('SELECT "IdentityNumber" FROM "Hrm_EmployeeProfile" WHERE "FullName"=\'secret-person\'',10)
    finally:runtime.request_id.reset(token)
    assert 'tenant=2 user=11 request=policy-regression' in caplog.text
    assert 'sql_sha256=' in caplog.text and 'stage=column' in caplog.text
    assert 'secret-person' not in caplog.text


def test_postgres_semantics_never_offer_removed_tables_or_columns():
    import yaml
    document=json.loads(POLICY.read_text());semantic=yaml.safe_load(POLICY.with_name('erp_semantic.postgres.yaml').read_text())
    for name,entry in semantic['tables'].items():
        assert name in document['tables']
        assert set(entry.get('columns',{}))<=set(document['tables'][name]['columns'])
        for note in entry.get('caveats',[]):
            for ref in note.get('requires',[]):
                table,_,column=ref.rpartition('.')
                assert column in document['tables'][table]['columns']
    assert 'EmployeeId' in semantic['tables']['public.Hrm_EmployeeProfile']['columns']
    assert 'Dms_TenantInfo' not in str(semantic)


def test_real_postgres_left_join_retains_row_with_deleted_lookup(pg):
    conn,store=pg
    conn.execute(text("INSERT INTO \"Hrm_EmployeeProfile\" VALUES (4,2,false,2,'no active department','PII')"));conn.commit()
    with read_transaction(conn):
        p=SQLPolicy(store.refresh(conn),POLICY,principal(),connection=conn)
        result=GuardedExecutor(conn,p,100).execute('SELECT p."Id",d."DisplayName" AS department FROM "Hrm_EmployeeProfile" p LEFT JOIN "Dms_WorkDepartment" d ON d."Id"=p."WorkDepartmentId" ORDER BY p."Id"')
    assert result['ok'] and [r[0] for r in result['rows']]==[1,2,4]
    assert result['rows'][-1]==[4,None]


def test_real_postgres_cannot_opt_into_deleted_rows(pg):
    conn,store=pg
    with read_transaction(conn):
        p=SQLPolicy(store.refresh(conn),POLICY,principal(),connection=conn)
        result=GuardedExecutor(conn,p,100).execute('SELECT "Id" FROM "Hrm_EmployeeProfile" WHERE "IsDeleted"=true OR 1=1 ORDER BY "Id"')
    assert result['ok'] and result['rows']==[[1],[2]]


def test_policy_caps_rows_even_when_configuration_is_larger():
    p=policy();sql,_,params,_=p.secure('SELECT "Id" FROM "Hrm_EmployeeProfile" LIMIT 9000',9000)
    assert 'LIMIT' in sql and 1001 in params.values() and 9000 not in params.values()
    assert GuardedExecutor(None,p,9000).max_rows==1000
    assert p.query_timeout_seconds==15


def test_real_postgres_policy_caps_result_rows(pg):
    conn,store=pg
    conn.execute(text('INSERT INTO "Hrm_EmployeeProfile" ("Id","TenantId","IsDeleted") SELECT n,2,false FROM generate_series(100,1104) AS n'));conn.commit()
    with read_transaction(conn):
        p=SQLPolicy(store.refresh(conn),POLICY,principal(),connection=conn)
        result=GuardedExecutor(conn,p,9000).execute('SELECT "Id" FROM "Hrm_EmployeeProfile" ORDER BY "Id" LIMIT 9000')
    assert result['ok'] and result['row_count']==1000 and len(result['rows'])==1000 and result['truncated']


def test_real_postgres_policy_caps_timeout_when_env_is_larger(pg,monkeypatch):
    conn,_=pg;monkeypatch.setattr(get_settings(),'erp_text2sql_query_timeout',60)
    with read_transaction(conn,query_timeout=policy().query_timeout_seconds):
        assert conn.execute(text('SHOW statement_timeout')).scalar()=='15s'
        assert conn.execute(text('SHOW transaction_read_only')).scalar()=='on'


def test_employee_id_is_approved_for_profile_queries():
    output,_,_,_=policy().secure('SELECT "EmployeeId" FROM "Hrm_EmployeeProfile"',10)
    assert '"EmployeeId" AS "employeeid"' in output


def test_real_postgres_employee_profile_join_retains_employee_without_profile(pg):
    conn,store=pg
    conn.execute(text('ALTER TABLE "Hrm_EmployeeProfile" ADD "EmployeeId" integer'))
    conn.execute(text('UPDATE "Hrm_EmployeeProfile" SET "EmployeeId"="Id"'))
    conn.execute(text('CREATE UNIQUE INDEX test_current_profile ON "Hrm_EmployeeProfile" ("TenantId","EmployeeId") WHERE "IsDeleted"=false'))
    conn.execute(text('CREATE TABLE "Dms_Employee" ("Id" integer,"TenantId" integer,"IsDeleted" boolean)'))
    conn.execute(text('INSERT INTO "Dms_Employee" VALUES (1,2,false),(2,2,false),(3,2,false),(1,3,false),(4,2,true)'))
    conn.commit()
    try:
        with read_transaction(conn):
            p=SQLPolicy(store.refresh(conn,force=True),POLICY,principal(),connection=conn)
            result=GuardedExecutor(conn,p,100).execute('SELECT e."Id",p."Id" AS profile FROM "Dms_Employee" e LEFT JOIN "Hrm_EmployeeProfile" p ON p."EmployeeId"=e."Id" ORDER BY e."Id"')
        assert result['ok'] and result['rows']==[[1,1],[2,2],[3,None]]
    finally:
        conn.rollback();conn.execute(text('DROP TABLE "Dms_Employee"'));conn.commit()
