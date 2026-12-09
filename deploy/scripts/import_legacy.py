#!/usr/bin/env python3
"""Copy quiesced native-deployment data into fixed Compose paths. No BE DB writes."""
import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).parent))
from tpv import fail, has_files

PREFIX='/srv/backend/data'


def remap(value,mappings):
    if isinstance(value,str):
        for old,new in mappings:
            if value==old or value.startswith(old+'/'):return new+value[len(old):]
        return value
    if isinstance(value,list):return [remap(v,mappings) for v in value]
    if isinstance(value,dict):return {k:remap(v,mappings) for k,v in value.items()}
    return value


def import_data(source,target,mappings):
    source=Path(source).resolve();target=Path(target).resolve()
    if source==target or target.is_relative_to(source) or source.is_relative_to(target):fail('Use separate source and target directories')
    if has_files(target):fail('Target data directory must be empty')
    if not source.is_dir():fail('Source data directory missing')
    target.mkdir(parents=True,exist_ok=True)
    for path in source.rglob('*'):
        if path.is_symlink():fail('Legacy data symlinks unsupported; resolve explicitly first')
    shutil.copytree(source,target,dirs_exist_ok=True)
    # Ownership keys are hashes of absolute upload paths; filenames alone cannot migrate them.
    import hashlib
    for uploaded in source.rglob('*'):
        if not uploaded.is_file() or '.owners' in uploaded.parts:continue
        old=str(uploaded.resolve());new=remap(old,mappings)
        if old==new:continue
        owner=uploaded.parent/'.owners'/(hashlib.sha256(old.encode()).hexdigest()+'.json')
        if owner.is_file():
            destination=target/owner.relative_to(source)
            mapped_owner=destination.with_name(hashlib.sha256(new.encode()).hexdigest()+'.json')
            shutil.copyfile(owner,mapped_owner);mapped_owner.chmod(0o600)
            destination.unlink(missing_ok=True)
    for path in target.rglob('*'):
        if not path.is_file() or path.name.endswith(('-wal','-shm')):continue
        with path.open('rb') as stream:sqlite=stream.read(16)==b'SQLite format 3\x00'
        if not sqlite:continue
        # Rebuild copied SQLite from the source backup API, so active WAL is included.
        origin=source/path.relative_to(target)
        temporary=path.with_name(path.name+'.migrate')
        with sqlite3.connect(origin) as src,sqlite3.connect(temporary) as dst:src.backup(dst)
        path.unlink();temporary.replace(path)
        Path(str(path)+'-wal').unlink(missing_ok=True);Path(str(path)+'-shm').unlink(missing_ok=True)
        with sqlite3.connect(path) as db:
            tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'jobs' not in tables:continue
            columns={row[1] for row in db.execute('PRAGMA table_info(jobs)')}
            # Only rewrite known Module F JSON fields, never arbitrary conversation/source text.
            if {'id','parameters','context','origin','digest','kind'} <= columns:
                import hashlib
                rows=db.execute('SELECT id,parameters,context,kind FROM jobs').fetchall()
                for key,raw,context,kind in rows:
                    parameters=json.loads(raw)
                    for field in ('file_id','file_path','_source_path'):
                        if field in parameters:parameters[field]=remap(parameters[field],mappings)
                    ctx=json.loads(context);ctx.pop('request_id',None)
                    dumps=lambda v:json.dumps(v,ensure_ascii=False,sort_keys=True,default=str)
                    digest=hashlib.sha256(dumps([kind,parameters,ctx]).encode()).hexdigest()
                    db.execute('UPDATE jobs SET parameters=?,digest=? WHERE id=?',(dumps(parameters),digest,key))
                # A native worker cannot keep a lease after migration.
                db.execute("UPDATE jobs SET status='Failed',stage='failed',error_code='MIGRATED_INTERRUPTED',token=NULL,lease=NULL WHERE status='Processing'")
            if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':fail('Migrated SQLite integrity check failed')
    print('Legacy copy created. Review mapped paths; verify uploads ownership sidecars before starting.')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source-data',required=True);p.add_argument('--target-data',required=True)
    p.add_argument('--map',action='append',default=[],metavar='OLD_ABSOLUTE=NEW_CONTAINER_ABSOLUTE')
    p.add_argument('--quiesced',action='store_true')
    a=p.parse_args()
    if not a.quiesced:fail('Stop every native backend/worker before importing data')
    pairs=[]
    for item in a.map:
        old,new=item.split('=',1)
        if not old.startswith('/') or not (new==PREFIX or new.startswith(PREFIX+'/')):fail('Mapping must stay inside fixed container data root')
        pairs.append((old.rstrip('/'),new.rstrip('/')))
    pairs.sort(key=lambda v:len(v[0]),reverse=True)
    import_data(a.source_data,a.target_data,pairs)


if __name__=='__main__':
    try:main()
    except Exception as e:
        print('Import failed:',str(e) if isinstance(e,RuntimeError) else type(e).__name__,file=sys.stderr)
        sys.exit(1)
