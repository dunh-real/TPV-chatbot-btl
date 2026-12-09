import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import sys
import tarfile
from types import SimpleNamespace

import pytest

SCRIPTS=Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0,str(SCRIPTS))
import tpv
import import_legacy


def test_archive_traversal_and_links_are_rejected(tmp_path):
    for name,kind in [('../secret',tarfile.REGTYPE),('/absolute',tarfile.REGTYPE),('link',tarfile.SYMTYPE)]:
        archive=tmp_path/'unsafe.tar'
        with tarfile.open(archive,'w') as tar:
            item=tarfile.TarInfo(name);item.type=kind;item.linkname='/etc/passwd';tar.addfile(item)
        with pytest.raises(RuntimeError):tpv.safe_extract(archive,tmp_path/'output')


def test_checksum_tampering_fails_before_restore(tmp_path):
    archive=tmp_path/'ai-data.tar';archive.write_bytes(b'correct')
    manifest={'format':1,'quiesced':True,'files':{'ai-data.tar':{'size':7,'sha256':tpv.digest(archive)}}}
    (tmp_path/'backup.json').write_text(json.dumps(manifest))
    assert tpv.verify_bundle(tmp_path)==manifest
    archive.write_bytes(b'tampered')
    with pytest.raises(RuntimeError):tpv.verify_bundle(tmp_path)


def test_model_symlinks_portable_and_escape_rejected(tmp_path):
    model=tmp_path/'models';(model/'blobs').mkdir(parents=True);(model/'snapshots').mkdir()
    (model/'blobs/weights').write_bytes(b'weights')
    (model/'snapshots/model').symlink_to('../blobs/weights')
    assert len(tpv.model_inventory(model))==2
    (model/'snapshots/escape').symlink_to('/etc/passwd')
    with pytest.raises(RuntimeError):tpv.model_inventory(model)


@pytest.mark.parametrize('image',['image','image:latest','REPLACE','registry:5000/image'])
def test_unpinned_images_rejected(image):
    with pytest.raises(RuntimeError):tpv.pinned(image)


def test_backup_restore_sqlite_files_models_and_qdrant_protocol(tmp_path,monkeypatch):
    root=tmp_path/'source';(root/'data/uploads').mkdir(parents=True)
    (root/'data/uploads/input.txt').write_text('source')
    with sqlite3.connect(root/'data/jobs.sqlite3') as db:
        db.execute('CREATE TABLE job(id INTEGER, value TEXT)');db.execute("INSERT INTO job VALUES(1,'fixture')")
    (root/'models/huggingface').mkdir(parents=True);(root/'models/huggingface/model.bin').write_bytes(b'model')
    original={'params':{'vectors':{'dense':{'size':2,'distance':'Cosine'}}}}
    destination={};mode=['source']
    def api(c,path,method='GET',body=None,**kw):
        if path=='/':return {'version':'fixture-1'}
        if path=='/collections':return {'result':{'collections':[{'name':k} for k in destination]}}
        if path.endswith('/snapshots'):return {'result':{'name':'fixture.snapshot'}}
        if path.endswith('/points/count'):return {'result':{'count':2}}
        return {'result':{'config':original,'points_count':2}}
    monkeypatch.setattr(tpv,'api',api)
    monkeypatch.setattr(tpv,'compose',lambda *a,**kw:SimpleNamespace(stdout=''))
    monkeypatch.setattr(tpv,'download',lambda c,p,target:Path(target).write_bytes(b'QDRANT-SNAPSHOT'))
    monkeypatch.setattr(tpv,'upload_snapshot',lambda c,n,p:destination.update({n:Path(p).read_bytes()}))
    out=tmp_path/'backup'
    tpv.backup(SimpleNamespace(quiesced=True,output=str(out),collections=['law'],models=True),{'TPV_ROOT':str(root)})
    target=tmp_path/'target';(target/'data').mkdir(parents=True);(target/'models').mkdir()
    tpv.restore(SimpleNamespace(backup=str(out)),{'TPV_ROOT':str(target)})
    assert destination['law']==b'QDRANT-SNAPSHOT'
    assert (target/'data/uploads/input.txt').read_text()=='source'
    assert (target/'models/huggingface/model.bin').read_bytes()==b'model'
    with sqlite3.connect(target/'data/jobs.sqlite3') as db:assert db.execute('SELECT value FROM job').fetchone()[0]=='fixture'
    with pytest.raises(RuntimeError):tpv.restore(SimpleNamespace(backup=str(out)),{'TPV_ROOT':str(target)})


