from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.documents.parser import Block,DocumentStructure
from app.services import document_assignments as service


def structure():
    return DocumentStructure(blocks=[Block(id='P0',text='Kính gửi: Thủ trưởng Bộ Tư lệnh'),Block(id='P1',text='4. Cục Hậu cần'),Block(id='P2',text='Bảo đảm hậu cần trước 15/12.'),Block(id='P3',text='Phòng Công nghệ thông tin cử 03 cán bộ, gửi danh sách trước 25/12.')],source_format='text')


async def test_parent_unit_context_and_non_imperative_task_are_retained():
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(summary='',tasks=[dict(department_name='Cục Hậu cần',task_ref_ids=[3],assignee_ref_ids=[2],deadline='15/12'),dict(department_name='Phòng Công nghệ thông tin',task_ref_ids=[4],assignee_ref_ids=[4],deadline='25/12')]),dict(supported_indices=[0,1],missing_tasks=[])]))
    result=await service.extract(structure(),[],llm=client)
    assert len(result['tasks'])==2 and result['task_extraction_complete']
    assert result['tasks'][0]['deadline']=='15/12' and len(result['tasks'][0]['refs'])==2
    assert 'cử 03 cán bộ' in result['tasks'][1]['task']


async def test_coverage_pass_recovers_missed_assignment_and_checks_it():
    task=dict(department_name='Cục Hậu cần',task_ref_ids=[3],assignee_ref_ids=[2])
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[]),dict(supported_indices=[],missing_tasks=[task]),dict(supported_indices=[0],missing_tasks=[])]))
    doc=structure();doc.blocks=doc.blocks[:3]
    result=await service.extract(doc,[],llm=client)
    assert len(result['tasks'])==1 and result['task_extraction_complete']
    assert client.chat_json.await_count==3


async def test_independent_review_rejects_recipient_task_not_blacklist_of_title():
    task=dict(department_name='Thủ trưởng Bộ Tư lệnh',task_ref_ids=[3],assignee_ref_ids=[1])
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[task]),dict(supported_indices=[],missing_tasks=[])]))
    result=await service.extract(structure(),[],llm=client)
    assert not result['tasks']


async def test_no_silent_first_6000_character_cut_and_no_snippet_truncation():
    text='a'*6200
    doc=DocumentStructure(blocks=[Block(id='P0',text=text),Block(id='P1',text='Cục Hậu cần bảo đảm hậu cần trước 15/12.')],source_format='text')
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[dict(department_name='Cục Hậu cần',task_ref_ids=[2],assignee_ref_ids=[2])]),dict(supported_indices=[0],missing_tasks=[])]))
    result=await service.extract(doc,[],llm=client)
    assert result['tasks'] and text in client.chat_json.call_args_list[0].args[0][1]['content']


async def test_explicit_assignment_to_leader_is_kept_when_source_supports_it():
    doc=DocumentStructure(blocks=[Block(id='P0',text='Thủ trưởng Bộ Tư lệnh chủ trì cuộc họp vào 15/12.')])
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[dict(department_name='Thủ trưởng Bộ Tư lệnh',task_ref_ids=[1],assignee_ref_ids=[1])]),dict(supported_indices=[0],missing_tasks=[])]))
    result=await service.extract(doc,[],llm=client)
    assert len(result['tasks'])==1


async def test_assignment_after_block_99_keeps_citation():
    doc=DocumentStructure(blocks=[Block(id=f'P{i}',text='Nội dung.') for i in range(100)]+[Block(id='P100',text='Đơn vị A cử cán bộ dự họp.')])
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[dict(department_name='Đơn vị A',task_ref_ids=[101],assignee_ref_ids=[101])]),dict(supported_indices=[0],missing_tasks=[])]))
    result=await service.extract(doc,[],llm=client)
    assert result['tasks'][0]['refs'][0]['locator']['block_id']=='P100'


async def test_task_deadline_does_not_borrow_generic_reporting_date():
    doc=DocumentStructure(blocks=[Block(id='P0',text='Cục Hậu cần bảo đảm hậu cần, hoàn thành trước ngày 15 tháng 12 năm 2026.'),Block(id='P1',text='Các đơn vị gửi báo cáo trước 25/12/2026.')])
    raw=dict(department_name='Cục Hậu cần',task_ref_ids=[1],assignee_ref_ids=[2],task_quote='Cục Hậu cần bảo đảm hậu cần',deadline='25/12/2026')
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[raw]),dict(supported_ids=['t1'],missing_tasks=[])]))
    result=await service.extract(doc,[],llm=client)
    assert result['tasks'][0]['deadline']=='ngày 15 tháng 12 năm 2026'
    assert '25/12' not in result['tasks'][0]['task']


async def test_unit_name_must_exist_in_full_document_or_catalog():
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[dict(department_name='Phòng Bịa',task_ref_ids=[3],assignee_ref_ids=[2])]),dict(supported_ids=[],missing_tasks=[])]))
    result=await service.extract(structure(),[],llm=client)
    assert not result['tasks']


