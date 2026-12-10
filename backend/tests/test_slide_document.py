"""Kiểm tra slide từ tài liệu: nguồn, giới hạn, renderer và lưu/chạy lại UC37."""
import json
from pathlib import Path

import pytest
from docx import Document
from pptx import Presentation
from pydantic import ValidationError

from app.agents.nodes import presentation as renderer, presentation_document as doc
from app.core.config import get_settings
from app.documents import slide_deck as sd
from app.schemas.presentations import PresentationRequest
from app.services import task_queue, tasks
from app.services.presenton import PresentonError
from test_uc37 import environment


BLOCKS = [dict(id="P01", page=None, kind="paragraph", text="Hoàn thành 18/20 nhiệm vụ.")]
OUTLINE = {"title": "Kết quả thực hiện", "slides": [{"title": "Kết quả", "source_ids": ["P01"], "items": [
    {"text": "Hoàn thành 18/20 nhiệm vụ", "source_ids": ["P01"]}]}]}


def audit_reply(messages, issues):
    """Simulate an independent reviewer confirming the supplied real defects."""
    if 'Xác nhận độc lập' not in messages[0]['content']:
        return {'issues':issues}
    payload=json.loads(messages[1]['content'])
    reasons={(i['slide_number'],i['field']):i['reason'] for i in issues}
    return {'verdicts':[dict(claim_id=key,verdict='insufficient_evidence',
        reason=reasons.get((claim['slide_number'],claim['field']),'Không có căn cứ'),
        unsupported_text=claim['text'],evidence_ids=[]) for key,claim in payload['claims'].items()]}


async def test_shorten_only_overlong_item_preserves_sources(monkeypatch):
    data = json.loads(json.dumps(OUTLINE))
    data['slides'][0]['items'].append({'text':'Nội dung dài. '*30, 'source_ids':['P01']})
    class LLM:
        async def chat_json(self, messages, **kwargs):
            assert set(json.loads(messages[1]['content'])) == {'0:1'}
            return {'items':{'0:1':'Hoàn thành 18/20 nhiệm vụ'}}
    monkeypatch.setattr(doc,'get_llm',LLM)
    await doc.shorten_items(data)
    assert data['slides'][0]['items'][0] == OUTLINE['slides'][0]['items'][0]
    assert data['slides'][0]['items'][1]['source_ids'] == ['P01']
    doc.validate_outline(doc.Outline.model_validate(data), BLOCKS)


async def test_shorten_rejects_response_still_too_long(monkeypatch):
    data = json.loads(json.dumps(OUTLINE)); data['slides'][0]['items'][0]['text']='x'*221
    class LLM:
        async def chat_json(self, *args, **kwargs): return {'items':{'0:0':'x'*221}}
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(ValueError,match='220 ký tự'): await doc.shorten_items(data)


def source_file():
    path = Path(get_settings().upload_dir) / 'source.docx'
    source = Document(); source.add_paragraph(BLOCKS[0]['text']); source.save(path)
    return path


def test_api_requires_file_and_old_requests_work():
    assert PresentationRequest(request='Slide').nguon == 'csdl'
    with pytest.raises(ValidationError):
        PresentationRequest(request='Slide', nguon='tai_lieu')


def test_sources_numbers_and_limit():
    outline = doc.Outline.model_validate(OUTLINE)
    doc.validate_outline(outline, BLOCKS)
    outline.slides[0].items[0].text = 'Hoàn thành 999 nhiệm vụ'
    with pytest.raises(ValueError, match='Số liệu'): doc.validate_outline(outline, BLOCKS)
    outline.slides[0].items[0].source_ids = ['unknown']
    with pytest.raises(ValueError, match='nguồn'): doc.validate_outline(outline, BLOCKS)
    outline.slides *= 15
    with pytest.raises(ValueError, match='slide'): doc.validate_outline(outline, BLOCKS)


def test_citation_id_is_not_a_number_but_unknown_citation_is_checked():
    outline = doc.Outline.model_validate(OUTLINE)
    outline.slides[0].items[0].text += ' [P01]'
    doc.validate_outline(outline, BLOCKS)
    outline.slides[0].items[0].text += ' [P999]'
    with pytest.raises(ValueError,match='999'): doc.validate_outline(outline, BLOCKS)


def test_error_identifies_slide_item_number_and_source():
    outline = doc.Outline.model_validate(OUTLINE)
    outline.slides[0].items[0].text = 'WF37 có 999 nhiệm vụ'
    with pytest.raises(ValueError) as error: doc.validate_outline(outline, BLOCKS)
    assert all(s in str(error.value) for s in ['Slide 2', 'ý 1', '37', '999', 'P01'])


