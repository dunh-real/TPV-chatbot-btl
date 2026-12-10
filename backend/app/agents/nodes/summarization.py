"""Tóm tắt toàn bộ tài liệu theo lô, giữ nguồn gốc qua bước tổng hợp."""
import asyncio
import json
import re
from pathlib import Path

from app.agents import references
from app.agents.nodes.document import parse_node
from app.agents.prompts import SUMMARY_SYSTEM
from app.documents.verify import check_numbers, collect_known_numbers
from app.schemas.summaries import SummaryContent
from app.services.llm import get_llm, LLMOutputLimitError

MAX_CHARS = 120000
BATCH_CHARS = 6000
BATCH_UNITS = 40
BATCH_ESTIMATED_TOKENS = 6000
LENGTHS = {"short": (100, 150), "medium": (250, 350), "long": (500, 700)}
MARKER = re.compile(r"\[(\d+)\]")


def estimated_tokens(text):
    # Conservative bound for Vietnamese and JSON/source labels; no tokenizer load.
    return (len(text.encode("utf-8")) + 1) // 2 + 32


def source_batches(blocks):
    """Không cắt bỏ phần cuối; khối quá dài được chia nhưng giữ block_id và page."""
    blocks = [b for b in blocks if not b.is_empty]
    if not blocks:
        raise ValueError("Tài liệu không có nội dung đọc được; hãy kiểm tra file hoặc OCR")
    total = sum(len(b.text) for b in blocks)
    if total > MAX_CHARS:
        raise ValueError(f"Tài liệu vượt {MAX_CHARS} ký tự; hãy chọn phạm vi cần tóm tắt")
    batches, batch, size, tokens = [], [], 0, 0
    for block in blocks:
        offset = 0
        while offset < len(block.text):
            end = min(offset + BATCH_CHARS, len(block.text))
            while estimated_tokens(block.text[offset:end]) > BATCH_ESTIMATED_TOKENS:
                end = offset + max(1, (end - offset) // 2)
            text = block.text[offset:end]
            cost = estimated_tokens(text)
            if batch and (size + len(text) > BATCH_CHARS or
                          len(batch) >= BATCH_UNITS or tokens + cost > BATCH_ESTIMATED_TOKENS):
                batches.append(batch); batch, size, tokens = [], 0, 0
            batch.append(dict(text=text, block_id=block.id, page=block.page, char_start=offset))
            size += len(text)
            tokens += cost
            offset = end
    if batch:
        batches.append(batch)
    index = 0
    for batch in batches:
        for item in batch:
            index += 1; item["id"] = index
    return batches, total


async def generate(content, sources, length, structure, focus):
    low, high = LENGTHS[length]
    # Chỉ đưa một mã trích dẫn; block_id như P19 dễ bị model nhầm với id=20.
    if content and "id" in content[0]:
        content = [{"id": item["id"], "text": item["text"]} for item in content]
    messages = [{"role": "system", "content": SUMMARY_SYSTEM +
        " Chỉ trả object sections, không lặp một mục cho mỗi nguồn. Gộp các nguồn liên quan thành ý chính. "
        "Tổng số từ là cho TOÀN BỘ JSON, không phải từng mục. " +
        f"Tối đa {3 if length == 'short' else 5 if length == 'medium' else 8} mục."}, {"role": "user", "content":
        f"Mục tiêu {low}-{high} từ; cấu trúc {structure}; trọng tâm: {focus or 'các ý chính toàn văn'}.\n"
        "Nguồn (hoặc bản tóm lược từng phần đã dẫn nguồn gốc):\n" + json.dumps(content, ensure_ascii=False)}]
    for attempt in range(3):
        try:
            raw = await get_llm().chat_json(messages, temperature=0, max_tokens=4000 if length=="long" else 2500,
                                           thinking=False)
        except LLMOutputLimitError:
            if attempt == 2:
                raise
            # Do not feed truncated JSON back or accept a partial answer.
            messages = messages[:2] + [{"role":"user","content":
                "Lần trước hết token. Viết gọn toàn bộ kết quả, tối đa 3 mục; "
                "gộp ý liên quan, giữ trích dẫn và số liệu, chỉ xuất JSON hoàn chỉnh. "
                "Không liệt kê mọi khối nguồn hoặc chép toàn văn."}]
            continue
        try:
            result = SummaryContent.model_validate(raw)
            for section in result.sections:
                # Model có thể gom [12, 13]; chuẩn hóa trước khi kiểm tra số liệu.
                for field in ("heading", "text"):
                    setattr(section, field, re.sub(r"\[(\d+(?:\s*[,;]\s*\d+)+)\]",
                        lambda m: "".join(f"[{n}]" for n in re.findall(r"\d+", m[1])), getattr(section, field)))
                if not MARKER.sub("",section.text).strip(" -.*"):
                    raise ValueError("Bản tóm tắt không có nội dung")
                cited = {int(n) for n in MARKER.findall(section.text)}
                if not cited or not cited <= sources.keys():
                    raise ValueError("Mỗi mục cần trích dẫn nguồn có thật trong đầu vào")
                if any(not MARKER.search(p) for p in section.text.splitlines() if p.strip()):
                    raise ValueError("Mỗi đoạn/ý phải có trích dẫn riêng")
                if not {int(n) for n in MARKER.findall(section.heading)} <= cited:
                    raise ValueError("Nguồn trong tiêu đề phải khớp nguồn của mục")
                if structure=="sections" and not section.heading.strip():
                    raise ValueError("Cấu trúc chia mục cần tiêu đề cho mỗi mục")
                original = "\n".join(sources[i]["text"] for i in cited)
                heading = re.sub(r"^\s*\d{1,2}[.)]\s+", "", section.heading)
                checked = MARKER.sub("", heading + " " + section.text)
                checked = re.sub(r"\bBước\s+\d+\s*[:,.)]?", "Bước ", checked, flags=re.I)
                missing = check_numbers(checked, collect_known_numbers(original)).unverified
                if missing:
                    candidates = [dict(id=i, text=source["text"]) for i, source in sources.items()
                        if not check_numbers(" ".join(missing), collect_known_numbers(source["text"])).unverified]
                    terms = set(re.findall(r"\w+", checked.lower()))
                    candidates.sort(key=lambda source: len(terms & set(re.findall(r"\w+", source["text"].lower()))),
                                    reverse=True)
                    candidates = candidates[:4]
                    raise ValueError("Số/mã không khớp nguồn được dẫn: " + ", ".join(missing)
                        + f". Câu/mục cần sửa: {section.text}. Nguồn đang dẫn: {sorted(cited)}. "
                        "Đối chiếu các đoạn dưới đây và dẫn đúng id chứng minh từng số cùng ý nghĩa; "
                        "không tự gắn nguồn chỉ vì trùng số. Nếu không có bằng chứng, bỏ phát biểu đó. "
                        "Các đoạn ứng viên (không phải xác nhận): " + json.dumps(candidates, ensure_ascii=False))
            return result.sections
        except ValueError as exc:
            if attempt == 2:
                raise ValueError("Không tạo được bản tóm tắt có nguồn hợp lệ: " + str(exc)) from exc
            messages.extend([{"role":"assistant", "content":json.dumps(raw,ensure_ascii=False)},
                             {"role":"user", "content":f"Sửa JSON, giữ nguyên nguồn gốc. Lỗi: {exc}"}])


async def map_batch(batch, length, structure, focus, *, depth=0):
    """Bounded subdivision on exhausted output, retaining every original source ID."""
    try:
        return await generate(batch, {i["id"]: i for i in batch}, length, structure, focus)
    except (LLMOutputLimitError, ValueError):
        if len(batch) < 2 or depth >= 2:
            raise
        middle = len(batch) // 2
        left = await map_batch(batch[:middle], length, structure, focus, depth=depth+1)
        right = await map_batch(batch[middle:], length, structure, focus, depth=depth+1)
        return left + right


async def summarize(file_path, file_name, length, structure, focus):
    if Path(file_path).stat().st_size > 20 * 1024**2:
        raise ValueError("File vượt giới hạn 20 MB")
    state = await parse_node({"file_path":file_path, "file_name":file_name, "trace":{}})
    if state.get("error"):
        raise ValueError(state["error"])
    batches, total = source_batches(state["structure"].blocks)
    sources = {i["id"]:i for batch in batches for i in batch}
    if len(batches)==1:
        sections = await map_batch(batches[0],length,structure,focus)
    else:
        # Two independent MAP calls at most; preserve input order and cancel all
        # siblings on failure rather than leaving model requests running.
        semaphore = asyncio.Semaphore(2)
        async def run_batch(batch):
            async with semaphore:
                return await map_batch(batch,"short","sections",focus)
        try:
            async with asyncio.TaskGroup() as group:
                jobs = [group.create_task(run_batch(batch)) for batch in batches]
        except ExceptionGroup as exc:
            # All children use the same summarizer. Preserve the original typed
            # failure for the API/delivery layer after siblings have been cancelled.
            raise exc.exceptions[0] from exc
        mapped = [section for job in jobs for section in job.result()]
        used = {int(n) for section in mapped for n in MARKER.findall(section.text)}
        sections = await generate([s.model_dump() for s in mapped],{i:sources[i] for i in used},
                                  length,structure,focus)
    texts = [s.text for s in sections]
    used = list(dict.fromkeys(int(n) for text in texts for n in MARKER.findall(text)))
    ids = {old:new for new,old in enumerate(used,1)}
    for section in sections:
        section.text = MARKER.sub(lambda m:f"[{ids[int(m[1])]}]",section.text)
        section.heading = MARKER.sub(lambda m:f"[{ids[int(m[1])]}]",section.heading)
    refs = [dict(references.make("block",sources[i]["block_id"],sources[i]["text"],
                {k:sources[i][k] for k in ("block_id","page","char_start")}),id=ids[i]) for i in used]
    if structure=="sections":
        summary = "\n\n".join((f"### {s.heading}\n" if s.heading else "") + s.text for s in sections)
    else:
        summary = ("\n" if structure=="bullets" else "\n\n").join(
            ("- " if structure=="bullets" else "") + s.text for s in sections)
    words = len(MARKER.sub("", " ".join(s.text for s in sections)).split())
    low,high = LENGTHS[length]
    return dict(summary=summary,sections=[s.model_dump() for s in sections],summary_refs=refs,all_refs=refs,
        length=length,structure=structure,word_count=words,
        coverage=dict(complete=True,batches=len(batches),source_chars=total),
        warnings=[] if low<=words<=high else [f"Bản tóm tắt có {words} từ; mục tiêu {low}-{high} từ."],error="")
