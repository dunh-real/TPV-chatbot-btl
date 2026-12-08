"""Durable BE lifecycle sync with real local Qdrant; no network/model required."""
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from qdrant_client import AsyncQdrantClient, models

from app.core import runtime
from app.core.config import Settings
from app.core.request_context import RequestContext, activate_context
from app.schemas.knowledge import KnowledgeUpsert, KnowledgeDelete
from app.services.knowledge_state import KnowledgeState
from app.services import knowledge_sync as sync
from app.services.integration_errors import IntegrationError
from app.rag.vectorstore import QdrantVectorStore, ChunkPoint
from app.rag.embedding import HybridEmbedding, SparseEmbedding


def event(revision=1, **kw):
    return KnowledgeUpsert.model_validate(dict(user_id=11,tenant_id=2,doc_id='sql:17',event_id=f'e{revision}',revision=revision,
        bucket='btl-ai',object_key='knowledge/2/17/a.txt',file_name='a.txt',file_size=3,
        sha256=hashlib.sha256(b'abc').hexdigest(),partition_id=7,partition_type='Personal',title='Report',**kw))


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    cfg = Settings(_env_file=None, knowledge_sync_enabled=True, knowledge_state_path=str(tmp_path/'state.sqlite3'),
        dense_vector_size=2, qdrant_collection='old_law', knowledge_collection='test_knowledge',
        minio_bucket='btl-ai', minio_endpoint='localhost:9000')
    token = runtime.runtime_settings.set(cfg)
    state = KnowledgeState()
    context = RequestContext(user_id=11,tenant_id=2,doc_ids=('sql:17',))
    store = QdrantVectorStore(cfg.model_copy(update={'qdrant_collection':cfg.knowledge_collection}),
        client=AsyncQdrantClient(':memory:'))
    monkeypatch.setattr('app.services.knowledge_db.verify_document',lambda *a: {})
    monkeypatch.setattr(sync,'validate_source',lambda *a: None)
    embed = AsyncMock()
    async def build(e,t,g,s):
        await embed()
        vector = HybridEmbedding([1.,0.],SparseEmbedding([1],[1.]),SparseEmbedding([1],[1.]))
        return await s.upsert_chunks([ChunkPoint(e.doc_id,0,'abc',vector,sync.metadata(e,t,g),snapshot=int(g,16))])
    monkeypatch.setattr(sync,'chunks_from_file',build)
    yield state,context,store,embed
    await store.close()
    runtime.runtime_settings.reset(token)


async def run(setup,e,kind='upsert'):
    state,context,store,_ = setup
    job=state.enqueue(kind,e,context)
    await sync.process_one(state,store)
    return state.job(job['job_id'],2,11)


async def test_upsert_stable_id_and_metadata_only_no_embedding(setup):
    state,context,store,embed=setup
    assert (await run(setup,event()))['status']=='indexed'
    assert embed.await_count==1
    updated=event(2).model_copy(update={'folder_id':22,'security_level':'MAT','title':'Changed'})
    assert (await run(setup,updated))['status']=='indexed'
    assert embed.await_count==1
    rows=state.active(2,['sql:17'])
    assert len(rows)==1 and json.loads(rows[0]['metadata'])['folder_id']==22
    with activate_context(context):
        points=await store.scroll_document('sql:17')
    assert len(points)==1 and points[0]['erp_doc_id']==17 and points[0]['doc_id']=='sql:17'
    assert points[0]['security_level']=='MAT'


async def test_duplicate_event_and_conflicting_revisions(setup):
    state,context,store,embed=setup
    first=state.enqueue('upsert',event(),context)
    assert state.enqueue('upsert',event(),context)['job_id']==first['job_id']
    with pytest.raises(IntegrationError):
        state.enqueue('upsert',event().model_copy(update={'title':'different'}),context)
    with pytest.raises(IntegrationError):
        state.enqueue('upsert',event().model_copy(update={'event_id':'different'}),context)


async def test_delete_closes_scope_immediately_and_no_database_read(setup,monkeypatch):
    state,context,store,embed=setup
    await run(setup,event())
    monkeypatch.setattr('app.services.knowledge_db.verify_document',lambda *a: (_ for _ in ()).throw(AssertionError('DB must not be called')))
    e=KnowledgeDelete(doc_id='sql:17',event_id='d2',revision=2,reason='Expired')
    job=state.enqueue('delete',e,context)
    assert state.active(2,['sql:17'])==[]
    await sync.process_one(state,store)
    assert state.job(job['job_id'],2,11)['status']=='deleted'
    assert (await store.client.count(store.collection,exact=True)).count==0
    assert (await run(setup,KnowledgeDelete(doc_id='sql:17',event_id='d3',revision=3,reason='Deleted'),'delete'))['status']=='deleted'
    # Retrying an already-seen event returns its old job without resurrecting anything.
    state.enqueue('upsert',event(),context)
    assert state.active(2,['sql:17'])==[]
    with pytest.raises(IntegrationError):
        state.enqueue('upsert',event().model_copy(update={'event_id':'late-old'}),context)


async def test_new_event_fences_ingest_in_flight(setup,monkeypatch):
    state,context,store,embed=setup
    original=sync.chunks_from_file
    async def delayed(e,t,g,s):
        count=await original(e,t,g,s)
        state.enqueue('delete',KnowledgeDelete(doc_id=e.doc_id,event_id='delete',revision=2,reason='Removed'),context)
        return count
    monkeypatch.setattr(sync,'chunks_from_file',delayed)
    job=await run(setup,event())
    assert job['status']=='failed' and job['error_code']=='SUPERSEDED'
    assert state.active(2,['sql:17'])==[]
    await sync.process_one(state,store)
    assert (await store.client.count(store.collection,exact=True)).count==0