def test_technical_code_must_exist_in_cited_source():
    outline = doc.Outline.model_validate(OUTLINE)
    outline.slides[0].items[0].text = 'UC37 theo dõi tác vụ'
    blocks = BLOCKS + [dict(id='P02',page=None,kind='paragraph',text='UC37 theo dõi tác vụ AI')]
    with pytest.raises(ValueError,match='37'): doc.validate_outline(outline, blocks)
    outline.slides[0].items[0].source_ids = ['P02']
    doc.validate_outline(outline, blocks)


def test_title_numbering_is_not_data_but_quantity_still_checked():
    outline = doc.Outline.model_validate(OUTLINE)
    outline.slides[0].title = '1. Kết quả thực hiện'
    doc.validate_outline(outline, BLOCKS)
    outline.slides[0].title = '1. Kết quả 999 nhiệm vụ'
    with pytest.raises(ValueError,match='999'): doc.validate_outline(outline, BLOCKS)


async def test_read_limits_and_no_silent_cut(environment, monkeypatch):
    source_file()
    assert doc.read_source('upload:source.docx')[0]['text'] == BLOCKS[0]['text']
    monkeypatch.setattr(get_settings(), 'slide_document_max_chars', 1)
    with pytest.raises(ValueError, match='ký tự'): doc.read_source('upload:source.docx')


async def test_prepare_repairs_invalid_sources(environment, monkeypatch):
    source_file()
    calls = []
    class LLM:
        async def chat_json(self, messages, **kwargs):
            if "Kiểm chứng dàn ý" in messages[0]["content"]:
                return {"issues": []}
            calls.append(len(messages))
            if "Sửa cục bộ" in messages[0]["content"]:
                return {'changes':[{'slide_number':2,'field':'items[0].source_ids',
                    'value':[doc.read_source('upload:source.docx')[0]['id']]}]}
            data = json.loads(json.dumps(OUTLINE))
            data['slides'][0]['source_ids'] = [doc.read_source('upload:source.docx')[0]['id']]
            data['slides'][0]['items'][0]['source_ids'] = ['unknown']
            return data
    monkeypatch.setattr(doc, 'get_llm', LLM)
    outline, blocks = await doc.prepare('upload:source.docx', 'Tóm lược')
    assert len(calls)==2
    plans = sd.build_document_plan(outline, blocks)
    template = json.loads((Path(__file__).parent/'fixtures/presenton_modern_template.json').read_text())
    # Fixture lưu cấu trúc đã chuẩn hóa bởi Presenton client.
    assert len(plans)==2 and blocks[0]['text'] in plans[1].note
    if isinstance(template['layouts'], list):
        template['layouts'] = {x['id']:x for x in template['layouts']}
    elif 'layouts' in template['layouts']:
        template['layouts'] = {x['id']:x for x in template['layouts']['layouts']}
    for i, plan in enumerate(plans): sd.build_slide(plan, i, 'test', template, {})


async def test_document_queue_minio_fallback_and_history(environment, monkeypatch):
    c,scope,*_ = environment
    original = source_file().read_bytes()
    class LLM:
        async def chat_json(self, messages, **kwargs):
            data = json.loads(json.dumps(OUTLINE))
            if "Kiểm chứng dàn ý" in messages[0]["content"]:
                return {"issues": []}
            blocks = json.loads(messages[1]['content'].split('Tài liệu:\n',1)[1])
            data['slides'][0]['source_ids'] = [blocks[0]['id']]
            data['slides'][0]['items'][0]['source_ids'] = [blocks[0]['id']]
            return data
    class Unavailable:
        async def get_template(self, name=None): raise PresentonError('offline')
    monkeypatch.setattr(doc,'get_llm',LLM)
    monkeypatch.setattr(renderer,'get_presenton',Unavailable)
    response = await c.post('/api/tasks',json={'kind':'Slide','parameters':{
        'request':'Tóm lược tài liệu', 'nguon':'tai_lieu','file_id':'upload:source.docx'}})
    assert response.status_code==202, response.text
    task=response.json()['task_id']
    Path(get_settings().upload_dir,'source.docx').unlink()
    row=await task_queue.claim(); await task_queue.execute(row)
    detail=(await c.get(f'/api/tasks/{task}')).json()
    assert detail['status']=='Completed', detail
    assert detail['result']['engine']=='local' and detail['result']['slide_count']==2
    assert detail['sources'] and detail['versions']
    assert (await c.get(f'/api/tasks/{task}/source')).content==original
    result=await c.get(f'/api/tasks/{task}/result')
    import io
    assert len(Presentation(io.BytesIO(result.content)).slides)==2


