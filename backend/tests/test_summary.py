"""UC31: API độc lập, độ dài/cấu trúc, bao phủ nguồn và tương thích UC37."""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from app.agents.nodes import summarization as node
from app.agents.quyen import ThieuQuyen
from app.api import documents
from app.core.config import get_settings
from app.core.context import use_principal
from app.documents.parser import Block
from app.services import task_queue
from test_uc37 import environment, seed


class LLM:
    def __init__(self): self.calls=[]
    async def chat_json(self,messages,**kwargs):
        content=json.loads(messages[1]['content'].split('\n',2)[2]); self.calls.append(messages[1]['content'])
        if 'id' in content[0]:
            body=f"Nội dung chính của tài liệu [{content[-1]['id']}]."
        else:
            body=' '.join(s['text'] for s in content)
        return {'sections':[{'heading':'Ý chính','text':body}]}


@pytest.mark.parametrize('length',['short','medium','long'])
@pytest.mark.parametrize('structure',['paragraphs','bullets','sections'])
async def test_lengths_and_structures(tmp_path,monkeypatch,length,structure):
    path=tmp_path/'source.txt'; path.write_text('Tài liệu hướng dẫn sử dụng hệ thống.')
    llm=LLM(); monkeypatch.setattr(node,'get_llm',lambda:llm)
    result=await node.summarize(str(path),path.name,length,structure,'Các ý chính')
    assert result['length']==length and result['structure']==structure and result['coverage']['complete']
    assert result['summary_refs'] and result['sections'] and len(llm.calls)==1
    low,high=node.LENGTHS[length]; assert f'{low}-{high}' in llm.calls[0]
    assert result['summary'].startswith('###' if structure=='sections' else '-' if structure=='bullets' else 'Nội dung')


async def test_long_document_includes_tail_and_original_references(tmp_path,monkeypatch):
    path=tmp_path/'source.txt'; path.write_text(('Thông tin đầu tài liệu. '*600)+'\n\nNhiệm vụ quan trọng ở phần cuối.')
    llm=LLM();monkeypatch.setattr(node,'get_llm',lambda:llm)
    result=await node.summarize(str(path),path.name,'long','sections','')
    assert result['coverage']['batches']>1 and len(llm.calls)==result['coverage']['batches']+1
    assert any('phần cuối' in r['snippet'] for r in result['summary_refs'])
    assert all(r['kind']=='block' and r['locator']['block_id'] for r in result['summary_refs'])


def test_no_silent_truncation_or_empty_document():
    with pytest.raises(ValueError,match='không có nội dung'): node.source_batches([])
    with pytest.raises(ValueError,match='vượt'): node.source_batches([Block('P1','a'*(node.MAX_CHARS+1))])
    batches,total=node.source_batches([Block('P1','a'*(node.BATCH_CHARS+3))])
    assert total==node.BATCH_CHARS+3
    assert ''.join(p['text'] for b in batches for p in b)=='a'*total


@pytest.mark.parametrize('body',['Ý chính [999].','Có 999 người [1].','Ý chính không có nguồn'])
async def test_invalid_citations_and_numbers_rejected(monkeypatch,body):
    class Invalid:
        async def chat_json(self,*args,**kwargs): return {'sections':[{'text':body}]}
    monkeypatch.setattr(node,'get_llm',Invalid)
    with pytest.raises(ValueError,match='hợp lệ'):
        await node.generate([{'id':1,'text':'Có 18 người'}],{1:{'text':'Có 18 người'}},'short','bullets','')


