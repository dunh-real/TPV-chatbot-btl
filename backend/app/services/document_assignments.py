"""Extract assignments with separate task/assignee evidence, then check coverage.

A recipient is not an assignment. A department heading can govern following
paragraphs; do not demand an imperative verb or its name in every task sentence.
"""
import json
import re

from app.agents import references
from app.services.llm import get_llm,LLMError,stable_json

EXTRACT = '''Trích nhiệm vụ thực sự được giao trong văn bản. Trả JSON, không suy luận ra ngoài nguồn.
Mỗi nhiệm vụ: department_name, department (mã danh mục hoặc rỗng), task_ref_ids
(số khối chứa việc cụ thể), assignee_ref_ids (số khối chứng minh đơn vị chịu trách nhiệm),
task_quote (nguyên văn riêng việc đó nếu một khối có nhiều việc), data_needed (chỉ nội dung nguyên văn), deadline (ghi nguyên cách viết hạn trong nguồn), source_quote (tùy chọn).
Tên đơn vị có thể ở tiêu đề mục cha, việc/hạn ở các mục con hoặc đoạn tiếp theo.
Bắt buộc task_quote chứa trọn việc VÀ hạn đi kèm; không cắt trước mốc thời gian.
Nếu một đoạn có đợt 1/đợt 2 hoặc nhiều việc với hạn riêng, trả từng nhiệm vụ riêng với đúng câu/đợt.
Giữ nguyên hạn theo tháng (ví dụ trong tháng 01/2027) và hạn tương đối.
Nếu đoạn có nhiều chủ thể, hạn gửi báo cáo chỉ gắn người được giao gửi, không gán cho cấp trên/người nhận.
Mỗi tiểu mục a,b,c,d là ứng viên riêng; không dùng một nhiệm vụ chứa nhiều tiểu mục để coi đã đọc đủ.
Không đòi lặp tên đơn vị trong mỗi câu; đọc đủ mục 1, 2, 3, 4 và mọi tiểu mục.
Trong chỉ thị/kế hoạch, yêu cầu bắt buộc, nguyên tắc phải tuân thủ và biện pháp thực hiện cũng là nghĩa vụ cần trích khi có đối tượng/phạm vi rõ; không loại chỉ vì không có chữ giao.
Tách từng việc/hạn khác nhau, không gộp làm mất việc. "Cử cán bộ", gửi danh sách,
chuẩn bị, dự họp, bảo đảm ... đều có thể là nhiệm vụ dù không có chữ "giao".
Đơn vị "Kính gửi/Nơi nhận" chỉ là ngữ cảnh; chỉ tạo nhiệm vụ khi nội dung thực sự yêu cầu họ làm việc.
Không biến nội dung đánh giá việc đã hoàn thành ở kỳ trước thành nhiệm vụ mới.
Không tự thêm việc tiếp nhận/xem xét/phê duyệt cho cấp trên. Lãnh đạo chỉ có nhiệm vụ nếu nội dung giao rõ.
Đọc tất cả khối. summary có dẫn [id]. ID trong task_ref_ids/assignee_ref_ids là số nguyên ở nhãn [id].
Trả {"summary":"...","tasks":[{"department_name":"...","department":"","task_ref_ids":[12],"assignee_ref_ids":[9],"task_quote":"...","deadline":null,"data_needed":[]}]}.
'''
VERIFY = '''Kiểm chứng phân nhiệm vụ và rà độ bao phủ dựa trên toàn bộ nguồn.
Trả JSON {"supported_ids":["t1",...],"missing_tasks":[...],"non_task_ref_ids":[...]}.
Rà từng uncovered_ref_ids: mỗi khối cần có task tương ứng hoặc nằm trong non_task_ref_ids nếu chỉ là tiêu đề/ngữ cảnh/đánh giá kết quả đã làm, KHÔNG thực sự giao việc. Các mục nội dung đánh số/đầu dòng trong phần nhiệm vụ phải được rà riêng và trích đủ, không gộp làm mất mục con. Không bỏ qua mục/tiểu mục dài hay nhiều đơn vị.
Dùng đúng candidate_id trong candidates, không dùng số nguồn thay cho mã ứng viên.
Chỉ chấp nhận đúng đơn vị, đúng việc và hạn có nguồn. Liên kết tiêu đề đơn vị với các mục con,
không đòi tên đơn vị và động từ "giao" cùng nằm trong một câu.
Loại việc tự suy từ Kính gửi/Nơi nhận, nhất là nhiệm vụ tiếp nhận/phê duyệt tự thêm cho cấp trên.
Không loại việc thực sự giao cho lãnh đạo chỉ vì chức danh. Kiểm tra mọi mục, tiểu mục, nhiệm vụ kèm hạn.
missing_tasks chỉ chứa các việc còn thiếu THỰC SỰ có trong nguồn, cùng định dạng ứng viên:
department_name, department, task_ref_ids, assignee_ref_ids, data_needed, deadline.
Không tự sinh nội dung công việc: task_ref_ids phải chỉ đúng khối nguyên văn mô tả việc đó.
'''