async def test_character_limit_before_llm(environment, monkeypatch):
    source_file()
    monkeypatch.setattr(get_settings(), 'slide_document_max_chars', 10)
    with pytest.raises(ValueError,match='10 ký tự'): await doc.prepare('upload:source.docx','Slide')


async def test_pdf_page_source_and_scan_rejected(environment):
    import fitz
    path = Path(get_settings().upload_dir)/'source.pdf'
    pdf = fitz.open(); page = pdf.new_page(); page.insert_text((72,72),'Completed 18 tasks.')
    pdf.save(path); pdf.close()
    blocks = doc.read_source('upload:source.pdf')
    assert blocks[0]['page']==1 and '18' in blocks[0]['text']
    path.unlink()
    pdf = fitz.open(); pdf.new_page(); pdf.save(path); pdf.close()
    with pytest.raises(ValueError,match='OCR'): doc.read_source('upload:source.pdf')


async def test_plan_and_actual_file_cap(environment, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), 'slide_max_slides', 2)
    outline = doc.Outline.model_validate(OUTLINE).model_dump()
    state = dict(data={'document':BLOCKS},params={'ky':'2026-10'},sources=BLOCKS,document_outline=outline)
    state['document_outline']['slides'] *= 2
    result = await renderer._render_direct(state,tmp_path/'too-many.pptx')
    assert result['error'] and not result['output_path']
    from app.documents.pptx_builder import DeckSpec, SlideSpec, build_pptx
    path = build_pptx(DeckSpec(title='Test',slides=[SlideSpec(kind='title',title='Test')]*3),tmp_path/'bad.pptx')
    result = await renderer.verify_node({'output_path':str(path),'data':{},'params':{}})
    assert result['validation']['status']=='failed' and not result['output_path']


async def test_document_uses_presenton_renderer(environment, monkeypatch, tmp_path):
    from test_workflow5 import FakeDirectPresenton
    presenton = FakeDirectPresenton(tmp_path)
    monkeypatch.setattr(renderer, 'get_presenton', lambda:presenton)
    outline = doc.Outline.model_validate(OUTLINE).model_dump()
    state = dict(data={'document':BLOCKS},params={'ky':'2026-10'},sources=BLOCKS,document_outline=outline)
    result = await renderer._render_direct(state,tmp_path/'document.pptx')
    assert result['engine']=='presenton' and result['deck_check']['ok']
    assert len(presenton.slides)==2
    state.update(result)
    assert (await renderer.verify_node(state))['slide_count']==2


def test_title_cannot_borrow_number_from_item_sources():
    outline = doc.Outline.model_validate(OUTLINE)
    outline.slides[0].title = 'Quy trình 5 bước'
    outline.slides[0].source_ids = ['P01']
    outline.slides[0].items[0].source_ids = ['P02']
    blocks = BLOCKS + [dict(id='P02',text='Quy trình 5 bước')]
    with pytest.raises(doc.SourceMismatch) as exc:
        doc.validate_outline(outline,blocks)
    assert exc.value.issue['numbers']==['5']
    assert exc.value.issue['source_ids']==['P01']


async def test_semantic_audit_rejects_wrong_metric_even_when_number_exists(monkeypatch):
    class LLM:
        async def chat_json(self,messages,**kwargs):
            return audit_reply(messages,[{'slide_number':2,'field':'items[0].text',
                'reason':'Nguồn ghi số tiếp nhận, ý trên slide ghi số hoàn thành.'}])
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(doc.SourceMismatch) as exc:
        await doc.audit_outline(doc.Outline.model_validate(OUTLINE),BLOCKS)
    assert exc.value.issue['type']=='unsupported_claim'


async def test_exhausted_outline_repair_returns_structured_validation_error(environment,monkeypatch):
    from app.services.integration_errors import IntegrationError,envelope
    source_file()
    blocks=doc.read_source('upload:source.docx')
    calls=[]
    class LLM:
        async def chat_json(self,messages,**kwargs):
            calls.append(messages)
            if 'Sửa cục bộ' in messages[0]['content']:
                return {'changes':[{'slide_number':2,'field':'title','value':'Quy trình 73 bước'}]}
            value=json.loads(json.dumps(OUTLINE))
            value['slides'][0]['title']='Quy trình 73 bước'
            value['slides'][0]['source_ids']=[blocks[0]['id']]
            value['slides'][0]['items'][0]['source_ids']=[blocks[0]['id']]
            return value
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(IntegrationError) as exc:
        await doc.prepare('upload:source.docx','Tạo slide')
    assert len(calls)==2
    error=exc.value
    assert error.status==422 and error.code=='VALIDATION_FAILED'
    data=envelope(error,'request-test')['error']
    assert data['details']['issues'][0]['numbers']==['73']
    assert 'tiêu đề' in data['details']['issues'][0]['location']
    assert str(Path(get_settings().upload_dir)) not in json.dumps(data)
    assert 'không liên quan' in calls[1][0]['content']