async def test_wrong_numeric_citation_gets_specific_repair(monkeypatch):
    class Repair:
        calls = 0
        async def chat_json(self, messages, **kwargs):
            self.calls += 1
            assert '"block_id"' not in messages[1]['content']
            if self.calls == 2:
                assert 'Nguồn đang dẫn: [1]' in messages[-1]['content']
                assert '"id": 2' in messages[-1]['content']
                assert '17% so với FedAvg' in messages[-1]['content']
            return {'sections': [{'text': f'Tăng 17% so với FedAvg và 24% so với FedProx [{self.calls}].'}]}
    llm = Repair()
    monkeypatch.setattr(node, 'get_llm', lambda: llm)
    sources = {1: {'text': 'Tổng quan tăng 25%.'},
               2: {'text': 'Tăng 17% so với FedAvg và 24% so với FedProx.'}}
    result = await node.generate([{'id': i, 'block_id': f'P{i-1}', **s}
        for i, s in sources.items()], sources, 'medium', 'bullets', '')
    assert llm.calls == 2 and '[2]' in result[0].text


async def test_failed_summary_returns_error_not_500(environment, monkeypatch):
    client, *_ = environment
    client._transport.app.include_router(documents.router)
    path = Path(get_settings().upload_dir) / 'invalid-summary.txt'
    path.write_text('Có 18 người.')
    class Invalid:
        async def chat_json(self, *args, **kwargs):
            return {'sections': [{'text': 'Có 999 người [1].'}]}
    monkeypatch.setattr(node, 'get_llm', Invalid)
    response = await client.post('/api/documents/summarize', json={'file_id': 'upload:invalid-summary.txt'})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['error'] and result['word_count'] == 0 and result['summary'] == ''


async def test_grouped_citations_are_not_treated_as_numbers(monkeypatch):
    class Grouped:
        async def chat_json(self, *args, **kwargs):
            return {'sections': [{'text': 'Bước 1: tạo mô hình và tổng hợp [119, 122].'}]}
    monkeypatch.setattr(node, 'get_llm', Grouped)
    result = await node.generate([], {119: {'text': 'Tạo mô hình'},
        122: {'text': 'Tổng hợp mô hình'}}, 'short', 'bullets', '')
    assert '[119][122]' in result[0].text


async def test_api_permission_validation_storage_and_queue(environment,monkeypatch):
    client,scope,principal,*_=environment
    from fastapi.responses import JSONResponse
    @client._transport.app.exception_handler(ThieuQuyen)
    async def denied(request,exc): return JSONResponse({'detail':str(exc)},status_code=403)
    client._transport.app.include_router(documents.router)
    path=Path(get_settings().upload_dir)/'summary.txt'; path.write_text('Nội dung cần được tóm tắt.')
    monkeypatch.setattr(node,'get_llm',LLM)
    request={'file_id':'upload:summary.txt','length':'short','structure':'sections','focus':'Ý chính'}
    response=await client.post('/api/documents/summarize',json=request)
    assert response.status_code==200,response.text
    result=response.json(); assert result['ai_task_id'] and result['coverage']['complete']
    detail=(await client.get(f"/api/tasks/{result['ai_task_id']}")).json()
    assert detail['result']['sections'] and detail['result']['length']=='short' and detail['sources']
    only_summary=replace(principal.access,permissions=frozenset({'Ai.Summarize'}))
    with use_principal(replace(principal,access=only_summary)):
        assert (await client.post('/api/documents/summarize',json=request)).status_code==200
    with use_principal(replace(principal,access=replace(principal.access,permissions=frozenset()))):
        assert (await client.post('/api/documents/summarize',json=request)).status_code==403
    assert (await client.post('/api/documents/summarize',json={**request,'length':'huge'})).status_code==422
    assert (await client.post('/api/documents/summarize',json={**request,'file_id':'upload:missing.txt'})).status_code==422
    queued=await client.post('/api/tasks',json={'kind':'Summarize','parameters':request})
    assert queued.status_code==202,queued.text
    path.unlink(); row=await task_queue.claim(); await task_queue.execute(row)
    detail=(await client.get(f"/api/tasks/{queued.json()['task_id']}")).json()
    assert detail['status']=='Completed' and detail['result']['structure']=='sections'
    assert detail['input']['focus']=='Ý chính' and detail['versions']
    # Lần chạy cũ vẫn dùng operation cũ, không ép thêm tham số mới.
    async with scope() as repo:
        old=await seed(repo,status='Failed',kind='Summarize',AgentCode='run_analysis_workflow',
                       InputJson=json.dumps({'file_id':'upload:source.docx','noi_gui':'','rule_set':''}))
    assert (await client.post(f'/api/tasks/{old}/retry')).status_code==202


