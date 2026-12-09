from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from pptx import Presentation
from app.schemas.presentations import PresentationRequest
from app.documents import slide_deck as sd
from app.agents.nodes import presentation as renderer


@pytest.mark.asyncio
@pytest.mark.parametrize('font',[None,'','Roboto'])
async def test_api_forwards_style_without_changing_source(monkeypatch,font):
    from app.api import presentations as api
    call=AsyncMock(return_value={'request':'slide'})
    monkeypatch.setattr(api,'run_presentation_workflow',call)
    await api.create(PresentationRequest(request='slide',nguon='tai_lieu',file_id='upload:doc',
                                       template='pulse',theme='executive_dark',font=font))
    kwargs=call.call_args.kwargs
    assert kwargs['nguon']=='tai_lieu' and kwargs['file_id']=='upload:doc'
    assert kwargs['template']=='pulse' and kwargs['theme']=='executive_dark'
    assert ('font' in kwargs)==(font is not None)
    if font is not None:assert kwargs['font']==font


@pytest.mark.parametrize('theme',list(sd.THEME_PRESETS))
def test_theme_preserves_template_and_original(theme):
    original={'colors':{'custom':'#123456'}}
    saved=deepcopy(original)
    changed=sd.theme_cho('modern',original,theme)
    assert original==saved and changed['colors']['custom']=='#123456'
    assert changed['colors']['background']==sd.THEME_PRESETS[theme]['colors']['background']


@pytest.mark.asyncio
async def test_slide_template_does_not_collide_with_business_template(monkeypatch):
    from app.agents.graph import run_presentation_workflow
    from app.agents.nodes import presentation_document
    captured={}
    monkeypatch.setattr(presentation_document,'prepare',AsyncMock(return_value=({'title':'test','slides':[]},[])))
    async def render(state):
        captured.update(state)
        return {'output_path':''}
    monkeypatch.setattr(renderer,'render_node',render)
    monkeypatch.setattr(renderer,'verify_node',AsyncMock(return_value={}))
    await run_presentation_workflow.__wrapped__('test',nguon='tai_lieu',file_id='upload:doc',template='pulse',font='')
    assert captured['slide_template']=='pulse' and captured['font']==''
    assert 'template' not in captured


@pytest.mark.asyncio
async def test_fallback_honors_explicit_font(tmp_path):
    state={'document_outline':{'title':'Test','slides':[{'title':'Title','source_ids':['P01'],
        'items':[{'text':'Text','source_ids':['P01']}],'rows':[],'columns':[]}]},
        'sources':[],'params':{},'font':'Roboto','theme':'executive_dark'}
    result=await renderer._render_local(state,tmp_path/'test.pptx',RuntimeError('offline'))
    pptx=Presentation(result['output_path'])
    fonts=[run.font.name for slide in pptx.slides for shape in slide.shapes if shape.has_text_frame
           for paragraph in shape.text_frame.paragraphs for run in paragraph.runs]
    assert fonts and set(fonts)=={'Roboto'}