def _bound(raw,blocks,refs,catalog):
    if not isinstance(raw,dict):return None
    by_code={str(x['ma_phong_ban']):x['ten_phong_ban'] for x in catalog}
    by_ref={r['id']:r for r in refs}
    by_block={b.id:b.text for b in blocks}
    def ids(key):
        value=raw.get(key,[])
        if not isinstance(value,list):return []
        decoded=[]
        for i in value:
            if isinstance(i,str):
                if i.strip('[]').isdigit():i=int(i.strip('[]'))
                else:i=next((r['id'] for r in refs if r['locator']['block_id']==i),None)
            if type(i) is int and i in by_ref:decoded.append(i)
        return list(dict.fromkeys(decoded))
    task_ids=ids('task_ref_ids');owner_ids=ids('assignee_ref_ids')
    # Compatibility for a model returning a literal quote rather than IDs.
    if not task_ids and raw.get('source_quote'):
        quote=' '.join(str(raw['source_quote']).split()).casefold()
        task_ids=[r['id'] for r in refs if quote in ' '.join(by_block[r['locator']['block_id']].split()).casefold()]
    if not task_ids:return None
    code=str(raw.get('department') or '').strip()
    name=by_code.get(code) or str(raw.get('department_name') or '').strip()
    if not name:return None
    texts=[by_block[by_ref[i]['locator']['block_id']] for i in task_ids]
    if all(re.match(r'(?i)^\s*(?:kính gửi|nơi nhận)\s*:',t) for t in texts):return None
    # Unit/task relationship is reviewed against full context, not a verb/name blacklist.
    all_ids=list(dict.fromkeys(owner_ids+task_ids))
    context='\n'.join(by_block[by_ref[i]['locator']['block_id']] for i in all_ids)
    text='\n'.join(texts)
    quote=str(raw.get('task_quote') or '').strip()
    if quote:
        pieces=quote.split()
        span=re.search(r'\s+'.join(re.escape(p) for p in pieces),text,re.I)
        if span:text=text[span.start():span.end()]
    # Keep the exact deadline from a task clause, including month/relative windows.
    # A model may SELECT a literal span; it cannot invent a date or borrow a
    # reporting deadline from a different clause/assignee.
    date_pattern=r'(?:ngày\s+)?(?<![\d/])\d{1,2}(?:\s*/\s*\d{1,2}(?:\s*/\s*\d{4})?(?![\d/])|\s+tháng\s+\d{1,2}(?:\s+năm\s+\d{4})?)'
    anchored=r'(?:trước|chậm nhất(?:\s+là)?|hạn(?:\s+cuối)?(?:\s+là)?)\s*:?\s*('+date_pattern+')'
    month=r'(?:trong|trước|đến|cuối|đầu)\s+tháng\s+\d{1,2}(?:\s*/\s*\d{4}|\s+năm\s+\d{4})'
    relative=r'(?:trong vòng|trong thời hạn|chậm nhất sau|sau)\s+\d+\s+(?:ngày|giờ|tuần|tháng)(?:\s+(?:làm việc|kể từ)[^;.!?]*)?'
    def deadlines(value):
        return list(dict.fromkeys([m[1] for m in re.finditer(anchored,value,re.I)]+[m[0] for m in re.finditer(month,value,re.I)]+[m[0] for m in re.finditer(relative,value,re.I)]))
    full='\n'.join(texts)
    local_dates=deadlines(text)
    if not local_dates:
        # Extend a quoted task to its own semicolon/sentence clause, not the
        # entire paragraph containing several independent obligations.
        clauses=[c.strip() for c in re.split(r';|(?<=[.!?])\s+',full) if c.strip()]
        matching=[c for c in clauses if text.casefold() in c.casefold()]
        if len(matching)==1:
            local_dates=deadlines(matching[0])
        if not local_dates:
            proposed=str(raw.get('deadline') or '').strip()
            # Literal selection still goes through the independent task/owner
            # verification. Date-less text is not assigned an arbitrary source date.
            if proposed and proposed in full and (proposed in text or len(clauses)==1):
                local_dates=deadlines(proposed) or ([proposed] if re.fullmatch(date_pattern,proposed,re.I) else [])
        if not local_dates and len(clauses)==1:
            local_dates=deadlines(full)
    deadline='; '.join(local_dates) if local_dates else None
    if deadline and deadline not in text:text+=' Thời hạn: '+deadline+'.'
    return dict(department=code if code in by_code else '',department_name=name,in_catalog=code in by_code,
        task=text+''.join(f'[{i}]' for i in all_ids),data_needed=[str(v) for v in (raw.get('data_needed') or []) if str(v) in context],deadline=deadline,
        task_ref_ids=task_ids,assignee_ref_ids=owner_ids)