def test_batches_bound_unit_count_and_utf8_budget_without_losing_text():
    blocks=[Block(f'P{i}','Nội dung tiếng Việt. '*25) for i in range(85)]
    blocks.append(Block('T00','Dữ liệu dài. '*1800))
    batches,total=node.source_batches(blocks)
    assert total==sum(len(b.text) for b in blocks)
    assert all(len(b)<=node.BATCH_UNITS for b in batches)
    assert all(sum(node.estimated_tokens(i['text']) for i in b)<=node.BATCH_ESTIMATED_TOKENS for b in batches)
    for block in blocks:
        parts=[i for batch in batches for i in batch if i['block_id']==block.id]
        assert ''.join(i['text'] for i in parts)==block.text
        assert all(block.text[i['char_start']:i['char_start']+len(i['text'])]==i['text'] for i in parts)
    assert len([i['id'] for b in batches for i in b])==len({i['id'] for b in batches for i in b})


async def test_output_limit_retries_without_partial_json(monkeypatch):
    from app.services.llm import LLMOutputLimitError
    calls=[]
    class Retry:
        async def chat_json(self,messages,**kwargs):
            calls.append(messages)
            assert kwargs['thinking'] is False
            if len(calls)==1:raise LLMOutputLimitError('limit')
            assert 'Lần trước hết token' in messages[-1]['content']
            assert all(m['role']!='assistant' for m in messages)
            return {'sections':[{'text':'Nội dung [1].'}]}
    monkeypatch.setattr(node,'get_llm',Retry)
    result=await node.generate([{'id':1,'text':'Nội dung'}],{1:{'text':'Nội dung'}},'short','bullets','')
    assert len(calls)==2 and result[0].text=='Nội dung [1].'


async def test_exhausted_map_subdivides_and_preserves_source_ids(monkeypatch):
    from app.services.llm import LLMOutputLimitError
    seen=[]
    async def generate(content,sources,*args):
        seen.append(list(sources))
        if len(content)>1:raise LLMOutputLimitError('limit')
        from app.schemas.summaries import SummarySection
        return [SummarySection(text=f"Nội dung [{content[0]['id']}].")]
    monkeypatch.setattr(node,'generate',generate)
    batch=[dict(id=i,text='Nội dung') for i in (12,25,46,101)]
    result=await node.map_batch(batch,'short','sections','')
    assert [s.text for s in result]==[f'Nội dung [{i}].' for i in (12,25,46,101)]
    assert len(seen)==7


async def test_map_subdivision_is_bounded(monkeypatch):
    from app.services.llm import LLMOutputLimitError
    calls=[]
    async def limited(*args):calls.append(1);raise LLMOutputLimitError('limit')
    monkeypatch.setattr(node,'generate',limited)
    with pytest.raises(LLMOutputLimitError):
        await node.map_batch([dict(id=i,text='Nguồn') for i in range(40)],'short','sections','')
    assert len(calls)==3


async def test_truncated_json_is_typed_output_error_not_reasoning_claim():
    import httpx
    from app.services.llm import LLMClient,LLMOutputLimitError
    from app.core.config import Settings
    async def reply(request):
        payload=json.loads(request.content)
        assert payload['chat_template_kwargs']['enable_thinking'] is False
        return httpx.Response(200,json={'choices':[{'finish_reason':'length','message':{'content':'{"sections":['}}]})
    async with httpx.AsyncClient(base_url='http://model',transport=httpx.MockTransport(reply)) as http:
        llm=LLMClient(Settings(_env_file=None),http)
        with pytest.raises(LLMOutputLimitError) as exc:
            await llm.chat_json([{'role':'user','content':'test'}],thinking=False)
        assert 'đầu ra' in str(exc.value) and 'suy luận' not in str(exc.value)


