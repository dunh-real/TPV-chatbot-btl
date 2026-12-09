"""Durable AI-owned tasks/artifacts, single host SQLite; never writes BE tables."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from fastapi import HTTPException
from app.core.config import get_settings


class LeaseLost(RuntimeError):
    pass


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class DeliveryState:
    def __init__(self):
        self.path = Path(get_settings().be_task_state_path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS jobs (
              id INTEGER PRIMARY KEY AUTOINCREMENT, tenant INTEGER NOT NULL, user INTEGER NOT NULL,
              external INTEGER, kind TEXT NOT NULL, origin TEXT NOT NULL, digest TEXT NOT NULL,
              parameters TEXT NOT NULL, context TEXT NOT NULL, retry_of INTEGER,
              status TEXT NOT NULL DEFAULT 'Queued', progress INTEGER NOT NULL DEFAULT 0,
              stage TEXT NOT NULL DEFAULT 'accepted', created REAL NOT NULL, updated REAL NOT NULL,
              token TEXT, lease REAL, result TEXT, error_code TEXT, notify INTEGER NOT NULL DEFAULT 0,
              read_at REAL, acknowledged REAL,
              UNIQUE(retry_of));
            CREATE UNIQUE INDEX IF NOT EXISTS first_external ON jobs(tenant,external)
              WHERE retry_of IS NULL AND external IS NOT NULL;
            CREATE TABLE IF NOT EXISTS artifacts (
              name TEXT PRIMARY KEY, job INTEGER NOT NULL, checksum TEXT NOT NULL,
              size INTEGER NOT NULL, expires REAL NOT NULL, downloads INTEGER NOT NULL DEFAULT 0,
              deleted INTEGER NOT NULL DEFAULT 0);
            ''')

    @contextmanager
    def connect(self):
        descriptor=os.open(self.path,os.O_CREAT | os.O_RDWR,0o600)
        os.close(descriptor)
        self.path.chmod(0o600)
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA journal_mode=WAL')
            self.path.chmod(0o600)
            with db:yield db
        finally:db.close()

    def submit(self, kind, parameters, context, *, origin='queued', notify=False, retry_of=None):
        digest = hashlib.sha256(dumps([kind,parameters,context.model_dump(exclude={'request_id'})]).encode()).hexdigest()
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = None
            if retry_of:
                existing = db.execute('SELECT * FROM jobs WHERE retry_of=?',(retry_of,)).fetchone()
            elif context.task_id:
                existing = db.execute('SELECT * FROM jobs WHERE tenant=? AND external=? AND retry_of IS NULL',
                                      (context.tenant_id,context.task_id)).fetchone()
            if existing:
                if existing['user'] != context.user_id or existing['digest'] != digest:
                    raise HTTPException(409,'Task ID đã nhận với nội dung hoặc phạm vi khác')
                return dict(existing),False
            cursor = db.execute('INSERT INTO jobs(tenant,user,external,kind,origin,digest,parameters,context,retry_of,created,updated,notify) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', (context.tenant_id,context.user_id,context.task_id,kind,origin,digest,
                dumps(parameters),context.model_dump_json(),retry_of,now,now,int(notify)))
            return dict(db.execute('SELECT * FROM jobs WHERE id=?',(cursor.lastrowid,)).fetchone()),True

    def owned(self, task_id, tenant, user):
        with self.connect() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=? AND tenant=? AND user=?',(task_id,tenant,user)).fetchone()
        if row is None:raise HTTPException(404,'Không tìm thấy tác vụ')
        return dict(row)

    def claim(self, task_id=None):
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM jobs WHERE status='Queued' AND " +
                ('id=?' if task_id is not None else "origin='queued'") + ' ORDER BY id LIMIT 1',
                (task_id,) if task_id is not None else ()).fetchone()
            if row is None:return None
            token=uuid.uuid4().hex
            db.execute("UPDATE jobs SET status='Processing',progress=1,stage='checking_access',token=?,lease=?,updated=? WHERE id=?",
                (token,now+get_settings().task_lease_seconds,now,row['id']))
            return dict(db.execute('SELECT * FROM jobs WHERE id=?',(row['id'],)).fetchone())

    @staticmethod
    def fence(db, row):
        found = db.execute("SELECT id FROM jobs WHERE id=? AND token=? AND status='Processing' AND lease>?",
                           (row['id'],row['token'],time.time())).fetchone()
        if not found:raise LeaseLost('Lần chạy không còn sở hữu tác vụ')

    def heartbeat(self, row):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE');self.fence(db,row)
            db.execute('UPDATE jobs SET lease=?,updated=? WHERE id=?',
                (time.time()+get_settings().task_lease_seconds,time.time(),row['id']))

    def progress(self, row, percent, stage):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE');self.fence(db,row)
            db.execute('UPDATE jobs SET progress=MAX(progress,?),stage=?,updated=? WHERE id=?',
                (min(99,percent),stage,time.time(),row['id']))

    def finish(self, row, result, artifact=None, *, needs_input=False):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE');self.fence(db,row)
            if artifact:
                db.execute('INSERT INTO artifacts(name,job,checksum,size,expires) VALUES(?,?,?,?,?)',
                    (artifact['name'],row['id'],artifact['sha256'],artifact['size'],artifact['expires_at']))
            db.execute("UPDATE jobs SET status=?,progress=100,stage=?,result=?,updated=?,token=NULL,lease=NULL WHERE id=?",
                ('Cancelled' if needs_input else 'Completed','needs_input' if needs_input else 'completed',dumps(result),time.time(),row['id']))

    def fail(self, row, code='EXECUTION_FAILED', *, validation=None):
        with self.connect() as db:
            changed = db.execute("UPDATE jobs SET status='Failed',stage='failed',error_code=?,updated=?,token=NULL,lease=NULL "
                "WHERE id=? AND token=? AND status='Processing'",(code,time.time(),row['id'],row['token']))
            if validation is not None and changed.rowcount:
                db.execute("UPDATE jobs SET result=? WHERE id=? AND token IS NULL AND error_code=?",
                    (dumps({'validation':validation}),row['id'],code))

    def recover(self):
        now=time.time()
        with self.connect() as db:
            db.execute("UPDATE jobs SET status='Failed',stage='failed',error_code='INTERRUPTED',token=NULL,lease=NULL,updated=? "
                "WHERE (status='Processing' AND lease<?) OR (status='Queued' AND origin='inline' AND updated<?)",
                (now,now,now-get_settings().task_lease_seconds))

    def artifact(self, name, tenant, user, *, count=False):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT a.*,j.tenant,j.user,j.kind,j.context,j.parameters FROM artifacts a JOIN jobs j ON j.id=a.job "
                "WHERE a.name=? AND j.tenant=? AND j.user=? AND j.status='Completed' AND a.deleted=0 AND a.expires>?",
                (name,tenant,user,time.time())).fetchone()
            if row is None:raise HTTPException(404,'Không tìm thấy sản phẩm còn hiệu lực')
            if count:db.execute('UPDATE artifacts SET downloads=downloads+1 WHERE name=?',(name,))
            return dict(row)

    def acknowledge(self, row, checksum=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            artifact=db.execute('SELECT * FROM artifacts WHERE job=? AND deleted=0 AND expires>?',
                                (row['id'],time.time())).fetchone()
            if row['status']!='Completed' or not artifact:raise HTTPException(409,'Chưa có sản phẩm còn hiệu lực')
            if checksum and checksum!=artifact['checksum']:raise HTTPException(409,'Checksum xác nhận không khớp')
            db.execute('UPDATE jobs SET acknowledged=? WHERE id=?',(time.time(),row['id']))

    def list_owned(self, tenant, user, page, page_size, status=None, kind=None, since=None, until=None, external=None):
        where='tenant=? AND user=?';args=[tenant,user]
        for field,value in [('status',status),('kind',kind),('external',external)]:
            if value is not None:where+=' AND '+field+'=?';args.append(value)
        for operator,value in [('>=',since),('<=',until)]:
            if value is not None:where+=' AND created'+operator+'?';args.append(value)
        with self.connect() as db:
            total=db.execute('SELECT COUNT(*) FROM jobs WHERE '+where,args).fetchone()[0]
            rows=db.execute('SELECT * FROM jobs WHERE '+where+' ORDER BY id DESC LIMIT ? OFFSET ?',
                            [*args,page_size,(page-1)*page_size]).fetchall()
        return [dict(r) for r in rows],total

    def update_owned(self, row, **values):
        if set(values)-{'notify','read_at'}:raise ValueError('Unsupported job update')
        with self.connect() as db:
            db.execute('UPDATE jobs SET '+','.join(k+'=?' for k in values)+' WHERE id=? AND tenant=? AND user=?',
                       [*values.values(),row['id'],row['tenant'],row['user']])

    def delete_output(self, row):
        if row['status'] not in {'Completed','Failed','Cancelled'}:raise HTTPException(409,'Tác vụ đang chạy')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE artifacts SET deleted=1 WHERE job=?',(row['id'],))
            db.execute('UPDATE jobs SET result=NULL,updated=? WHERE id=?',(time.time(),row['id']))

    def expired(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM artifacts WHERE deleted=1 OR expires<=?',(time.time(),))]
