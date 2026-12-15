"""Regression tests for evidence boundaries, dimensions and public explanations."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.agents.nodes import presentation_document as slide,document
from app.documents import slide_deck
from app.documents.parser import Block
from app.agents import references
from app.services import document_assignments as assignments


def bind(text,quote='',deadline=None):
    blocks=[Block(id='P0',text=text)]
    return assignments._bound(dict(department_name='Đơn vị A',task_ref_ids=[1],assignee_ref_ids=[1],task_quote=quote,deadline=deadline),blocks,references.from_blocks(blocks),[])


def test_month_deadline_is_not_misread_as_day():
    value=bind('Đơn vị A hoàn thành huấn luyện trong tháng 01/2027.')
    assert value['deadline']=='trong tháng 01/2027'
    assert '01/20' != value['deadline']


def test_two_task_clauses_keep_their_own_deadline():
    source='Đơn vị A hoàn thành đợt một trước 22/12/2026; hoàn thành đợt hai trước 30/12/2026.'
    first=bind(source,'Đơn vị A hoàn thành đợt một')
    second=bind(source,'hoàn thành đợt hai')
    assert first['deadline']=='22/12/2026'
    assert second['deadline']=='30/12/2026'


def test_reporting_date_not_assigned_to_previous_clause():
    value=bind('Thủ trưởng các cơ quan chỉ đạo thực hiện; Văn phòng tổng hợp báo cáo trước 15/02/2027.','Thủ trưởng các cơ quan chỉ đạo thực hiện', '15/02/2027')
    assert value['deadline'] is None


def test_distinct_child_obligations_not_collapsed():
    blocks=[Block(id=f'P{i}',text=f'{letter}) Đơn vị A thực hiện công việc {i}.') for i,letter in enumerate('abcd')]
    tasks=assignments._bound_candidates(dict(department_name='Đơn vị A',task_ref_ids=[1,2,3,4]),blocks,references.from_blocks(blocks),[])
    assert [t['task_ref_ids'] for t in tasks]==[[1],[2],[3],[4]]


@pytest.mark.parametrize('message',['Wait, the prompt says I will skip it','Đinh Mùi 2027 không sai, không cần sửa','Thực ra nội dung đã đúng'])
def test_review_discards_reasoning_and_retracted_findings(message):
    finding=dict(block_id='P0',quote='Đinh Mùi 2027',suggest='',message=message)
    assert document.verify_findings([finding],[Block(id='P0',text='Năm Đinh Mùi 2027')])==[]


def test_dimension_count_and_degree_total_are_bound_to_rows():
    rows=[[f'Phòng {i}','Đại học',3] for i in range(7)]+[[f'Phòng {i}','Thạc sĩ',1] for i in range(6)]+[['Phòng 0','Tiến sĩ',1],['Phòng 1','Tiến sĩ',1]]
    result=dict(columns=[dict(name='department',label='Cơ quan',role='nhom'),dict(name='education',label='Trình độ',role='nhom'),dict(name='count',label='Số cán bộ',unit='người',cong_duoc=True)],rows=rows)
    ds=slide_deck._query_dataset('q',result,[0,1],[2])
    assert 'Cơ quan: 7 nhóm phân biệt.' in ds.facts
    assert 'Trình độ — Tiến sĩ: 2 người.' in ds.facts
    assert not any('15 cơ quan' in f.lower() for f in ds.facts)
    assert slide_deck._nhan('tenant 2')=='đơn vị hiện tại'


async def test_audit_batches_and_retries_malformed_json(monkeypatch):
    outline=slide.Outline(title='Kết quả',slides=[slide.Page(title='Kết quả',source_ids=['P0'],items=[slide.Item(text='Nội dung',source_ids=['P0']) for _ in range(5)]) for _ in range(3)])
    sizes=[];failed=False
    async def chat(messages,**kwargs):
        nonlocal failed
        payload=json.loads(messages[1]['content']);sizes.append(len(payload['claims']))
        if not failed:
            failed=True
            return {'issues':'malformed'}
        return {'issues':[]}
    monkeypatch.setattr(slide,'get_llm',lambda:SimpleNamespace(chat_json=chat))
    await slide.audit_outline(outline,[dict(id='P0',text='Nội dung')])
    assert max(sizes)<=6 and len(sizes)==5


async def test_invalid_verification_never_approves(monkeypatch):
    monkeypatch.setattr(slide,'get_llm',lambda:SimpleNamespace(chat_json=AsyncMock(return_value={'issues':'invalid'})))
    with pytest.raises(ValueError):
        await slide.audit_outline(slide.Outline(title='Kết quả',slides=[slide.Page(title='Kết quả',source_ids=['P0'])]),[dict(id='P0',text='Nội dung')])


def test_coverage_requires_each_deadline_not_just_paragraph_reference():
    block=Block(id='P0',text='Đợt một trước 22/12/2026; đợt hai trước 30/12/2026.')
    first=dict(task_ref_ids=[1],deadline='22/12/2026')
    assert assignments.uncovered_task_refs({1},[first],[block])=={1}
    assert not assignments.uncovered_task_refs({1},[first,dict(task_ref_ids=[1],deadline='30/12/2026')],[block])


async def test_structured_audit_maps_model_selection_to_code_position(monkeypatch):
    outline=slide.Outline(title='Kết quả',slides=[slide.Page(title='Kết quả',source_ids=['P0'])])
    async def chat(messages,**kwargs):
        if 'Kiểm chứng dàn ý' in messages[0]['content']:
            payload=json.loads(messages[1]['content'])
            assert all('claim_id' in claim for claim in payload['claims'])
            return {'issues':[{'claim_id':'C2','reason':'Cần đối chiếu'}]}
        payload=json.loads(messages[1]['content'])
        return {'verdicts':[dict(claim_id=key,verdict='supported',reason='Có nguồn',unsupported_text='',evidence_ids=['P0:S1']) for key in payload['claims']]}
    monkeypatch.setattr(slide,'get_llm',lambda:SimpleNamespace(chat_json=chat))
    await slide.audit_outline(outline,[dict(id='P0',text='Kết quả')])


async def test_json_schema_is_sent_to_model():
    import httpx
    from app.core.config import Settings
    from app.services.llm import LLMClient
    captured={}
    def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(200,json={'choices':[{'message':{'content':'{"issues":[]}'},'finish_reason':'stop'}]})
    client=LLMClient(Settings(),httpx.AsyncClient(transport=httpx.MockTransport(handler),base_url='http://model'))
    schema={'type':'object','properties':{'issues':{'type':'array','items':{'type':'string'}}}}
    try:assert await client.chat_json([{'role':'user','content':'check'}],response_schema=schema)=={'issues':[]}
    finally:await client.close()
    assert captured['response_format']['json_schema']['schema']==schema


@pytest.mark.parametrize('year',['Đinh Mùi 2027','năm Bính Ngọ 2026','Giáp Thìn (2024)'])
def test_correct_sexagenary_year_not_flagged(year):
    assert document._correct_calendar_year(year)
    assert not document.verify_findings([dict(block_id='P0',quote=year,suggest='Sửa tên năm',message='Năm âm lịch không khớp')],[Block(id='P0',text=year)])


def test_wrong_sexagenary_pair_is_not_whitelisted():
    assert not document._correct_calendar_year('Đinh Mùi 2026')


def test_configured_degree_labels_normalize_numeric_and_unaccented_values(monkeypatch,tmp_path):
    from app.services import report_research
    config=tmp_path/'semantic.yaml';config.write_text('display_columns:\n  degree:\n    aliases: [EducationLevel]\n    label: Trình độ học vấn\n    role: nhom\n    value_labels: {4: Đại học, 5: Thạc sĩ, 6: Tiến sĩ}\n')
    monkeypatch.setattr(report_research,'get_settings',lambda:SimpleNamespace(erp_postgres_semantic_file=str(config)))
    data=dict(columns=[dict(name='education_level')],rows=[[4],['Dai hoc'],['Tien si'],['Thac si']])
    assert report_research.apply_display_metadata(data)['rows']==[['Đại học'],['Đại học'],['Tiến sĩ'],['Thạc sĩ']]


def test_relative_window_is_preserved_as_deadline():
    value=bind('Đơn vị A gửi kết quả trong vòng 03 ngày làm việc kể từ khi nhận văn bản.')
    assert value['deadline']=='trong vòng 03 ngày làm việc kể từ khi nhận văn bản'


async def test_audit_does_not_inherit_creative_agent_temperature(monkeypatch):
    from app.core.runtime import agent_config
    from app.schemas.admin import AgentConfig
    cfg=AgentConfig.model_validate({'model':{'code':'test'},'parameters':{'temperature':.8}})
    async def chat(*args,**kwargs):
        assert agent_config.get().parameters.temperature==0
        return {'issues':[]}
    monkeypatch.setattr(slide,'get_llm',lambda:SimpleNamespace(chat_json=chat))
    token=agent_config.set(cfg)
    try:
        await slide.audit_outline(slide.Outline(title='Kết quả',slides=[slide.Page(title='Kết quả',source_ids=['P0'])]),[dict(id='P0',text='Kết quả')])
        assert agent_config.get().parameters.temperature==.8
    finally:agent_config.reset(token)