async def test_semantic_audit_requires_explicit_result(monkeypatch):
    class LLM:
        async def chat_json(self,*args,**kwargs):return {'unexpected':'value'}
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(ValidationError):
        await doc.audit_outline(doc.Outline.model_validate(OUTLINE),BLOCKS)


@pytest.mark.parametrize('citation',['[P01]', '(P01)', '[Nguồn: P01]', '(Nguồn P01)', 'Nguồn: P01'])
def test_explicit_source_annotation_is_not_business_number(citation):
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].items[0].text='Hoàn thành 18/20 nhiệm vụ '+citation
    doc.validate_outline(outline,BLOCKS)


def test_grouped_source_annotation_checks_every_id():
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].items[0].text='Hoàn thành 18/20 nhiệm vụ [P01, P02]'
    outline.slides[0].items[0].source_ids=['P01','P02']
    doc.validate_outline(outline,BLOCKS+[dict(id='P02',text='Hoàn thành nhiệm vụ')])
    outline.slides[0].items[0].text='Hoàn thành nhiệm vụ [P01, P999]'
    with pytest.raises(ValueError,match='999'):
        doc.validate_outline(outline,BLOCKS+[dict(id='P02',text='Hoàn thành nhiệm vụ')])


def test_numeric_validation_collects_all_issues():
    outline = doc.Outline.model_validate(OUTLINE)
    outline.slides[0].title = 'Quy trình 731 bước'
    outline.slides[0].items[0].text = 'Hoàn thành 932 nhiệm vụ'
    with pytest.raises(doc.SourceMismatch) as exc:
        doc.validate_outline(outline, BLOCKS)
    assert {i['field'] for i in exc.value.issues} == {'title', 'items[0].text'}


async def test_semantic_audit_keeps_all_issues(monkeypatch):
    issues = [dict(slide_number=2,field=f,reason='Không có căn cứ')
              for f in ['title','items[0].text']]
    class LLM:
        async def chat_json(self,messages,**kwargs):return audit_reply(messages,issues)
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(doc.SourceMismatch) as exc:
        await doc.audit_outline(doc.Outline.model_validate(OUTLINE),BLOCKS)
    assert len(exc.value.issues) == 2