async def test_explicit_deadline_wins_over_commemoration_dates_in_task():
    doc=DocumentStructure(blocks=[Block(id='P0',text='Cục Chính trị tổ chức kỷ niệm 22/12/1944 và 22/12/2026, hoàn thành trước ngày 18/12/2026.')])
    task=dict(department_name='Cục Chính trị',task_ref_ids=[1],assignee_ref_ids=[1],task_quote='Cục Chính trị tổ chức kỷ niệm 22/12/1944 và 22/12/2026')
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[task]),dict(supported_ids=['t1'],missing_tasks=[])]))
    result=await service.extract(doc,[],llm=client)
    assert result['tasks'][0]['deadline']=='ngày 18/12/2026'


async def test_extraction_uses_zero_temperature_without_changing_agent_settings():
    from app.core.runtime import agent_config
    from app.schemas.admin import AgentConfig
    cfg=AgentConfig.model_validate({'model':{'code':'test'},'parameters':{'temperature':.8}})
    async def call(*a,**kw):
        assert agent_config.get().parameters.temperature==0
        return {}
    token=agent_config.set(cfg)
    try:
        await service.stable_json(SimpleNamespace(chat_json=call),[])
        assert agent_config.get().parameters.temperature==.8
    finally:agent_config.reset(token)


async def test_missing_numbered_source_item_prevents_false_complete_flag():
    doc=DocumentStructure(blocks=[Block(id='P0',text='1. Đơn vị A cử cán bộ tham gia tập huấn và gửi danh sách trước 25/12/2026.'),Block(id='P1',text='2. Đơn vị B chuẩn bị đầy đủ tài liệu cho hội nghị, hoàn thành trước 20/12/2026.')])
    first=dict(department_name='Đơn vị A',task_ref_ids=[1],assignee_ref_ids=[1])
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[first]),dict(supported_ids=['t1'],missing_tasks=[]),dict(tasks=[]),dict(supported_ids=['t1'],missing_tasks=[])]))
    result=await service.extract(doc,[],llm=client)
    assert len(result['tasks'])==1 and not result['task_extraction_complete']
    assert result['task_warnings']


def test_coverage_includes_unnumbered_paragraph_under_numbered_section():
    blocks=[Block(id='P0',text='1. Nhiệm vụ chung'),Block(id='P1',text='Các cơ quan và đơn vị tổ chức quán triệt đầy đủ nội dung chỉ thị tới toàn thể cán bộ, chiến sĩ.'),Block(id='P2',text='2. Tổ chức thực hiện'),Block(id='P3',text='Cục Hậu cần phối hợp với cơ quan chuyên môn bảo đảm đầy đủ vật chất cho nhiệm vụ được giao.')]
    assert service.required_source_refs(blocks)=={2,4}


async def test_child_obligation_is_recovered_with_its_own_evidence_review():
    doc=DocumentStructure(blocks=[Block(id='P0',text='1. Đơn vị A cử cán bộ tham gia tập huấn và gửi danh sách trước 25/12/2026.'),Block(id='P1',text='2. Đơn vị B chuẩn bị đầy đủ tài liệu cho hội nghị, hoàn thành trước 20/12/2026.')])
    a=dict(department_name='Đơn vị A',task_ref_ids=[1],assignee_ref_ids=[1])
    b=dict(department_name='Đơn vị B',task_ref_ids=[2],assignee_ref_ids=[2])
    client=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[a,b]),dict(supported_ids=['t1'],missing_tasks=[],non_task_ref_ids=[2]),dict(tasks=[b]),dict(supported_ids=['t1'],missing_tasks=[],non_task_ref_ids=[2]),dict(tasks=[b]),dict(supported=True)]))
    result=await service.extract(doc,[],llm=client)
    assert len(result['tasks'])==2 and result['task_extraction_complete']
    assert {r['locator']['block_id'] for t in result['tasks'] for r in t['refs']}=={'P0','P1'}


def test_historical_results_are_not_forced_into_new_assignments():
    blocks=[Block(id='P0',text='1. Đánh giá kết quả'),Block(id='P1',text='Các đơn vị đã hoàn thành đầy đủ các nhiệm vụ trong tháng trước và báo cáo đúng thời hạn.'),Block(id='P2',text='2. Nhiệm vụ trọng tâm'),Block(id='P3',text='Các đơn vị chuẩn bị báo cáo chi tiết các nội dung được giao và gửi về trước 20/12/2026.')]
    assert service.required_source_refs(blocks)=={4}


def test_recipient_list_and_general_closing_are_not_counted_as_missing_jobs():
    blocks=[Block(id='P0',text='Kính gửi:'),Block(id='P1',text='1. Thủ trưởng Bộ Tư lệnh'),Block(id='P2',text='Thực hiện chỉ đạo của Thủ trưởng, cơ quan ban hành văn bản này để triển khai các nội dung theo kế hoạch chung.'),Block(id='P3',text='1. Cục Hậu cần tổ chức bảo đảm vật chất cho hội nghị, hoàn thành trước 25/12/2026.'),Block(id='P4',text='Nhận được văn bản này, đề nghị các đơn vị nghiêm túc tổ chức thực hiện và phản ánh khó khăn về cơ quan thường trực.')]
    assert service.required_source_refs(blocks)=={4}