def _bound_candidates(raw,blocks,refs,catalog):
    task=_bound(raw,blocks,refs,catalog)
    if not task:return []
    ids=task['task_ref_ids']
    by_ref={r['id']:r for r in refs};by_block={b.id:b for b in blocks}
    children=[i for i in ids if re.match(r'^\s*(?:[a-zđ][.)]|[-+•])\s+',by_block[by_ref[i]['locator']['block_id']].text,re.I)]
    if len(children)<2:return [task]
    result=[]
    for ref in children:
        child={**raw,'task_ref_ids':[ref],'task_quote':'','deadline':None}
        bound=_bound(child,blocks,refs,catalog)
        if bound:result.append(bound)
    return result


def uncovered_task_refs(required,tasks,blocks):
    covered={i for task in tasks for i in task['task_ref_ids']}
    missing=set(required)-covered
    for ref in required & covered:
        source=blocks[ref-1].text
        expected=set(re.findall(r'(?i)(?:trước|chậm nhất(?:\s+là)?|hạn)\s*(?:ngày\s*)?(\d{1,2}/\d{1,2}/\d{4})(?!\d)',source))
        month=set(re.findall(r'(?i)trong\s+tháng\s+(\d{1,2}/\d{4})(?!\d)',source))
        selected=' '.join(str(task.get('deadline') or '') for task in tasks if ref in task['task_ref_ids'])
        if any(date not in selected for date in expected|month):missing.add(ref)
    return missing