async def test_local_patch_preserves_good_fields(monkeypatch):
    original = json.loads(json.dumps(OUTLINE))
    class LLM:
        async def chat_json(self,*args,**kwargs):
            return {'changes':[dict(slide_number=2,field='title',value='Các hoạt động đã thực hiện')]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    result = await doc.repair_outline(original,BLOCKS,[dict(slide_number=2,field='title',reason='rộng hơn nguồn')])
    assert original == OUTLINE
    assert result['slides'][0]['items'] == original['slides'][0]['items']
    assert result['slides'][0]['title'] == 'Các hoạt động đã thực hiện'


@pytest.mark.parametrize('changes', [
    [dict(slide_number=1,field='title',value='Sửa cả bìa')],
    [dict(slide_number=2,field='items[0].text',value='Sửa ý đã đúng')],
    [dict(slide_number=2,field='title',value='A'),dict(slide_number=2,field='title',value='B')],
    [],
])
async def test_local_patch_rejects_outside_scope(monkeypatch,changes):
    class LLM:
        async def chat_json(self,*args,**kwargs):return {'changes':changes}
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(ValueError):
        await doc.repair_outline(OUTLINE,BLOCKS,[dict(slide_number=2,field='title',reason='sai')])


async def test_invalid_auditor_path_is_not_a_document_claim(monkeypatch):
    class LLM:
        async def chat_json(self,*args,**kwargs):
            return {'issues':[dict(slide_number=2,field='items[999].text',reason='sai')]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(ValueError):
        await doc.audit_outline(doc.Outline.model_validate(OUTLINE),BLOCKS)


async def test_prepare_repairs_new_issue_in_second_round(environment,monkeypatch):
    source_file()
    blocks = doc.read_source('upload:source.docx')
    initial = json.loads(json.dumps(OUTLINE))
    initial['slides'][0]['source_ids'] = [blocks[0]['id']]
    initial['slides'][0]['items'][0]['source_ids'] = [blocks[0]['id']]
    repairs = []
    audits = []
    class LLM:
        async def chat_json(self,messages,**kwargs):
            system = messages[0]['content']
            if 'Xác nhận độc lập' in system:
                return audit_reply(messages,[dict(slide_number=2,field='title',reason='Tiêu đề cần trung tính')])
            if 'Kiểm chứng dàn ý' in system:
                audits.append(1)
                if len(audits) < 3:
                    return {'issues':[dict(slide_number=2,field='title',reason='Tiêu đề cần trung tính')]}
                return {'issues':[]}
            if 'Sửa cục bộ' in system:
                repairs.append(1)
                return {'changes':[dict(slide_number=2,field='title',value='Hoạt động' if len(repairs)==1 else 'Kết quả công tác')]}
            return initial
    monkeypatch.setattr(doc,'get_llm',LLM)
    result,_ = await doc.prepare('upload:source.docx','Tạo slide')
    assert len(repairs) == 2 and len(audits) == 3
    assert result['slides'][0]['items'] == initial['slides'][0]['items']


async def test_bad_auditor_response_is_dependency_error(environment,monkeypatch):
    from app.services.integration_errors import IntegrationError
    source_file()
    blocks = doc.read_source('upload:source.docx')
    class LLM:
        async def chat_json(self,messages,**kwargs):
            if 'Kiểm chứng dàn ý' in messages[0]['content']:return {'unexpected':'value'}
            value = json.loads(json.dumps(OUTLINE))
            value['slides'][0]['source_ids'] = [blocks[0]['id']]
            value['slides'][0]['items'][0]['source_ids'] = [blocks[0]['id']]
            return value
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(IntegrationError) as exc:
        await doc.prepare('upload:source.docx','Tạo slide')
    assert exc.value.status == 502


async def test_outline_timeout_is_explicit(monkeypatch):
    from app.services.integration_errors import IntegrationError
    async def expired(*args):raise TimeoutError()
    monkeypatch.setattr(doc,'_prepare',expired)
    with pytest.raises(IntegrationError) as exc:
        await doc.prepare('upload:test','Tạo slide')
    assert exc.value.status == 504 and exc.value.code == 'TIMEOUT'


@pytest.mark.parametrize('size',[501,1800,4000])
async def test_long_audit_reason_does_not_discard_issue(monkeypatch,size):
    class LLM:
        async def chat_json(self,messages,**kwargs):
            return audit_reply(messages,[dict(slide_number=2,field='title',reason='x'*size)])
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(doc.SourceMismatch) as exc:
        await doc.audit_outline(doc.Outline.model_validate(OUTLINE),BLOCKS)
    assert exc.value.issue['type']=='unsupported_claim'
    assert len(exc.value.issue['reason'])==min(size,2000)


@pytest.mark.parametrize('reason',['', '   ', [], None])
def test_invalid_audit_reason_still_rejected(reason):
    with pytest.raises(ValidationError):
        doc.AuditIssue(slide_number=2,field='title',reason=reason)


def test_title_inherits_item_sources_but_explicit_sources_are_not_overwritten():
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].source_ids=[]
    doc.inherit_title_sources(outline)
    assert outline.slides[0].source_ids==['P01']
    doc.validate_outline(outline,BLOCKS)
    outline.slides[0].source_ids=['missing']
    doc.inherit_title_sources(outline)
    with pytest.raises(doc.SourceMismatch):doc.validate_outline(outline,BLOCKS)


def test_inherited_title_still_checks_period_and_numbers():
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].title='Kết quả tháng 11/2026'
    outline.slides[0].source_ids=[]
    doc.inherit_title_sources(outline)
    with pytest.raises(doc.SourceMismatch) as exc:doc.validate_outline(outline,BLOCKS)
    assert exc.value.issue['type']=='number_source_mismatch'


async def test_audit_receives_flat_claims_with_title_evidence_and_scope(monkeypatch):
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].source_ids=[]
    doc.inherit_title_sources(outline)
    class LLM:
        async def chat_json(self,messages,**kwargs):
            payload=json.loads(messages[1]['content'])
            assert 'outline' not in payload
            title=next(c for c in payload['claims'] if c['slide_number']==2 and c['field']=='title')
            assert title['source_ids']==['P01']
            assert payload['evidence']['P01']==BLOCKS[0]['text']
            assert title['slide_scope']['items']==[i.text for i in outline.slides[0].items]
            return {'issues':[]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    await doc.audit_outline(outline,BLOCKS)


async def test_inherited_evidence_does_not_bypass_semantic_title_check(monkeypatch):
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].title='Hoàn thành vượt kế hoạch'
    outline.slides[0].source_ids=[]
    doc.inherit_title_sources(outline)
    class LLM:
        async def chat_json(self,messages,**kw):return audit_reply(messages,[
            dict(slide_number=2,field='title',reason='Nguồn không khẳng định vượt kế hoạch')])
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(doc.SourceMismatch):await doc.audit_outline(outline,BLOCKS)