async def test_invalid_map_citations_split_but_never_skip_verification(monkeypatch):
    from app.schemas.summaries import SummarySection
    seen=[]
    async def generate(content,sources,*args):
        seen.append(list(sources))
        if len(content)>1:raise ValueError('Số không khớp nguồn')
        return [SummarySection(text=f"Đúng [{content[0]['id']}].")]
    monkeypatch.setattr(node,'generate',generate)
    result=await node.map_batch([dict(id=i,text='Nguồn') for i in (1,2)],'short','sections','')
    assert [r.text for r in result]==['Đúng [1].','Đúng [2].']
    assert seen==[[1,2],[1],[2]]


async def test_map_parallelism_is_bounded_and_reduction_keeps_order(tmp_path,monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.schemas.summaries import SummarySection
    path=tmp_path/'parallel.txt';path.write_text('Nguồn')
    blocks=[Block(f'P{i}','x'*node.BATCH_CHARS) for i in range(4)]
    async def parse(_):return {'structure':SimpleNamespace(blocks=blocks)}
    active=0;peak=0
    async def mapped(batch,*args):
        nonlocal active,peak
        active+=1;peak=max(peak,active)
        await asyncio.sleep(0)
        active-=1
        return [SummarySection(text=f"Nội dung [{batch[0]['id']}].")]
    async def reduce(content,sources,*args):
        assert [s['text'] for s in content]==[f'Nội dung [{i}].' for i in range(1,5)]
        return [SummarySection(text='Kết quả [1][2][3][4].')]
    monkeypatch.setattr(node,'parse_node',parse)
    monkeypatch.setattr(node,'map_batch',mapped)
    monkeypatch.setattr(node,'generate',reduce)
    result=await node.summarize(str(path),path.name,'medium','paragraphs','')
    assert peak==2 and result['coverage']['complete'] and len(result['summary_refs'])==4


async def test_parallel_map_preserves_typed_failure(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from app.services.llm import LLMOutputLimitError
    path=tmp_path/'fail.txt';path.write_text('Nguồn')
    async def parse(_):return {'structure':SimpleNamespace(blocks=[Block('P1','x'*node.BATCH_CHARS),Block('P2','y'*node.BATCH_CHARS)])}
    async def fail(*args):raise LLMOutputLimitError('limit')
    monkeypatch.setattr(node,'parse_node',parse);monkeypatch.setattr(node,'map_batch',fail)
    with pytest.raises(LLMOutputLimitError):await node.summarize(str(path),path.name,'medium','paragraphs','')


@pytest.mark.parametrize('source,claim',[
    ('Giới hạn ≥ 1.0; ≤ 50.0; mặc định 10','Giới hạn 1-50, mặc định 10'),
    ('Giới hạn 50','Giới hạn 50.0'),
    ('Giới hạn 50,0','Giới hạn 50'),
    ('Giới hạn 50.00','Giới hạn 50'),
])
def test_integral_decimal_strings_match_integer_summary(source,claim):
    from app.documents.verify import collect_known_numbers,check_numbers
    assert check_numbers(claim,collect_known_numbers(source)).ok


def test_decimal_fix_does_not_reinterpret_thousands_or_fractional_values():
    from app.documents.verify import collect_known_numbers,check_numbers
    assert '50' not in collect_known_numbers('50.000')
    assert '50' not in collect_known_numbers('50,000')
    assert not check_numbers('Có 50 người',collect_known_numbers('Có 50.5 người')).ok
    assert not check_numbers('Có 51 người',collect_known_numbers('Có 50.0 người')).ok
    assert not check_numbers('Có 500 người',collect_known_numbers('Có 50.0 người')).ok