def required_source_refs(blocks):
    """Source structure drives coverage, not a model's unqualified 'complete'."""
    required=set();pending_body=False;history=False;recipients=False
    for i,b in enumerate(blocks,1):
        text=b.text.strip()
        if re.match(r'(?i)^kính gửi\s*:',text):
            recipients=True;pending_body=False;continue
        if re.match(r'(?i)^nơi nhận\s*:',text):
            recipients=False;pending_body=False;continue
        listed=bool(re.match(r'^\s*(?:#+\s*)?(?:\d+[.)]|[a-zđ][.)]|[-+•])\s+',text,re.I))
        if recipients:
            if listed and len(text)<100:continue
            recipients=False;pending_body=False
        deadline=bool(re.search(r'(?i)(?:trước|chậm nhất|hạn)\s+(?:ngày\s*)?\d{1,2}(?:/|\s+tháng)',text))
        root=bool(re.match(r'^\s*(?:#+\s*)?(?:\d+|[IVX]+)[.)]\s+',text,re.I))
        if root:
            history=bool(re.search(r'(?i)đánh giá|kết quả|tình hình|thực trạng',text[:100])) and not bool(re.search(r'(?i)nhiệm vụ|phương hướng|yêu cầu',text[:100]))
            pending_body=len(text)<=80 and not history
        if not history and ((listed and len(text)>45) or deadline):required.add(i)
        if not history and not listed and pending_body and b.kind!='table' and len(text)>60:
            required.add(i);pending_body=False
    return required



def _assembled(raw,accepted,refs,complete):
    tasks=[];seen=set()
    for task in accepted:
        key=(task['department_name'].casefold(),task['task'],task['deadline'])
        if key in seen:continue
        seen.add(key)
        tasks.append({k:v for k,v in task.items() if k not in {'task_ref_ids','assignee_ref_ids'}})
    summary=str(raw.get('summary') or '').strip()
    texts,used=references.renumber([summary]+[t['task'] for t in tasks],refs)
    for task,text in zip(tasks,texts[1:]):
        task['task']=text;ids={int(i) for i in references.MARKER_RE.findall(text)}
        task['refs']=[r for r in used if r['id'] in ids]
    return dict(summary=texts[0],summary_refs=[r for r in used if r['id'] in {int(i) for i in references.MARKER_RE.findall(texts[0])}],all_refs=used,tasks=tasks,
        task_extraction_complete=complete,task_warnings=[] if complete else ['Cần đối chiếu lại độ đầy đủ của nhiệm vụ với văn bản gốc.'])


