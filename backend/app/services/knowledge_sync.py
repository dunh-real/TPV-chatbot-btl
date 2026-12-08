"""MinIO -> hybrid Qdrant generation -> durable manifest, serialized per host."""
import asyncio
import fcntl
import hashlib
import json
import logging
import tempfile
import uuid
from pathlib import Path

import anyio
from qdrant_client import models

from app.core.config import get_settings
from app.core.request_context import RequestContext, activate_context
from app.rag.vectorstore import ChunkPoint, QdrantVectorStore
from app.schemas.knowledge import KnowledgeUpsert
from app.services.integration_errors import IntegrationError
from app.services.knowledge_state import KnowledgeState
from app.services.object_storage import ObjectStorage

logger = logging.getLogger(__name__)


def knowledge_store():
    cfg = get_settings()
    if cfg.knowledge_collection in {cfg.qdrant_collection,cfg.qdrant_conversation_collection,cfg.report_source_collection}:
        raise IntegrationError('CONFIG_INVALID','Collection kho BE phải tách khỏi kho cũ, pháp luật và hội thoại',503)
    return QdrantVectorStore(cfg.model_copy(update={'qdrant_collection':cfg.knowledge_collection}))


def document_filter(tenant, doc, generation=None):
    terms = [models.FieldCondition(key='tenant_id',match=models.MatchValue(value=tenant)),
             models.FieldCondition(key='erp_doc_id',match=models.MatchValue(value=int(doc[4:])))]
    if generation:
        terms.append(models.FieldCondition(key='generation',match=models.MatchValue(value=generation)))
    return models.Filter(must=terms)


def signature(event):
    cfg = get_settings()
    shape = {key:getattr(cfg,key) for key in ('embedding_model','dense_vector_size','chunk_min_tokens',
             'chunk_ideal_tokens','chunk_max_tokens','chunk_hard_cap','chunk_overlap','doc_card_enabled')}
    return hashlib.sha256(json.dumps([event.sha256.lower(),shape],sort_keys=True).encode()).hexdigest()


def metadata(event, tenant, generation):
    data = event.model_dump(mode='json',exclude={'event_id','revision','time','roles','user_id'})
    return {**data,'erp_doc_id':int(event.doc_id[4:]),'tenant_id':tenant,'generation':generation,
            'source':event.file_name,'doc_title':event.title,'doc_type':event.document_type or event.file_ext,
            'storage_bucket':event.bucket,'storage_object_key':event.object_key,
            'checksum_sha256':event.sha256.lower(),'file_size_bytes':event.file_size,
            'original_filename':event.file_name}


def validate_source(event):
    cfg = get_settings()
    ObjectStorage().validate_bucket(event.bucket)
    if not event.object_key.startswith(cfg.knowledge_prefix) or event.file_size>cfg.knowledge_max_file_bytes:
        raise IntegrationError('INVALID_REQUEST','File nằm ngoài prefix hoặc vượt giới hạn dung lượng',422)
    from app.rag.converter import SUPPORTED_SUFFIXES
    if Path(event.file_name).suffix.lower() not in SUPPORTED_SUFFIXES:
        raise IntegrationError('INVALID_REQUEST','Định dạng file chưa được hỗ trợ',422)


def download(event, path):
    storage = ObjectStorage()
    response = storage.source_client(event.bucket).get_object(event.bucket,event.object_key)
    size = 0
    digest = hashlib.sha256()
    try:
        with path.open('wb') as target:
            for chunk in response.stream(1024*1024):
                size += len(chunk)
                if size>get_settings().knowledge_max_file_bytes or size>event.file_size:
                    raise IntegrationError('CONTEXT_TOO_LONG','File tải vượt kích thước cho phép',413)
                target.write(chunk)
                digest.update(chunk)
    finally:
        response.close()
        response.release_conn()
    if size!=event.file_size or digest.hexdigest()!=event.sha256.lower():
        raise IntegrationError('INVALID_REQUEST','Kích thước hoặc SHA-256 file không khớp',409)