async def test_restart_recovers_processing_job(setup):
    state,context,store,embed=setup
    job=state.enqueue('upsert',event(),context)
    assert state.claim()['id']==job['job_id']
    restarted=KnowledgeState(state.path)
    await sync.process_one(restarted,store)
    assert restarted.job(job['job_id'],2,11)['status']=='indexed'


async def test_failed_new_generation_keeps_old_visible(setup,monkeypatch):
    state,context,store,embed=setup
    await run(setup,event())
    old=state.active(2,['sql:17'])[0]['generation']
    async def broken(*a):raise IntegrationError('INVALID_REQUEST','Checksum sai',409)
    monkeypatch.setattr(sync,'chunks_from_file',broken)
    e=event(2).model_copy(update={'sha256':'0'*64})
    job=await run(setup,e)
    assert job['status']=='failed'
    assert state.active(2,['sql:17'])[0]['generation']==old


async def test_tenant_and_whitelist_enforced(setup):
    state,context,store,embed=setup
    await run(setup,event())
    for ctx in [RequestContext(user_id=11,tenant_id=3,doc_ids=('sql:17',)),RequestContext(user_id=11,tenant_id=2)]:
        with activate_context(ctx): assert await store.scroll_document('sql:17')==[]
    with pytest.raises(IntegrationError):state.job('not-found',3,11)


@pytest.mark.parametrize('changes',[{'lifecycle_status':'Draft'},{'approval_status':'Pending'},
    {'object_key':'../a.txt'},{'file_name':'../a.txt'},{'sha256':'bad'}])
def test_invalid_events_rejected(changes):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):KnowledgeUpsert.model_validate({**event().model_dump(),**changes})


def test_bounded_download_and_checksum(monkeypatch,tmp_path):
    from app.core.config import Settings
    class Reply:
        def __init__(self,parts):self.parts=parts;self.closed=False;self.released=False
        def stream(self,*a):return iter(self.parts)
        def close(self):self.closed=True
        def release_conn(self):self.released=True
    reply=Reply([b'ab',b'c'])
    client=SimpleNamespace(get_object=lambda *a,**kw:reply)
    monkeypatch.setattr(sync,'ObjectStorage',lambda:SimpleNamespace(source_client=lambda _:client))
    token=runtime.runtime_settings.set(Settings(_env_file=None,knowledge_max_file_bytes=10))
    try:
        sync.download(event(),tmp_path/'a.txt')
        assert reply.closed and reply.released and (tmp_path/'a.txt').read_bytes()==b'abc'
        reply=Reply([b'abcd'])
        with pytest.raises(IntegrationError):sync.download(event(),tmp_path/'too-big.txt')
        assert reply.closed and reply.released
        reply=Reply([b'bad'])
        with pytest.raises(IntegrationError):sync.download(event(),tmp_path/'bad.txt')
    finally:runtime.runtime_settings.reset(token)


async def test_os_lock_prevents_second_worker(setup):
    import fcntl
    state,context,store,embed=setup
    job=state.enqueue('upsert',event(),context)
    with state.path.with_suffix('.worker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        assert await sync.process_one(state,store) is False
        assert state.job(job['job_id'],2,11)['status']=='queued'
    assert await sync.process_one(state,store) is True


async def test_unpublished_generation_is_not_visible(setup,monkeypatch):
    state,context,store,embed=setup
    original=sync.chunks_from_file
    async def interrupted(e,t,g,s):
        await original(e,t,g,s)
        with activate_context(context):assert await store.scroll_document('sql:17')==[]
        raise IntegrationError('NO_CONTEXT','Interrupted before publication',422)
    monkeypatch.setattr(sync,'chunks_from_file',interrupted)
    assert (await run(setup,event()))['status']=='failed'
    with activate_context(context):assert await store.scroll_document('sql:17')==[]


async def test_generic_failure_retries_but_never_publishes_partial_data(setup,monkeypatch):
    state,context,store,embed=setup
    async def transient(*a):raise TimeoutError('transient')
    monkeypatch.setattr(sync,'chunks_from_file',transient)
    job=state.enqueue('upsert',event(),context)
    for _ in range(3):await sync.process_one(state,store)
    final=state.job(job['job_id'],2,11)
    assert final['status']=='failed' and final['attempts']==3
    assert state.active(2,['sql:17'])==[]


async def test_gc_removes_unpublished_orphans_and_keeps_active(setup,monkeypatch):
    state,context,store,embed=setup
    await run(setup,event())
    active=state.active(2,context.doc_ids)[0]['generation']
    original=sync.chunks_from_file
    async def partial(e,t,g,s):
        await original(e,t,g,s)
        raise IntegrationError('NO_CONTEXT','failed before publication',422)
    monkeypatch.setattr(sync,'chunks_from_file',partial)
    await run(setup,event(2).model_copy(update={'sha256':'0'*64}))
    assert (await store.client.count(store.collection,exact=True)).count==2
    await sync.collect_orphans(state,store,2)
    assert (await store.client.count(store.collection,exact=True)).count==1
    with activate_context(context):
        assert (await store.scroll_document('sql:17'))[0]['generation']==active