async def test_self_contradicting_issues_do_not_reject_supported_claim(monkeypatch):
    calls=[]
    class LLM:
        async def chat_json(self,messages,**kwargs):
            calls.append(messages)
            if len(calls)==1:
                return {'issues':[dict(slide_number=2,field='items[0].text',
                    reason='Nội dung khớp nguồn. Không có lỗi.')]*2}
            payload=json.loads(messages[1]['content'])
            assert len(payload['claims'])==1
            assert 'Không có lỗi' not in messages[1]['content']
            return {'verdicts':[dict(claim_id='C1',verdict='supported',
                reason='Diễn đạt lại đúng nguồn',unsupported_text='',
                evidence_ids=['P01:S1'])]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    await doc.audit_outline(doc.Outline.model_validate(OUTLINE),BLOCKS)
    assert len(calls)==2


async def test_approximate_number_is_supported_when_source_preserves_same_qualification(monkeypatch):
    blocks=[dict(id='P01',text='Toàn bộ số tiền gần 40 triệu đồng được ghi nhận.')]
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].items[0].text='Số tiền gần 40 triệu đồng'
    class LLM:
        async def chat_json(self,messages,**kwargs):
            if 'Xác nhận độc lập' not in messages[0]['content']:
                return {'issues':[dict(slide_number=2,field='items[0].text',
                    reason='Nguồn không có con số chính xác. Tuy nhiên gần 40 triệu là khớp, không có lỗi.')]}
            return {'verdicts':[dict(claim_id='C1',verdict='supported',
                reason='Giữ nguyên mức xấp xỉ của nguồn',unsupported_text='',evidence_ids=['P01:S1'])]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    doc.validate_outline(outline,blocks)
    await doc.audit_outline(outline,blocks)


@pytest.mark.parametrize('bad',[
    {'verdicts':[]},
    {'verdicts':[dict(claim_id='C2',verdict='supported',reason='Đúng',unsupported_text='',
                     evidence_ids=['P01:S1'])]},
    {'verdicts':[dict(claim_id='C1',verdict='supported',reason='Đúng',unsupported_text='',evidence_ids=[])]},
    {'verdicts':[dict(claim_id='C1',verdict='supported',reason='Đúng',unsupported_text='',
                     evidence_ids=['P01:S999'])]},
    {'verdicts':[dict(claim_id='C1',verdict='supported',reason='Đúng',unsupported_text='',
                     evidence_ids=['P99:S1'])]},
    {'verdicts':[dict(claim_id='C1',verdict='insufficient_evidence',reason='Sai',
                     unsupported_text='claim không tồn tại',evidence_ids=[])]},
    {'verdicts':[dict(claim_id='C1',verdict='supported',reason='Đúng',
                     unsupported_text='Hoàn thành',evidence_ids=['P01:S1'])]},
])
async def test_invalid_confirmation_is_model_error_not_document_failure(monkeypatch,bad):
    class LLM:
        async def chat_json(self,messages,**kwargs):
            if 'Xác nhận độc lập' in messages[0]['content']:return bad
            return {'issues':[dict(slide_number=2,field='items[0].text',reason='Nghi vấn')]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(ValueError) as exc:
        await doc.audit_outline(doc.Outline.model_validate(OUTLINE),BLOCKS)
    assert not isinstance(exc.value,doc.SourceMismatch)


async def test_confirmation_preserves_real_issue_and_dismisses_false_alarm(monkeypatch):
    class LLM:
        async def chat_json(self,messages,**kwargs):
            if 'Xác nhận độc lập' not in messages[0]['content']:
                return {'issues':[dict(slide_number=2,field=f,reason='Nghi vấn')
                                  for f in ['title','items[0].text']]}
            if json.loads(messages[1]['content']).get('focused_review'):
                return {'verdicts':[dict(claim_id='C1',verdict='contradicted',reason='Nguồn không ghi vượt kế hoạch',
                    unsupported_text='vượt kế hoạch',evidence_ids=[])]}
            return {'verdicts':[
                dict(claim_id='C1',verdict='contradicted',reason='Nguồn không ghi vượt kế hoạch',
                     unsupported_text='vượt kế hoạch',evidence_ids=[]),
                dict(claim_id='C2',verdict='supported',reason='Đúng',unsupported_text='',
                     evidence_ids=['P01:S1'])]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    outline=doc.Outline.model_validate(OUTLINE);outline.slides[0].title='Hoàn thành vượt kế hoạch'
    with pytest.raises(doc.SourceMismatch) as exc:await doc.audit_outline(outline,BLOCKS)
    assert len(exc.value.issues)==1
    assert exc.value.issue['verdict']=='contradicted'
    assert exc.value.issue['field']=='title'


async def test_confirmation_cannot_borrow_another_claims_source(monkeypatch):
    blocks=BLOCKS+[dict(id='P02',text='Nguồn khác, không được ý này dẫn.')]
    class LLM:
        async def chat_json(self,messages,**kwargs):
            if 'Xác nhận độc lập' not in messages[0]['content']:
                return {'issues':[dict(slide_number=2,field='items[0].text',reason='Nghi vấn')]}
            return {'verdicts':[dict(claim_id='C1',verdict='supported',reason='Đúng',unsupported_text='',
                evidence_ids=['P02:S1'])]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(ValueError,match='trích nguồn'):
        await doc.audit_outline(doc.Outline.model_validate(OUTLINE),blocks)


async def test_bad_confirmation_returns_502_without_repairing_document(environment,monkeypatch):
    from app.services.integration_errors import IntegrationError
    source_file();blocks=doc.read_source('upload:source.docx');calls=[]
    class LLM:
        async def chat_json(self,messages,**kwargs):
            system=messages[0]['content'];calls.append(system)
            if 'Xác nhận độc lập' in system:return {'verdicts':[]}
            if 'Kiểm chứng dàn ý' in system:
                return {'issues':[dict(slide_number=2,field='items[0].text',reason='Nghi vấn')]}
            value=json.loads(json.dumps(OUTLINE))
            value['slides'][0]['source_ids']=[blocks[0]['id']]
            value['slides'][0]['items'][0]['source_ids']=[blocks[0]['id']]
            return value
    monkeypatch.setattr(doc,'get_llm',LLM)
    with pytest.raises(IntegrationError) as exc:await doc.prepare('upload:source.docx','Tạo slide')
    assert exc.value.status==502 and exc.value.code=='MODEL_ERROR'
    assert not any('Sửa cục bộ' in c for c in calls)


async def test_literal_identifier_false_alarm_gets_anchored_recheck(monkeypatch):
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].items[0].text='Quyết định số 08/QĐ-BTL'
    blocks=[dict(id='P01',text='Số: 08/QĐ-BTL. Ngày ban hành 25 tháng 11 năm 2026.')]
    calls=[]
    class LLM:
        async def chat_json(self,messages,**kwargs):
            payload=json.loads(messages[1]['content']);calls.append(payload)
            if 'Xác nhận độc lập' not in messages[0]['content']:
                return {'issues':[dict(slide_number=2,field='items[0].text',reason='Không có số hiệu')]}
            assert payload['literal_anchors']['C1']==[
                dict(evidence_id='P01:S1',identifier='08/QĐ-BTL')]
            supported=payload['recheck_literal_evidence']
            return {'verdicts':[dict(claim_id='C1',verdict='supported' if supported else 'insufficient_evidence',
                reason='Đã đối chiếu' if supported else 'Không có số hiệu',
                unsupported_text='' if supported else 'Quyết định số 08/QĐ-BTL',
                evidence_ids=['P01:S1'] if supported else [])]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    await doc.audit_outline(outline,blocks)
    assert len(calls)==3


async def test_literal_identifier_does_not_approve_unsupported_status(monkeypatch):
    payload=dict(claims=[dict(slide_number=2,field='items[0].text',
        text='Đã hoàn thành Quyết định số 08/QĐ-BTL',source_ids=['T00'])],
        evidence={'T00':'Số: 08/QĐ-BTL. Chưa hoàn thành.'})
    class LLM:
        async def chat_json(self,messages,**kwargs):
            return {'verdicts':[dict(claim_id='C1',verdict='contradicted',reason='Chưa hoàn thành',
                unsupported_text='Đã hoàn thành Quyết định số 08/QĐ-BTL',evidence_ids=['T00:S2'])]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    failures=await doc.confirm_audit_candidates(payload,[doc.AuditIssue(
        slide_number=2,field='items[0].text',reason='Sai trạng thái')])
    assert len(failures)==1 and failures[0]['verdict']=='contradicted'


def test_item_and_table_audit_include_slide_context():
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].title='Phương hướng 2027'
    claims=doc.audit_claims(outline,BLOCKS)['claims']
    assert claims[2]['slide_scope']['title']=='Phương hướng 2027'
    outline.slides[0].items=[]
    outline.slides[0].columns=['Nhiệm vụ'];outline.slides[0].rows=[['Khắc phục']]
    assert doc.audit_claims(outline,BLOCKS)['claims'][2]['slide_scope']['rows']==[['Khắc phục']]


def test_public_validation_does_not_expose_model_reason():
    from app.services.integration_errors import IntegrationError
    with pytest.raises(IntegrationError) as exc:
        doc.validation_failed([dict(type='unsupported_claim',slide_number=6,field='items[2].text',
            reason='Nguồn 明确指出 chưa hoàn thành',verdict='contradicted',
            unsupported_text='xử lý dứt điểm')])
    assert exc.value.status==422
    assert '明确指出' not in str(exc.value)+json.dumps(exc.value.details,ensure_ascii=False)
    assert 'mâu thuẫn' in exc.value.message
    assert exc.value.details['issues'][0]['unsupported_text']=='xử lý dứt điểm'


async def test_title_year_repairs_citation_without_removing_year(environment,monkeypatch):
    blocks=[dict(id='P12',kind='paragraph',text='Phương hướng năm 2027'),
            dict(id='P14',kind='paragraph',text='Bổ sung nhân lực an toàn thông tin.')]
    outline=doc.Outline.model_validate(OUTLINE)
    outline.slides[0].title='Phương hướng 2027: Bổ sung nhân lực'
    outline.slides[0].source_ids=['P14']
    outline.slides[0].items[0].text='Bổ sung nhân lực an toàn thông tin'
    outline.slides[0].items[0].source_ids=['P14']
    with pytest.raises(doc.SourceMismatch) as exc:doc.validate_outline(outline,blocks)
    assert exc.value.issue['numbers']==['2027']
    class LLM:
        async def chat_json(self,messages,**kwargs):
            assert 'Không chỉ xóa năm' in messages[0]['content']
            return {'changes':[dict(slide_number=2,field='source_ids',value=['P12','P14'])]}
    monkeypatch.setattr(doc,'get_llm',LLM)
    fixed=doc.Outline.model_validate(await doc.repair_outline(outline.model_dump(),blocks,exc.value.issues))
    doc.validate_outline(fixed,blocks)
    assert fixed.slides[0].title==outline.slides[0].title
    assert fixed.slides[0].items==outline.slides[0].items


async def test_purpose_paraphrase_gets_focused_context_review(monkeypatch):
    calls=[]
    class Model:
        async def chat_json(self,messages,**kwargs):
            payload=json.loads(messages[1]['content']);calls.append(payload)
            assert 'mục tiêu đã đạt' in messages[0]['content']
            supported=payload.get('focused_review')
            return {'verdicts':[dict(claim_id='C1',verdict='supported' if supported else 'insufficient_evidence',
                reason='Diễn đạt mục tiêu trực tiếp' if supported else 'Cần đối chiếu mục tiêu',
                unsupported_text='' if supported else 'để nâng cao năng lực',
                evidence_ids=['P12:S1'] if supported else [])]}
    monkeypatch.setattr(doc,'get_llm',Model)
    payload=dict(claims=[dict(slide_number=5,field='items[0].text',text='Tổ chức huấn luyện để nâng cao năng lực',
        source_ids=['P12'],slide_scope={'title':'Kế hoạch huấn luyện'})],
        evidence={'P12':'Kế hoạch bồi dưỡng năng lực cho cán bộ.'})
    issues=await doc.confirm_audit_candidates(payload,[doc.AuditIssue(slide_number=5,field='items[0].text',reason='Nghi vấn')])
    assert issues==[] and len(calls)==2


async def test_repair_removes_only_flagged_trailing_purpose_then_revalidates(monkeypatch):
    outline=doc.Outline.model_validate(OUTLINE).model_dump()
    outline['slides'][0]['items'][0]['text']='Tổ chức tập huấn sử dụng phần mềm để nâng cao năng lực.'
    monkeypatch.setattr(doc,'get_llm',lambda:pytest.fail('Exact trailing adjunct needs no generative rewrite'))
    issue=dict(type='unsupported_claim',slide_number=2,field='items[0].text',unsupported_text='để nâng cao năng lực')
    fixed=await doc.repair_outline(outline,BLOCKS,[issue])
    assert fixed['slides'][0]['items'][0]['text']=='Tổ chức tập huấn sử dụng phần mềm.'
    assert fixed['slides'][0]['items'][0]['source_ids']==['P01']
    assert outline['slides'][0]['items'][0]['text'].endswith('để nâng cao năng lực.')
    # Repair supplies a candidate, never proof: subsequent audit can still reject it.
    class Reject:
        async def chat_json(self,messages,**kwargs):
            return audit_reply(messages,[dict(slide_number=2,field='items[0].text',reason='Nguồn không có tập huấn')])
    monkeypatch.setattr(doc,'get_llm',Reject)
    with pytest.raises(doc.SourceMismatch):await doc.audit_outline(doc.Outline.model_validate(fixed),BLOCKS)
