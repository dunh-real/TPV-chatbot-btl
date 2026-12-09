from contextlib import contextmanager
import pytest
from sqlalchemy import create_engine,text
from app.services import knowledge_db

@pytest.fixture
def db(monkeypatch):
    engine=create_engine('sqlite://')
    with engine.begin() as conn:
        for sql in [
            'CREATE TABLE AbpUsers (Id int,TenantId int,UserName text,Name text,IsDeleted bool,IsActive bool)',
            'CREATE TABLE AbpRoles (Id int,TenantId int,Name text,DisplayName text,IsStatic bool,IsDeleted bool)',
            'CREATE TABLE AbpUserRoles (UserId int,RoleId int,TenantId int)',
            'CREATE TABLE AbpPermissions (Name text,IsGranted bool,RoleId int,UserId int,TenantId int)',
            "INSERT INTO AbpUsers VALUES(13,2,'tester','Test',0,1)",
            "INSERT INTO AbpRoles VALUES(1,2,'member','Member',0,0),(2,3,'other','Other',0,0),(3,2,'deleted','Deleted',0,1)",
            'INSERT INTO AbpUserRoles VALUES(13,1,2),(13,2,3),(13,3,2)',
            "INSERT INTO AbpPermissions VALUES('Dms.Employee',1,1,NULL,2),('Dms.WorkDepartment',0,1,NULL,2),('WrongTenant',1,2,NULL,3),('DeletedRole',1,3,NULL,2)",
        ]:conn.execute(text(sql))
        @contextmanager
        def read():yield conn
        monkeypatch.setattr(knowledge_db,'read_connection',read)
        yield conn
    engine.dispose()


def test_role_grants_and_tenant_filter(db):
    access=knowledge_db.find_access(13,2)
    assert access.has('Dms.Employee')
    assert not access.has('Dms.WorkDepartment')
    assert not access.has('WrongTenant') and not access.has('DeletedRole')
    assert knowledge_db.find_access(13,3) is None


def test_direct_deny_overrides_role(db):
    db.execute(text("INSERT INTO AbpPermissions VALUES('Dms.Employee',0,NULL,13,2)"))
    assert not knowledge_db.find_access(13,2).has('Dms.Employee')


def test_direct_grant_overrides_role_false_and_wrong_tenant_deny(db):
    db.execute(text("INSERT INTO AbpPermissions VALUES('Dms.WorkDepartment',1,NULL,13,2),('Dms.Employee',0,NULL,13,3)"))
    access=knowledge_db.find_access(13,2)
    assert access.has('Dms.WorkDepartment') and access.has('Dms.Employee')


def test_revoking_role_membership_takes_effect(db):
    assert knowledge_db.find_access(13,2).has('Dms.Employee')
    db.execute(text('DELETE FROM AbpUserRoles WHERE TenantId=2 AND UserId=13'))
    assert not knowledge_db.find_access(13,2).has('Dms.Employee')