async def chunks_from_file(event, tenant, generation, store):
    from app.rag.converter import get_converter
    from app.rag.chunking import Chunker
    from app.rag.embedding import embed_documents
    from app.rag.ingestion import IngestionPipeline, contextualize
    cfg = get_settings().model_copy(update={'chunk_legal_structure':False})
    base = metadata(event,tenant,generation)
    with tempfile.TemporaryDirectory(prefix='knowledge-') as folder:
        path = Path(folder)/event.file_name
        await anyio.to_thread.run_sync(lambda: download(event,path))
        loaded = await anyio.to_thread.run_sync(lambda: get_converter().convert(path))
        if not loaded.text.strip():
            raise IntegrationError('NO_CONTEXT','Không đọc được nội dung tài liệu',422)
        if len(loaded.text)>2_000_000:
            raise IntegrationError('CONTEXT_TOO_LONG','Tài liệu vượt giới hạn text',413)
        chunker = Chunker(cfg)
        chunks = await anyio.to_thread.run_sync(lambda: chunker.split(loaded.text,base))
        pipeline = IngestionPipeline(cfg,store)
        if cfg.doc_card_enabled:
            chunks = pipeline._with_doc_card(loaded.text,event.title,base,chunks)
        if not chunks or len(chunks)>5000:
            raise IntegrationError('CONTEXT_TOO_LONG','Số chunk không hợp lệ (1..5000)',422)
        pages = pipeline._locate_pages(loaded.text,chunks,loaded.page_offsets or [])
        count = 0
        for start in range(0,len(chunks),16):
            batch = chunks[start:start+16]
            vectors = await anyio.to_thread.run_sync(lambda: embed_documents([contextualize(event.title,c.text) for c in batch]))
            points = [ChunkPoint(event.doc_id,c.index,c.text,v,{**base,**c.metadata,
                'section':c.section_label,'page':pages[start+i]},snapshot=int(generation,16))
                for i,(c,v) in enumerate(zip(batch,vectors,strict=True))]
            count += await store.upsert_chunks(points)
        return count


async def clone_metadata(event, old, tenant, generation, store):
    offset = None
    count = 0
    while True:
        points,offset = await store.client.scroll(store.collection,
            scroll_filter=document_filter(tenant,event.doc_id,old['generation']),offset=offset,
            limit=64,with_payload=True,with_vectors=True)
        if points:
            await store.client.upsert(store.collection,points=[models.PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL,f'{tenant}:{event.doc_id}:{generation}:{p.id}')),
                vector=p.vector,payload={**p.payload,**metadata(event,tenant,generation)}) for p in points],wait=True)
        count += len(points)
        if offset is None:
            break
    if count!=old['chunk_count'] or not count:
        raise IntegrationError('CONFIG_INVALID','Bộ chunk cũ không đầy đủ, cần nạp lại nội dung',409)
    return count


async def delete_generation(store, tenant, doc, generation=None, keep=None):
    query = document_filter(tenant,doc,generation)
    if keep:
        query.must_not=[models.FieldCondition(key='generation',match=models.MatchValue(value=keep))]
    await store.client.delete(store.collection,points_selector=models.FilterSelector(filter=query),wait=True)


async def process(job, state, store):
    current = state.current(job)
    if current['revision']!=job['revision']:
        state.fail(job,'SUPERSEDED','Sự kiện đã được thay thế')
        return
    if job['kind']=='delete':
        await delete_generation(store,job['tenant'],job['doc'])
        state.publish(job,None,{},None,0)
        return
    event = KnowledgeUpsert.model_validate_json(job['payload'])
    from app.services.knowledge_db import verify_document
    await anyio.to_thread.run_sync(lambda: verify_document(event,job['tenant']))
    validate_source(event)
    generation = uuid.uuid4().hex
    sig = signature(event)
    if current['generation'] and current['signature']==sig:
        count = await clone_metadata(event,current,job['tenant'],generation,store)
    else:
        count = await chunks_from_file(event,job['tenant'],generation,store)
    base = metadata(event,job['tenant'],generation)
    # Revalidate lifecycle before publishing a potentially long OCR/embedding job.
    # Failed/crashed unpublished generations stay invisible and are cleaned after a successful retry/delete.
    await anyio.to_thread.run_sync(lambda: verify_document(event,job['tenant']))
    if not state.publish(job,generation,base,sig,count):
        await delete_generation(store,job['tenant'],job['doc'],generation)
        return
    # Publication is durable already; cleanup failure must not retry a successful event.
    try:
        await delete_generation(store,job['tenant'],job['doc'],keep=generation)
    except Exception:
        logger.exception('Không dọn được chunk thế hệ cũ, job=%s',job['id'])


