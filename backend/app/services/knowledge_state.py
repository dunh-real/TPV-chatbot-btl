"""Local durable job/manifest store. BE PostgreSQL is never used for writes.

One host, shared local filesystem: an OS file lock serializes workers; SQLite
transactions fence publication against newer events. Not a distributed queue.
"""
import hashlib
from contextlib import contextmanager
import json
import sqlite3
import time
import uuid
from pathlib import Path

from app.core.config import get_settings
from app.services.integration_errors import IntegrationError


class KnowledgeState:
    def __init__(self, path=None):
        self.path = Path(path or get_settings().knowledge_state_path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS documents (
              tenant INTEGER NOT NULL, doc TEXT NOT NULL, revision INTEGER NOT NULL,
              desired TEXT NOT NULL, generation TEXT, metadata TEXT, signature TEXT,
              chunk_count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(tenant,doc));
            CREATE TABLE IF NOT EXISTS jobs (
              id TEXT PRIMARY KEY, tenant INTEGER NOT NULL, user INTEGER NOT NULL,
              event TEXT NOT NULL, digest TEXT NOT NULL, doc TEXT NOT NULL,
              revision INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
              context TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
              created REAL NOT NULL, updated REAL NOT NULL, error_code TEXT, message TEXT,
              chunk_count INTEGER NOT NULL DEFAULT 0, UNIQUE(tenant,event));
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA journal_mode=WAL')
            self.path.chmod(0o600)
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, kind, event, context):
        payload = event.model_dump(mode='json')
        doc = payload['doc_id']
        tenant = context.tenant_id
        digest = hashlib.sha256(json.dumps([kind, payload], sort_keys=True).encode()).hexdigest()
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT * FROM jobs WHERE tenant=? AND event=?', (tenant,event.event_id)).fetchone()
            if existing:
                if existing['digest'] != digest or existing['user'] != context.user_id:
                    raise IntegrationError('INVALID_REQUEST', 'event_id đã dùng với nội dung/người thao tác khác', 409)
                return self.public(existing)
            current = db.execute('SELECT * FROM documents WHERE tenant=? AND doc=?', (tenant,doc)).fetchone()
            if current and event.revision <= current['revision']:
                raise IntegrationError('INVALID_REQUEST', 'revision phải lớn hơn sự kiện trước của tài liệu', 409)
            db.execute('INSERT INTO documents(tenant,doc,revision,desired) VALUES(?,?,?,?) '
                       'ON CONFLICT(tenant,doc) DO UPDATE SET revision=excluded.revision,desired=excluded.desired',
                       (tenant,doc,event.revision,kind))
            jid = str(uuid.uuid4())
            db.execute('INSERT INTO jobs(id,tenant,user,event,digest,doc,revision,kind,payload,context,status,created,updated) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', (jid,tenant,context.user_id,event.event_id,digest,doc,
                       event.revision,kind,json.dumps(payload),context.model_dump_json(),'queued',now,now))
            return self.public(db.execute('SELECT * FROM jobs WHERE id=?',(jid,)).fetchone())

    @staticmethod
    def public(row):
        return {k: row[k] for k in ('status','revision','chunk_count','error_code','message','attempts')} | {
            'job_id':row['id'], 'doc_id':row['doc']}

    def job(self, jid, tenant, user):
        with self.connect() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=? AND tenant=? AND user=?',(jid,tenant,user)).fetchone()
            if row is None:
                raise IntegrationError('PARTITION_DENIED','Không tìm thấy job trong phạm vi người dùng',404)
            return self.public(row)

    def claim(self):
        # Caller holds the OS worker lock, so any abandoned processing job is recoverable.
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE jobs SET status='queued' WHERE status='processing'")
            row = db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET status='processing',attempts=attempts+1,updated=? WHERE id=?",(time.time(),row['id']))
            return dict(db.execute('SELECT * FROM jobs WHERE id=?',(row['id'],)).fetchone())

    def current(self, job):
        with self.connect() as db:
            row = db.execute('SELECT * FROM documents WHERE tenant=? AND doc=?',(job['tenant'],job['doc'])).fetchone()
            return dict(row) if row else None

    def publish(self, job, generation, metadata, signature, count):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            result = db.execute('UPDATE documents SET generation=?,metadata=?,signature=?,chunk_count=? '
                'WHERE tenant=? AND doc=? AND revision=? AND desired=?', (generation,json.dumps(metadata),signature,count,
                 job['tenant'],job['doc'],job['revision'],job['kind']))
            ok = result.rowcount == 1
            db.execute('UPDATE jobs SET status=?,chunk_count=?,updated=?,error_code=?,message=? WHERE id=?',
                ('indexed' if generation else 'deleted',count,time.time(),None,None,job['id']) if ok else
                ('failed',0,time.time(),'SUPERSEDED','Sự kiện đã được thay thế',job['id']))
            return ok

    def fail(self, job, code, message, retry=False):
        with self.connect() as db:
            db.execute('UPDATE jobs SET status=?,error_code=?,message=?,updated=? WHERE id=?',
                ('queued' if retry else 'failed',code,message,time.time(),job['id']))

    def active(self, tenant, ids):
        allowed = list(dict.fromkeys(ids))
        result = []
        with self.connect() as db:
            for start in range(0,len(allowed),500):
                batch = allowed[start:start+500]
                marks = ','.join('?' for _ in batch)
                rows = db.execute("SELECT * FROM documents WHERE tenant=? AND desired='upsert' "
                    f"AND generation IS NOT NULL AND doc IN ({marks})",[tenant,*batch]).fetchall()
                result.extend(dict(r) for r in rows)
        return result
