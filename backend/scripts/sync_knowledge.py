"""Bootstrap/reconcile BE manifest. Dry-run by default; never writes BE DB or MinIO.

Run from backend: python -m scripts.sync_knowledge --tenant 2 --user 11 [--apply]
--after supports checkpoints; reconciliation is prohibited for a partial scan.
"""
import argparse
import asyncio
import json
import uuid

from app.core.config import get_settings
from app.core.request_context import RequestContext
from app.schemas.knowledge import KnowledgeDelete
from app.services.knowledge_db import find_access, manifest_page, event_from_row, is_eligible
from app.services.knowledge_state import KnowledgeState
from app.services.knowledge_sync import validate_source


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tenant',type=int,required=True)
    parser.add_argument('--user',type=int,required=True)
    parser.add_argument('--after',type=int,default=0)
    parser.add_argument('--page-size',type=int,default=100)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--revision',type=int,help='Revision do BE phối hợp cấp cho đợt bootstrap/đối soát')
    parser.add_argument('--reconcile',action='store_true')
    parser.add_argument('--gc',action='store_true',help='Dọn chunk chưa công bố/cũ, cần --apply')
    args=parser.parse_args()
    if not get_settings().knowledge_sync_enabled or args.tenant<0 or args.user<=0 or not 1<=args.page_size<=500:
        parser.error('Cần bật knowledge_sync và truyền tenant/user/page-size hợp lệ')
    if args.apply and (args.revision is None or args.revision<=0):
        parser.error('--apply cần --revision do BE cấp; không tự tăng sequence sự kiện của BE')
    if args.reconcile and args.after:
        parser.error('Đối soát gỡ chỉ mục cần quét đầy đủ từ --after 0')
    access=find_access(args.user,args.tenant)
    if access is None or not access.has('Ai.ReportSummary.Create'):
        parser.error('Tài khoản chưa có quyền chức năng đồng bộ kho')
    state=KnowledgeState()
    context=RequestContext(user_id=args.user,tenant_id=args.tenant)
    run_id=uuid.uuid4().hex
    after=args.after
    count=0
    while True:
        rows=manifest_page(args.tenant,after,args.page_size)
        if not rows:break
        for row in rows:
            doc=f"sql:{row['Id']}"
            current=state.current({'tenant':args.tenant,'doc':doc})
            revision=args.revision or (current['revision'] if current else 0)+1
            event=event_from_row(row,args.tenant,args.user,f'bootstrap:{run_id}:{doc}',revision)
            validate_source(event)
            if args.apply:state.enqueue('upsert',event,context)
            count+=1
            after=row['Id']
        print(json.dumps({'eligible':count,'checkpoint':after,'applied':args.apply}))
    if args.reconcile:
        with state.connect() as db:
            indexed=[dict(r) for r in db.execute("SELECT * FROM documents WHERE tenant=? AND desired='upsert'",(args.tenant,))]
        for row in indexed:
            if not is_eligible(args.tenant,int(row['doc'][4:])):
                print(json.dumps({'remove':row['doc'],'applied':args.apply}))
                if args.apply:
                    state.enqueue('delete',KnowledgeDelete(doc_id=row['doc'],event_id=f'reconcile:{run_id}:{row["doc"]}',
                        revision=args.revision,reason='Removed'),context)
    if args.gc:
        if not args.apply:
            print(json.dumps({'gc':'dry-run; thêm --apply để dọn thế hệ không còn active'}))
        else:
            from app.services.knowledge_sync import collect_orphans, knowledge_store
            async def cleanup():
                store=knowledge_store()
                try:return await collect_orphans(state,store,args.tenant)
                finally:await store.close()
            print(json.dumps({'gc_documents':asyncio.run(cleanup())}))
    print(json.dumps({'complete':True,'eligible':count,'checkpoint':after,'applied':args.apply}))


if __name__=='__main__':main()