async def process_one(state=None, store=None):
    state = state or KnowledgeState()
    lock_path = state.path.with_suffix('.worker.lock')
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        job = state.claim()
        if job is None:
            return False
        own = store is None
        store = store or knowledge_store()
        try:
            await store.ensure_collection()
            for field,schema in (('generation','keyword'),('erp_doc_id','integer'),('folder_id','integer'),
                                 ('document_type','keyword'),('security_level','keyword'),('partition_type','keyword')):
                await store.client.create_payload_index(store.collection,field,field_schema=schema,wait=True)
            context = RequestContext.model_validate_json(job['context'])
            with activate_context(context):
                await process(job,state,store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception('Knowledge job failed id=%s',job['id'])
            from minio.error import S3Error
            if isinstance(exc,S3Error) and exc.code in {'NoSuchKey','NoSuchObject','NoSuchBucket','AccessDenied'}:
                exc = IntegrationError('PARTITION_DENIED' if exc.code=='AccessDenied' else 'NO_CONTEXT',
                    'Không có quyền đọc file MinIO' if exc.code=='AccessDenied' else 'Không tìm thấy file nguồn MinIO',
                    403 if exc.code=='AccessDenied' else 404)
            known = isinstance(exc,IntegrationError)
            state.fail(job,exc.code if known else 'INGEST_FAILED',
                exc.message if known else 'Không hoàn tất ingest; xem log theo job_id',
                retry=not known and job['attempts']<get_settings().knowledge_job_attempts)
        finally:
            if own:
                await store.close()
        return True


async def serve():
    while True:
        try:
            worked = await process_one()
            await asyncio.sleep(.2 if worked else 2)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('Knowledge worker unavailable')
            await asyncio.sleep(5)


def retrieval_filter(query_filter=None):
    from app.core.runtime import be_request
    context = be_request.get()
    from app.core.context import current_principal
    tenant = context.tenant_id if context else current_principal().tenant_id
    active = KnowledgeState().active(tenant,context.doc_ids if context else [])
    generations = [row['generation'] for row in active]
    terms = [models.FieldCondition(key='generation',match=models.MatchAny(any=generations)),
             models.FieldCondition(key='tenant_id',match=models.MatchValue(value=tenant if tenant is not None else -1)),
             models.FieldCondition(key='erp_doc_id',match=models.MatchAny(any=[int(r['doc'][4:]) for r in active]))]
    if query_filter is not None:
        terms.append(query_filter)
    from app.services.vector_metadata import restrict
    return restrict(models.Filter(must=terms))


def document_metadata(ids):
    from app.core.runtime import be_request
    context = be_request.get()
    if context is None:
        return {}
    return {row['doc']:{**json.loads(row['metadata']),'chunk_count':row['chunk_count']} for row in
            KnowledgeState().active(context.tenant_id,set(ids)&set(context.doc_ids))}


async def collect_orphans(state, store, tenant):
    """Only while holding the worker lock: remove failed/obsolete generations."""
    with state.path.with_suffix('.worker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with state.connect() as db:
            rows=[dict(r) for r in db.execute('SELECT * FROM documents WHERE tenant=?',(tenant,))]
        for row in rows:
            keep=row['generation'] if row['desired']=='upsert' else None
            await delete_generation(store,tenant,row['doc'],keep=keep)
        return len(rows)