async def extract(structure,catalog,*,llm=None):
    client=llm or get_llm()
    blocks=[b for b in structure.blocks if not b.is_empty]
    if sum(len(b.text) for b in blocks)>60000 or len(blocks)>999:
        return dict(summary='',tasks=[],error='Văn bản vượt giới hạn phân nhiệm vụ; cần chia theo mục.',task_extraction_complete=False,task_warnings=['Chưa đọc hết nguồn; không coi danh sách nhiệm vụ là đầy đủ.'])
    refs=references.from_blocks(blocks)
    payload=dict(document='\n'.join('['+str(i)+'] '+b.text for i,b in enumerate(blocks,1)),departments=catalog)
    raw={};accepted=[]
    try:
        raw=await stable_json(client,[dict(role='system',content=EXTRACT),dict(role='user',content=json.dumps(payload,ensure_ascii=False))],temperature=0,max_tokens=5000,thinking=False)
        candidates=[]
        for item in raw.get('tasks') or []:
            candidates.extend(_bound_candidates(item,blocks,refs,catalog))
        accepted=[];complete=False;required=required_source_refs(blocks);non_tasks=set()
        for round_no in range(2):
            covered={i for t in candidates for i in t['task_ref_ids']}
            result=await stable_json(client,[dict(role='system',content=VERIFY),dict(role='user',content=json.dumps({**payload,'candidates':[{**t,'candidate_id':'t'+str(i+1)} for i,t in enumerate(candidates)],'uncovered_ref_ids':sorted(required-covered)},ensure_ascii=False))],temperature=0,max_tokens=4000,thinking=False)
            if 'supported_ids' in result:
                supported_ids=result['supported_ids']
                if not isinstance(supported_ids,list):raise ValueError('Kiểm chứng phân nhiệm vụ thiếu kết quả')
                ids_ok=all(isinstance(i,str) and i in {'t'+str(n+1) for n in range(len(candidates))} for i in supported_ids)
                supported=[i for i in range(len(candidates)) if 't'+str(i+1) in supported_ids]
            else:
                supported=result.get('supported_indices')
                if not isinstance(supported,list):raise ValueError('Kiểm chứng phân nhiệm vụ thiếu kết quả')
                ids_ok=all(type(i) is int and 0<=i<len(candidates) for i in supported)
                supported=[i for i in supported if type(i) is int and 0<=i<len(candidates)]
            accepted=[task for i,task in enumerate(candidates) if i in supported]
            non_tasks.update(i for i in result.get('non_task_ref_ids',[]) if type(i) is int and 1<=i<=len(blocks))
            missing=[]
            for item in result.get('missing_tasks') or []:
                missing.extend(_bound_candidates(item,blocks,refs,catalog))
            covered={i for t in accepted for i in t['task_ref_ids']}
            unresolved=uncovered_task_refs(required,accepted,blocks)
            if not missing and not unresolved:
                complete=not result.get('missing_tasks') and ids_ok;break
            if unresolved and not missing and round_no==0 and 'supported_ids' in result:
                repair=await stable_json(client,[dict(role='system',content=EXTRACT+'\nChỉ trích thêm công việc ở focus_ref_ids hoặc đánh dấu non_task_ref_ids nếu thật sự không giao việc; không lặp các ứng viên đã giữ.'),dict(role='user',content=json.dumps({**payload,'focus_ref_ids':sorted(unresolved)},ensure_ascii=False))],temperature=0,max_tokens=4000,thinking=False)
                non_tasks.update(i for i in repair.get('non_task_ref_ids',[]) if type(i) is int and 1<=i<=len(blocks))
                for item in repair.get('tasks') or []:
                    missing.extend(_bound_candidates(item,blocks,refs,catalog))
            candidates=accepted+missing
        # Review a missed child item on its own. A broad review can mistake a
        # specific obligation for a duplicate of a general parent instruction.
        covered={i for t in accepted for i in t['task_ref_ids']}
        for ref in sorted(uncovered_task_refs(required,accepted,blocks))[:8]:
            focused=await stable_json(client,[dict(role='system',content=EXTRACT+'\nChỉ trích công việc trong đúng focus_ref_id. Đọc mục cha để xác định đơn vị; không thay bằng nhiệm vụ chung ở khối khác.'),dict(role='user',content=json.dumps({**payload,'focus_ref_id':ref},ensure_ascii=False))],temperature=0,max_tokens=2000,thinking=False)
            for item in focused.get('tasks') or []:
                candidate=_bound(item,blocks,refs,catalog)
                if not candidate or ref not in candidate['task_ref_ids']:continue
                checked=await stable_json(client,[dict(role='system',content='Kiểm chứng riêng ứng viên nhiệm vụ với nguồn: đúng nội dung nguyên văn, đúng đơn vị theo mục cha và đúng hạn. Không loại vì trùng ý chung khi ứng viên nêu chi tiết mục con. Không tự thêm nhiệm vụ từ Kính gửi/Nơi nhận. Chỉ trả JSON {"supported":true hoặc false}.'),dict(role='user',content=json.dumps({**payload,'candidate':candidate,'focus_ref_id':ref},ensure_ascii=False))],temperature=0,max_tokens=500,thinking=False)
                if checked.get('supported') is True:accepted.append(candidate)
        covered={i for t in accepted for i in t['task_ref_ids']}
        complete=bool(accepted) and not uncovered_task_refs(required,accepted,blocks) if required else complete
        return _assembled(raw,accepted,refs,complete)
    except (LLMError,ValueError,TypeError,KeyError,StopAsyncIteration):
        if accepted:return _assembled(raw,accepted,refs,False)
        return dict(summary='',tasks=[],error='Chưa hoàn tất phân nhiệm vụ; vui lòng thử lại. Không coi kết quả rỗng là văn bản không có nhiệm vụ.',task_extraction_complete=False,task_warnings=['Phân nhiệm vụ chưa hoàn tất.'])