def test_legacy_import_remaps_only_known_paths_and_fences_processing(tmp_path):
    source=tmp_path/'legacy';source.mkdir();target=tmp_path/'new'
    with sqlite3.connect(source/'be_tasks.sqlite3') as db:
        db.execute('CREATE TABLE jobs(id INTEGER,parameters TEXT,context TEXT,kind TEXT,origin TEXT,digest TEXT,status TEXT,stage TEXT,error_code TEXT,token TEXT,lease REAL)')
        db.execute('INSERT INTO jobs VALUES(1,?,?,?,?,?,?,?,?,?,?)',(
            json.dumps({'file_id':'/old/data/uploads/a.txt','request':'keep /old/data text'}),json.dumps({'user_id':11,'request_id':'r'}),
            'Aggregate','queued','old','Processing','running',None,'token',100))
    import_legacy.import_data(source,target,[('/old/data','/srv/backend/data')])
    with sqlite3.connect(target/'be_tasks.sqlite3') as db:
        parameters,status,token=db.execute('SELECT parameters,status,token FROM jobs').fetchone()
        assert json.loads(parameters)['file_id']=='/srv/backend/data/uploads/a.txt'
        assert json.loads(parameters)['request']=='keep /old/data text'
        assert status=='Failed' and token is None
    with pytest.raises(RuntimeError):import_legacy.import_data(source,target,[])


def test_real_qdrant_backup_restore(tmp_path,monkeypatch):
    import os
    source_url=os.environ.get('DEPLOY_TEST_QDRANT_SOURCE')
    target_url=os.environ.get('DEPLOY_TEST_QDRANT_TARGET')
    if not source_url or not target_url:pytest.skip('Two disposable Qdrant instances required')
    from urllib.parse import urlsplit
    if any(urlsplit(u).hostname not in {'127.0.0.1','localhost'} for u in (source_url,target_url)):
        pytest.fail('Disposable loopback Qdrant only')
    import uuid
    name='deploy_rehearsal_'+uuid.uuid4().hex
    source=tmp_path/'source';target=tmp_path/'target'
    (source/'data/uploads').mkdir(parents=True);(source/'data/uploads/a.txt').write_text('fixture')
    (source/'models/huggingface').mkdir(parents=True);(source/'models/huggingface/model.bin').write_bytes(b'fixture model')
    (target/'data').mkdir(parents=True);(target/'models').mkdir()
    sc={'TPV_ROOT':str(source),'QDRANT_URL':source_url}
    tc={'TPV_ROOT':str(target),'QDRANT_URL':target_url}
    # Standalone test containers have no backend writers to stop.
    monkeypatch.setattr(tpv,'compose',lambda *a,**kw:SimpleNamespace(stdout=''))
    try:
        tpv.api(sc,'/collections/'+name,'PUT',{'vectors':{'dense':{'size':2,'distance':'Cosine'}}})
        tpv.api(sc,'/collections/'+name+'/points?wait=true','PUT',{'points':[
            {'id':1,'vector':{'dense':[1.,0.]},'payload':{'doc_id':'fixture','text':'data'}}]})
        out=tmp_path/'backup'
        tpv.backup(SimpleNamespace(quiesced=True,output=str(out),collections=[name],models=True),sc)
        tpv.restore(SimpleNamespace(backup=str(out)),tc)
        count=tpv.api(tc,'/collections/'+name+'/points/count','POST',{'exact':True})['result']['count']
        assert count==1
        assert (target/'data/uploads/a.txt').read_text()=='fixture'
        assert (target/'models/huggingface/model.bin').read_bytes()==b'fixture model'
    finally:
        for c in (sc,tc):
            try:tpv.api(c,'/collections/'+name,'DELETE')
            except Exception:pass


