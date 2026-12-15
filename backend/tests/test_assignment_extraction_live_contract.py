"""HTTP and task result shape stay compatible while coverage becomes explicit."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.documents.parser import Block,DocumentStructure
from app.agents.nodes import document
from app.services.document_assignments import extract


async def test_dispatch_preserves_empty_catalog_assignment_and_exposes_coverage(monkeypatch):
    doc=DocumentStructure(blocks=[Block(id='P0',text='Phòng Công nghệ thông tin cử 03 cán bộ, gửi danh sách trước 25/12.')])
    model=SimpleNamespace(chat_json=AsyncMock(side_effect=[dict(tasks=[dict(department_name='Phòng Công nghệ thông tin',task_ref_ids=[1],assignee_ref_ids=[1])]),dict(supported_ids=['t1'],missing_tasks=[])]))
    monkeypatch.setattr(document,'get_llm',lambda:model)
    result=await document.tasks_node({'structure':doc,'departments':[]})
    assert result['task_extraction_complete'] and len(result['tasks'])==1
    assert result['tasks'][0]['deadline']=='25/12'
    assert result['tasks'][0]['refs'][0]['locator']['block_id']=='P0'
