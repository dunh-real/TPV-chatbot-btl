#!/usr/bin/env python3
"""Release/migration utilities. Standard library only; never writes BE PostgreSQL."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = Path(__file__).resolve().parents[2]


def fail(message):
    raise RuntimeError(message)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b''):h.update(block)
    return h.hexdigest()


def env_file(path):
    """Parse simple literal dotenv; no eval, shell expansion or multiline secrets."""
    result = {}
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):continue
        if '=' not in line:fail('Malformed configuration line')
        key, value = line.split('=', 1)
        if not re.fullmatch(r'[A-Z][A-Z0-9_]*', key):fail('Invalid config key')
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":value = value[1:-1]
        result[key] = value
    return result


def config(path):
    c = env_file(path)
    root = Path(c['TPV_ROOT']).expanduser()
    if not root.is_absolute() or root == Path('/'):fail('TPV_ROOT must be an absolute dedicated directory')
    c['TPV_ROOT'] = str(root.resolve())
    return c


def compose(c, *args, capture=False):
    environment = os.environ.copy()
    environment.update(c)
    return subprocess.run(['docker','compose','-f',str(REPO/'deploy/compose.yaml'),*args],
        env=environment, check=True, text=True, stdout=subprocess.PIPE if capture else None)


def api(c, path, method='GET', body=None, timeout=60, binary=False):
    base = c.get('QDRANT_URL','http://127.0.0.1:6333').rstrip('/')
    headers = {'api-key':c['QDRANT_API_KEY']} if c.get('QDRANT_API_KEY') else {}
    if body is not None:headers['Content-Type']='application/json'
    request = urllib.request.Request(base+path,headers=headers,method=method,
        data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(request,timeout=timeout) as response:
        return response.read() if binary else json.load(response)


def collection_name(name):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+',name):fail('Unsupported collection name')
    return name


def has_files(path):
    return any(p.is_file() or p.is_symlink() for p in Path(path).rglob('*'))


def safe_extract(archive, target):
    """Migration data archives contain regular files/dirs only, never links/devices."""
    root = Path(target).resolve()
    root.mkdir(parents=True,exist_ok=True)
    with tarfile.open(archive,'r:*') as tar:
        for member in tar.getmembers():
            path = Path(member.name)
            if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()):
                fail('Unsafe backup archive member')
            if not (root/path).resolve().is_relative_to(root):fail('Archive escapes destination')
        tar.extractall(root,filter='data')


def model_inventory(root):
    """Dereference cache links into portable files, forbid links outside model root."""
    root = Path(root).resolve()
    files = []
    if not root.exists():fail('Model source directory not found')
    for path in sorted(root.rglob('*')):
        if path.name in {'token','stored_tokens'} or '.locks' in path.relative_to(root).parts:continue
        if path.is_symlink() and not path.resolve().is_relative_to(root):
            fail('Model symlink escapes model root; export full HF cache, not just snapshots')
        if path.is_symlink() and path.is_dir():fail('Model directory symlinks unsupported; copy directory contents explicitly')
        if path.is_dir():continue
        if not path.is_file():fail('Unsupported model file')
        files.append({'path':str(path.relative_to(root)),'size':path.stat().st_size,'sha256':digest(path)})
    if not files:fail('Model directory is empty')
    return files


def build_release(args,c):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*',args.version):fail('Invalid release version')
    dirty = subprocess.check_output(['git','status','--porcelain','--untracked-files=no'],cwd=REPO,text=True)
    # Refuse dirty tracked application files; OS metadata does not enter git archive.
    if any(not line.endswith('.DS_Store') for line in dirty.splitlines()):fail('Commit tracked code changes before releasing')
    commit = subprocess.check_output(['git','rev-parse','HEAD'],cwd=REPO,text=True).strip()
    for key in ('QDRANT_IMAGE','REDIS_IMAGE','VLLM_IMAGE'):
        pinned(c.get(key,''))
    out = Path(args.output).resolve()/args.version
    out.mkdir(parents=True,exist_ok=False)
    subprocess.run(['git','archive','--format=tar','-o',str(out/'source.tar'),commit],cwd=REPO,check=True)
    # Include only committed files, never the live workspace (.env/data/untracked docs).
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(['tar','-xf',str(out/'source.tar'),'-C',directory],check=True)
        build = ['docker','build','-f',str(Path(directory)/'backend/Dockerfile'),'-t',c['BACKEND_IMAGE'],
                 '--build-arg','INSTALL_MSODBC=0','--build-arg','APP_UID='+c.get('APP_UID','1000'),
                 '--build-arg','UV_IMAGE='+args.uv_image,'--build-arg','PYTHON_IMAGE='+args.python_image,
                 '--label','org.opencontainers.image.revision='+commit,directory]
        pinned(c['BACKEND_IMAGE']);pinned(args.uv_image);pinned(args.python_image)
        subprocess.run(build,check=True)
    inspect = json.loads(subprocess.check_output(['docker','image','inspect',c['BACKEND_IMAGE']],text=True))[0]
    if args.save_image:
        subprocess.run(['docker','save','-o',str(out/'backend-image.tar'),c['BACKEND_IMAGE']],check=True)
    manifest = {'format':1,'version':args.version,'commit':commit,'created_at':datetime.now(timezone.utc).isoformat(),
        'backend_image':c['BACKEND_IMAGE'],'backend_image_id':inspect['Id'],
        'service_images':{k:c[k] for k in ('QDRANT_IMAGE','REDIS_IMAGE','VLLM_IMAGE')},
        'build_images':{'uv':args.uv_image,'python':args.python_image},
        'dependency_lock_sha256':digest(REPO/'backend/uv.lock'),
        'files':{p.name:digest(p) for p in out.iterdir() if p.is_file()}}
    (out/'release.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print('Release created:',out)


def pinned(image):
    if not image or 'REPLACE' in image or image.endswith(':latest') or (':' not in image.rsplit('/',1)[-1] and '@sha256:' not in image):
        fail('Image must have a tested explicit version/digest, not latest or placeholder')


def preflight(args,c):
    for key in ('BACKEND_IMAGE','QDRANT_IMAGE','REDIS_IMAGE','VLLM_IMAGE'):pinned(c.get(key,''))
    profiles = set(c.get('COMPOSE_PROFILES','').split(','))
    if len(profiles & {'cpu','gpu'}) != 1:fail('Select exactly one backend profile: cpu or gpu')
    root=Path(c['TPV_ROOT'])
    if c.get('BACKEND_BIND','127.0.0.1')=='0.0.0.0':fail('Bind localhost or an explicit private interface; configure ingress separately')
    backend=root/'config/backend.env';qenv=root/'config/qdrant.env'
    for path in (Path(args.env),backend,qenv):
        if not path.is_file():fail('Missing private config: '+str(path))
        if path.stat().st_mode & 0o077:fail('Private config must have permissions 0600: '+str(path))
    b=env_file(backend);q=env_file(qenv)
    for key in ('PUBLIC_ACCESS_TOKEN','ADMIN_API_KEY','ERP_DATABASE_URL','MINIO_ACCESS_KEY','MINIO_SECRET_KEY'):
        if not b.get(key) or 'REPLACE' in b[key]:fail('Missing backend setting: '+key)
    if b.get('BE_MINIO_ENDPOINT'):
        for key in ('BE_MINIO_ACCESS_KEY','BE_MINIO_SECRET_KEY'):
            if not b.get(key) or 'REPLACE' in b[key]:fail('Missing backend setting: '+key)
        try:
            buckets = json.loads(b.get('BE_MINIO_BUCKETS',''))
        except ValueError:
            fail('BE_MINIO_BUCKETS must be a JSON list of bucket names')
        if not isinstance(buckets,list) or not buckets or any(not isinstance(v,str) or not v.strip() for v in buckets):
            fail('BE_MINIO_BUCKETS must be a nonempty JSON list of bucket names')
    if any('REPLACE' in value for value in q.values()):fail('Qdrant config still contains placeholders')
    if b.get('AI_DATABASE_URL'):fail('BE deployment requires AI_DATABASE_URL empty')
    if not b['ERP_DATABASE_URL'].startswith(('postgresql://','postgresql+psycopg://')):fail('BE deployment requires PostgreSQL ERP URL')
    if len({b.get('KNOWLEDGE_COLLECTION'),b.get('QDRANT_CONVERSATION_COLLECTION'),b.get('REPORT_SOURCE_COLLECTION')})!=3:
        fail('Knowledge/conversation/temp collections must differ')
    if not c.get('QDRANT_API_KEY') or c['QDRANT_API_KEY']!=b.get('QDRANT_API_KEY') or c['QDRANT_API_KEY']!=q.get('QDRANT__SERVICE__API_KEY'):
        fail('Qdrant keys must match in deploy/backend/qdrant env files')
    for key in ('EMBEDDING_MODEL','RERANKER_MODEL'):
        model = b.get(key,'')
        prefix='/home/app/.cache/huggingface/'
        if not model.startswith(prefix) or 'REPLACE' in model or not (root/'models/huggingface'/model[len(prefix):]).is_dir():
            fail('Missing pinned local model path: '+key)
    if not (root/'models/huggingface').is_dir():fail('HF cache missing')
    if 'llm' in profiles and not (root/'models/llm/config.json').is_file():fail('Local LLM weights/config missing')
    if b.get('LLM_MODEL')!=c.get('LLM_SERVED_NAME'):fail('Served LLM name mismatch')
    for folder in ('data','qdrant/storage','qdrant/snapshots'):
        if not (root/folder).is_dir():fail('Missing initialized directory: '+folder)
    compose(c,'config','--quiet')
    if 'gpu' in profiles or 'llm' in profiles:
        subprocess.run(['nvidia-smi','--query-gpu=name,memory.total','--format=csv,noheader'],check=True)
    print('Preflight passed. Disk free bytes:',shutil.disk_usage(root).free)


def init(args,c):
    root=Path(c['TPV_ROOT'])
    for name in ('config','data/uploads','data/output','data/be_artifacts','data/agent_configs','data/legal',
                 'data/mindmaps','models/huggingface','models/llm','qdrant/storage','qdrant/snapshots','backups'):
        (root/name).mkdir(parents=True,exist_ok=True,mode=0o700)
    print('Directories initialized. Set data/model ownership to APP_UID; copy env examples to config with mode 0600.')


def backup(args,c):
    """Stop all backend writers before Qdrant + SQLite/files snapshot; leave stopped."""
    if not args.quiesced:fail('Use --quiesced after stopping every OTHER writer/API to this Qdrant and AI data')
    root=Path(c['TPV_ROOT']);out=Path(args.output).resolve()
    if out.is_relative_to(root/'data') or out.is_relative_to(root/'models'):fail('Backup output cannot be inside source data/models')
    if not args.collections:fail('Explicit --collections required; do not backup unrelated collections')
    compose(c,'stop','backend','backend-gpu')
    if compose(c,'ps','--status','running','-q','backend','backend-gpu',capture=True).stdout.strip():fail('Backend still running')
    out.mkdir(parents=True,exist_ok=False);out.chmod(0o700)
    pipeline_keys=('EMBEDDING_MODEL','RERANKER_MODEL','SPARSE_LINEAR_REPO','SPARSE_LINEAR_FILE','DENSE_VECTOR_SIZE',
        'BM25_K1','BM25_B','BM25_AVG_LEN','BM25_USE_BIGRAMS','CHUNK_MIN_TOKENS','CHUNK_IDEAL_TOKENS','CHUNK_MAX_TOKENS','CHUNK_HARD_CAP','CHUNK_OVERLAP',
        'KNOWLEDGE_COLLECTION','QDRANT_CONVERSATION_COLLECTION','REPORT_SOURCE_COLLECTION','SHARED_LEGAL_COLLECTION')
    backend_env=root/'config/backend.env'
    backend=env_file(backend_env) if backend_env.is_file() else {}
    manifest={'format':1,'pipeline':{k:backend[k] for k in pipeline_keys if k in backend},'created_at':datetime.now(timezone.utc).isoformat(),'ai_data_root':'/srv/backend/data',
        'quiesced':True,'collections':{},'files':{},'model_files':None,
        'notice':'Sensitive AI data/model cache may contain credentials or personal data. Encrypt bundle; transfer config separately. Backend remains stopped.'}
    for name in args.collections:
        name=collection_name(name)
        info=api(c,'/collections/'+name)['result']
        snapshot=api(c,'/collections/'+name+'/snapshots','POST',timeout=3600)['result']['name']
        filename='qdrant-'+name+'.snapshot'
        # Stream large snapshots, never buffer a million-chunk collection in RAM.
        download(c,'/collections/'+name+'/snapshots/'+urllib.parse.quote(snapshot,safe=''),out/filename)
        manifest['collections'][name]={'snapshot':filename,'config':info['config'],
            'points_count':api(c,'/collections/'+name+'/points/count','POST',{'exact':True},timeout=3600)['result']['count'],'qdrant_version':api(c,'/').get('version')}
    source=root/'data'
    with tarfile.open(out/'ai-data.tar','w') as tar:
        for path in sorted(source.rglob('*')):
            if path.is_symlink():fail('AI data symlinks are not portable; migrate explicitly before backup')
            if path.is_dir():continue
            if not path.is_file():fail('Unsupported AI data file')
            if path.name.endswith(('-wal','-shm')):continue
            relative=str(path.relative_to(source))
            # SQLite backup API captures WAL consistently (all other writers must be quiesced).
            with path.open('rb') as f:sqlite=f.read(16)==b'SQLite format 3\x00'
            if sqlite:
                with tempfile.TemporaryDirectory() as directory:
                    dest=Path(directory)/'db.sqlite3'
                    with sqlite3.connect(path) as src,sqlite3.connect(dest) as target:src.backup(target)
                    with sqlite3.connect(dest) as check:
                        if check.execute('PRAGMA integrity_check').fetchone()[0]!='ok':fail('SQLite integrity check failed')
                    tar.add(dest,arcname=relative)
            else:tar.add(path,arcname=relative)
    if args.models:
        inventory=model_inventory(root/'models');manifest['model_files']=inventory
        with tarfile.open(out/'models.tar','w',dereference=True) as tar:
            for item in inventory:tar.add(root/'models'/item['path'],arcname=item['path'])
    for path in out.iterdir():
        if path.is_file():manifest['files'][path.name]={'sha256':digest(path),'size':path.stat().st_size}
    (out/'backup.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print('Backup complete:',out,'Backend remains stopped; restart explicitly after cutover decision.')


def download(c,path,target):
    headers={'api-key':c['QDRANT_API_KEY']} if c.get('QDRANT_API_KEY') else {}
    with urllib.request.urlopen(urllib.request.Request(c['QDRANT_URL'].rstrip('/')+path,headers=headers),timeout=3600) as response,Path(target).open('xb') as stream:
        shutil.copyfileobj(response,stream,length=4*1024*1024)


def verify_bundle(folder):
    folder=Path(folder).resolve();manifest=json.loads((folder/'backup.json').read_text())
    if manifest.get('format')!=1 or not manifest.get('quiesced'):fail('Unknown/unquiesced backup')
    if 'ai-data.tar' not in manifest['files']:fail('AI data archive missing from checksum manifest')
    if manifest.get('model_files') and 'models.tar' not in manifest['files']:fail('Model archive missing from checksum manifest')
    for name,meta in manifest['files'].items():
        if Path(name).name!=name:fail('Unsafe backup filename')
        path=folder/name
        if path.is_symlink() or not path.is_file() or path.stat().st_size!=meta['size'] or digest(path)!=meta['sha256']:fail('Backup checksum mismatch: '+name)
    return manifest


def upload_snapshot(c,name,path):
    # curl streams multipart uploads; avoid embedding secrets in process command line.
    with tempfile.NamedTemporaryFile(mode='w',delete=True) as cfg:
        # JSON quoting is valid for curl config quoted header values, not shell commands.
        if c.get('QDRANT_API_KEY'):cfg.write('header = '+json.dumps('api-key: '+c['QDRANT_API_KEY'])+'\n')
        cfg.flush()
        endpoint=c['QDRANT_URL'].rstrip('/')+'/collections/'+name+'/snapshots/upload?priority=snapshot&wait=true'
        subprocess.run(['curl','--fail','--silent','--show-error','--config',cfg.name,'--form','snapshot=@'+str(path),endpoint],check=True,stdout=subprocess.DEVNULL)


def restore(args,c):
    folder=Path(args.backup).resolve();manifest=verify_bundle(folder);root=Path(c['TPV_ROOT'])
    if manifest.get('pipeline'):
        target_env=env_file(root/'config/backend.env')
        if any(target_env.get(k)!=v for k,v in manifest['pipeline'].items()):fail('Target embedding/retrieval pipeline differs from backup; configure exact source values first')
    compose(c,'stop','backend','backend-gpu')
    if compose(c,'ps','--status','running','-q','backend','backend-gpu',capture=True).stdout.strip():fail('Backend still running')
    if has_files(root/'data'):fail('Restore requires empty AI data directory; archive existing state first')
    present={item['name'] for item in api(c,'/collections')['result']['collections']}
    if present & set(manifest['collections']):fail('Target collections already exist; never overwrite them automatically')
    for name,meta in manifest['collections'].items():
        collection_name(name)
        if meta.get('qdrant_version')!=api(c,'/').get('version'):fail('Restore first into the SAME Qdrant version as source')
        if meta['snapshot'] not in manifest['files']:fail('Snapshot missing from checksum manifest')
    if manifest.get('model_files') and has_files(root/'models'):fail('Model restore requires empty models directory')
    # Validate archives before changing Qdrant. Staging requires space for archive + extracted data.
    with tempfile.TemporaryDirectory(dir=root,prefix='.restore-') as stage:
        stage=Path(stage);safe_extract(folder/'ai-data.tar',stage/'data')
        if manifest.get('model_files'):
            safe_extract(folder/'models.tar',stage/'models')
            if model_inventory(stage/'models')!=manifest['model_files']:fail('Restored models differ from inventory')
        for name,meta in manifest['collections'].items():
            upload_snapshot(c,name,folder/meta['snapshot'])
            actual=api(c,'/collections/'+name)['result']
            for key in ('vectors','sparse_vectors'):
                if actual['config']['params'].get(key)!=meta['config']['params'].get(key):fail('Restored vector configuration mismatch')
            count=api(c,'/collections/'+name+'/points/count','POST',{'exact':True},timeout=3600)['result']['count']
            if meta.get('points_count') is not None and count!=meta['points_count']:fail('Restored point count mismatch')
        shutil.copytree(stage/'data',root/'data',dirs_exist_ok=True)
        if (stage/'models').exists():shutil.copytree(stage/'models',root/'models',dirs_exist_ok=True)
    print('Restored. Backend remains stopped. Set ownership, inspect legacy absolute paths, run preflight then start/verify.')


def validate_data(args,c):
    root=Path(c['TPV_ROOT'])/'data'
    prefix='/srv/backend/data/'
    checked=0
    database=root/'be_tasks.sqlite3'
    if database.exists():
        with sqlite3.connect(database) as db:
            for raw, in db.execute('SELECT parameters FROM jobs'):
                params=json.loads(raw)
                path=params.get('_source_path')
                if not path:continue
                if not path.startswith(prefix):fail('Legacy absolute source path remains; run import_legacy with explicit --map')
                candidate=(root/path[len(prefix):]).resolve()
                if not candidate.is_relative_to(root.resolve()) or not candidate.is_file():fail('Pinned source missing from migration')
                if params.get('_source_checksum')!=digest(candidate):fail('Pinned source checksum mismatch')
                checked+=1
            for name,checksum,size in db.execute('SELECT name,checksum,size FROM artifacts WHERE deleted=0'):
                if Path(name).name!=name:fail('Invalid artifact name')
                file=root/'be_artifacts'/name
                # Expired artifacts may have been physically collected; validate unexpired only below.
                import time
                expiry=db.execute('SELECT expires FROM artifacts WHERE name=?',(name,)).fetchone()[0]
                if expiry<=time.time():continue
                if not file.is_file() or file.stat().st_size!=size or digest(file)!=checksum:fail('Artifact missing/corrupt')
    print('AI data references passed; pinned inputs checked:',checked)


def http_json(url,headers=None):
    with urllib.request.urlopen(urllib.request.Request(url,headers=headers or {}),timeout=120) as response:return json.load(response)


def verify(args,c):
    root=Path(c['TPV_ROOT']);b=env_file(root/'config/backend.env')
    health=http_json(c['API_BASE_URL'].rstrip('/')+'/health')
    checks={key:health.get(key) is True for key in ('qdrant','llm','embedding','reranker','database')}
    names={item['name'] for item in api(c,'/collections')['result']['collections']}
    for key in ('KNOWLEDGE_COLLECTION','QDRANT_CONVERSATION_COLLECTION'):
        checks[key]=b.get(key) in names
    law=b.get('SHARED_LEGAL_COLLECTION')
    if b.get('SHARED_LEGAL_SEARCH_ENABLED','false').lower()=='true':checks['legal_collection']=law in names
    for name in filter(None,[b.get('KNOWLEDGE_COLLECTION'),law if checks.get('legal_collection') else None]):
        if name not in names:continue
        vectors=api(c,'/collections/'+name)['result']['config']['params'].get('vectors',{})
        dense=vectors.get('dense',{})
        checks[name+'_dimension']=dense.get('size')==int(b['DENSE_VECTOR_SIZE'])
    service='backend-gpu' if 'gpu' in c.get('COMPOSE_PROFILES','').split(',') else 'backend'
    db_check="from sqlalchemy import text; from app.services.erp_discovery import get_sql_engine; from app.services.postgres_readonly import read_transaction; c=get_sql_engine().connect(); t=read_transaction(c); t.__enter__(); assert c.execute(text('SHOW transaction_read_only')).scalar()=='on'; assert c.execute(text('SELECT 1')).scalar()==1; t.__exit__(None,None,None); c.close(); print('READ_ONLY_OK')"
    checks['postgres_read_only']='READ_ONLY_OK' in compose(c,'exec','-T',service,'python','-c',db_check,capture=True).stdout
    if c.get('TEST_USER_ID') and c.get('TEST_TENANT_ID'):
        headers={'X-Access-Token':b['PUBLIC_ACCESS_TOKEN'],'X-User-Id':c['TEST_USER_ID'],'X-Tenant-Id':c['TEST_TENANT_ID']}
        d=http_json(c['API_BASE_URL'].rstrip('/')+'/api/tasks',headers)
        checks['authenticated_tasks']='items' in d
    else:checks['authenticated_tasks']=False
    print(json.dumps({'checks':checks,'scope':'infrastructure + authenticated polling; business acceptance is separate'},indent=2))
    if not all(checks.values()):fail('Verification incomplete or degraded; see checks above')
    if args.smoke:smoke(c,b,args.smoke_timeout)


def smoke(c,b,timeout):
    if not 10<=timeout<=1800:fail('Smoke timeout must be 10..1800 seconds')
    base=c['API_BASE_URL'].rstrip('/')
    headers={'X-Access-Token':b['PUBLIC_ACCESS_TOKEN'],'X-User-Id':c['TEST_USER_ID'],'X-Tenant-Id':c['TEST_TENANT_ID']}
    def request(path,body):
        req=urllib.request.Request(base+path,headers={**headers,'Content-Type':'application/json'},data=json.dumps(body).encode())
        with urllib.request.urlopen(req,timeout=120) as response:return json.load(response)
    import uuid
    boundary=uuid.uuid4().hex
    source='Đơn vị A, tháng 11/2026. Quân số: 20 người.'
    multipart=(f'--{boundary}\r\nContent-Disposition: form-data; name="ingest"\r\n\r\nfalse\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="deployment-smoke.txt"\r\n'
        f'Content-Type: text/plain; charset=utf-8\r\n\r\n{source}\r\n--{boundary}--\r\n').encode()
    req=urllib.request.Request(base+'/api/agent/upload',headers={**headers,'Content-Type':'multipart/form-data; boundary='+boundary},data=multipart)
    with urllib.request.urlopen(req,timeout=120) as response:file_id=json.load(response)['file_id']
    job=request('/api/tasks',{'kind':'Aggregate','parameters':{'request':
        'Chỉ dùng tệp đính kèm, trích nguyên văn quân số Đơn vị A tháng 11/2026 và tạo báo cáo Word. Không tính thêm hoặc truy vấn DB/kho.',
        'file_id':file_id}})
    task=job['task_id'];deadline=time.monotonic()+timeout
    print('Smoke task_id:',task)
    while time.monotonic()<deadline:
        detail=http_json(base+'/api/tasks/'+str(task),headers)
        if detail['status'] in {'Completed','Failed','Cancelled'}:break
        time.sleep(3)
    else:fail('Smoke job timeout; inspect task_id via polling, it may still be running')
    if detail['status']!='Completed':fail('Smoke did not produce DOCX: '+detail['status']+'/'+str(detail.get('stage')))
    result=detail['result'];url=result['download_url']
    if not url.startswith('/api/') or '/download/' not in url:fail('Invalid download contract')
    with urllib.request.urlopen(urllib.request.Request(base+url,headers=headers),timeout=120) as response:
        payload=response.read()
    if not payload.startswith(b'PK') or hashlib.sha256(payload).hexdigest()!=result['artifact']['sha256']:fail('DOCX checksum/format failed')
    request('/api/tasks/'+str(task)+'/ack',{'sha256':result['artifact']['sha256']})
    print('Smoke passed: upload -> job -> DOCX checksum -> ACK. Synthetic job/input retained under normal retention policy.')


def main():
    if sys.version_info < (3,12):fail('Use Python 3.12+ for deployment utilities')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env',required=True,help='Private deploy.env')
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('init');sub.add_parser('preflight');sub.add_parser('validate_data')
    ver=sub.add_parser('verify');ver.add_argument('--smoke',action='store_true');ver.add_argument('--smoke-timeout',type=int,default=600)
    start=sub.add_parser('start');start.add_argument('--release',required=True)
    release=sub.add_parser('release');release.add_argument('--version',required=True);release.add_argument('--output',required=True)
    release.add_argument('--uv-image',required=True);release.add_argument('--python-image',required=True);release.add_argument('--save-image',action='store_true')
    back=sub.add_parser('backup');back.add_argument('--output',required=True);back.add_argument('--collections',nargs='+',required=True)
    back.add_argument('--models',action='store_true');back.add_argument('--quiesced',action='store_true')
    rest=sub.add_parser('restore');rest.add_argument('--backup',required=True)
    args=parser.parse_args();c=config(args.env)
    if args.command=='release':build_release(args,c)
    elif args.command=='start':
        release=json.loads(Path(args.release).read_text())
        if release['backend_image']!=c['BACKEND_IMAGE']:fail('Release image/tag mismatch')
        image=json.loads(subprocess.check_output(['docker','image','inspect',c['BACKEND_IMAGE']],text=True))[0]
        if image['Id']!=release['backend_image_id']:fail('Image ID differs from tested release')
        if any(c.get(k)!=v for k,v in release['service_images'].items()):fail('Service image version differs from release')
        preflight(args,c);validate_data(args,c);compose(c,'up','-d')
    else:globals()[args.command](args,c)


if __name__=='__main__':
    try:main()
    except (RuntimeError,KeyError,ValueError,OSError,subprocess.SubprocessError,urllib.error.URLError) as exc:
        # Never print an exception containing URLs/passwords or curl arguments.
        print('ERROR:',str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__+'. Check configuration/connectivity; secrets omitted.',file=sys.stderr)
        sys.exit(1)