def test_model_inventory_excludes_hf_credentials(tmp_path):
    (tmp_path/'weights').write_bytes(b'weights');(tmp_path/'token').write_text('private-token')
    (tmp_path/'stored_tokens').write_text('private-token')
    assert [i['path'] for i in tpv.model_inventory(tmp_path)]==['weights']


def test_migration_updates_upload_ownership_sidecar(tmp_path):
    source=tmp_path/'native';(source/'uploads/.owners').mkdir(parents=True)
    file=source/'uploads/source.txt';file.write_text('source')
    old_hash=__import__('hashlib').sha256(str(file).encode()).hexdigest()
    (source/'uploads/.owners'/(old_hash+'.json')).write_text('{"tenant_id":2,"user_id":"11"}')
    target=tmp_path/'target'
    import_legacy.import_data(source,target,[(str(source),'/srv/backend/data')])
    new_hash=__import__('hashlib').sha256(b'/srv/backend/data/uploads/source.txt').hexdigest()
    assert (target/'uploads/.owners'/(new_hash+'.json')).is_file()
    assert not (target/'uploads/.owners'/(old_hash+'.json')).exists()


def test_validate_data_rejects_old_paths(tmp_path):
    (tmp_path/'data').mkdir()
    with sqlite3.connect(tmp_path/'data/be_tasks.sqlite3') as db:
        db.execute('CREATE TABLE jobs(parameters TEXT)')
        db.execute('INSERT INTO jobs VALUES(?)',(json.dumps({'_source_path':'/home/abc/old/input.txt'}),))
    with pytest.raises(RuntimeError):tpv.validate_data(None,{'TPV_ROOT':str(tmp_path)})


@pytest.mark.parametrize('buckets,be_key,error',[
    ('btl-ai','configured','BE_MINIO_BUCKETS'),
    ('["btl-ai"]','REPLACE','BE_MINIO_ACCESS_KEY'),
    ('"btl-ai"','configured','BE_MINIO_BUCKETS'),
])
def test_preflight_rejects_invalid_be_storage_before_start(tmp_path,buckets,be_key,error):
    root=tmp_path/'root';config=root/'config';config.mkdir(parents=True)
    deploy_env=config/'deploy.env';deploy_env.write_text('')
    qdrant=config/'qdrant.env';qdrant.write_text('')
    backend=config/'backend.env';backend.write_text(
        'PUBLIC_ACCESS_TOKEN=test\nADMIN_API_KEY=test-admin\n'
        'ERP_DATABASE_URL=postgresql+psycopg://reader@db/database\n'
        'MINIO_ACCESS_KEY=configured\nMINIO_SECRET_KEY=configured\n'
        'BE_MINIO_ENDPOINT=minio.internal\nBE_MINIO_SECRET_KEY=configured\n'
        'BE_MINIO_ACCESS_KEY='+be_key+'\nBE_MINIO_BUCKETS='+buckets+'\n')
    for path in [deploy_env,qdrant,backend]:path.chmod(0o600)
    settings={'TPV_ROOT':str(root),'COMPOSE_PROFILES':'cpu',
        'BACKEND_IMAGE':'backend:test','QDRANT_IMAGE':'qdrant:test',
        'REDIS_IMAGE':'redis:test','VLLM_IMAGE':'vllm:test'}
    with pytest.raises(RuntimeError,match=error):
        tpv.preflight(SimpleNamespace(env=str(deploy_env)),settings)
