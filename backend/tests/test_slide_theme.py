from copy import deepcopy
import json
from pathlib import Path
import pytest
from app.documents.slide_theme import apply_ui_theme,contrast
from app.documents import slide_deck as sd


@pytest.mark.parametrize('name',list(sd.THEME_PRESETS))
def test_theme_styles_background_text_cards_and_tables_without_changing_content(name):
    colors=sd.THEME_PRESETS[name]['colors']
    elements=[
        {'type':'container','size':{'width':300,'height':200},'fill':{'color':'#000000'}},
        {'type':'text','position':{'x':10,'y':10},'size':{'width':100,'height':30},
         'font':{'color':'#000000'},'runs':[{'text':'Số 12 [P01]','font':{'color':'#000000'}}]},
        {'type':'vector','shape':'ellipse','points':[{'x':10,'y':100},{'x':40,'y':130}],
         'fill':{'color':'#213EBB'}},
        {'type':'table','columns':[{'runs':[{'text':'Cột'}]}],
         'rows':[[{'runs':[{'text':'12'}]}]]},
        {'type':'image','data':'/app_data/chart.png'},
    ]
    ui={'components':[{'id':'body','elements':deepcopy(elements)}]}
    apply_ui_theme(ui,colors)
    assert ui['components'][0]['elements'][0]['fill']['color']==colors['background']
    body=ui['components'][1]['elements']
    assert body[0]['fill']['color']==colors['primary']
    assert contrast(body[0]['fill']['color'],body[1]['font']['color'])>=4.5
    assert body[1]['runs'][0]['text']=='Số 12 [P01]'
    assert body[2]['fill']['color']==colors['accent']
    assert body[3]['columns'][0]['color']['color']==colors['primary']
    assert contrast(colors['primary'],body[3]['columns'][0]['font']['color'])>=4.5
    assert body[-1]==elements[-1]


@pytest.mark.parametrize('theme',['executive_dark','emerald'])
def test_build_slide_keeps_template_immutable_and_notes_and_content(theme):
    template=json.loads((Path(__file__).parent/'fixtures/presenton_momentum_template.json').read_text())
    before=deepcopy(template)
    outline={'title':'Test','slides':[{'title':'Nội dung','items':[
        {'text':'Dữ kiện 12 nhiệm vụ.','source_ids':['P01']}],'source_ids':['P01'],'rows':[],'columns':[]}]}
    sources=[{'id':'P01','text':'Dữ kiện 12 nhiệm vụ.'}]
    plan=sd.chuyen_template(sd.build_document_plan(outline,sources),'momentum')
    plain,_=sd.build_slide(plan[1],1,'test',template,{})
    slide,_=sd.build_slide(plan[1],1,'test',template,{},theme=theme)
    assert template==before
    assert slide['speaker_note']==plain['speaker_note']
    assert all(slide['content'][k]==v for k,v in plain['content'].items())
    assert sd.THEME_PRESETS[theme]['colors']['background'] in json.dumps(slide['ui'])


def test_theme_metadata_includes_accent_and_muted():
    colors=sd.theme_cho('momentum',{'colors':{}},'emerald')['colors']
    assert colors['accent']=='#0D9488' and colors['muted']=='#4B5563'


def test_export_normalization_corrects_table_defaults_and_preserves_text_notes_and_images():
    from io import BytesIO
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches
    from app.documents.slide_theme import apply_pptx_theme
    deck=Presentation();slide=deck.slides.add_slide(deck.slide_layouts[6])
    shape=slide.shapes.add_shape(MSO_SHAPE.RECTANGLE,0,0,Inches(3),Inches(1))
    shape.fill.solid();shape.fill.fore_color.rgb=RGBColor.from_string('33BFF2')
    shape.text='Hoàn thành 12 nhiệm vụ [P01]'
    slide.notes_slide.notes_text_frame.text='Nguồn P01: Hoàn thành 12 nhiệm vụ.'
    from PIL import Image
    image=BytesIO();Image.new('RGB',(2,2),'red').save(image,format='PNG');image.seek(0)
    slide.shapes.add_picture(image,Inches(4),0,Inches(1),Inches(1))
    before=BytesIO();deck.save(before)
    fixed=Presentation(BytesIO(apply_pptx_theme(before.getvalue(),sd.THEME_PRESETS['emerald']['colors'])))
    changed=fixed.slides[0].shapes[0]
    assert str(changed.fill.fore_color.rgb)=='047857'
    assert changed.text==shape.text
    assert fixed.slides[0].shapes[1].image.blob==image.getvalue()
    assert fixed.slides[0].notes_slide.notes_text_frame.text==slide.notes_slide.notes_text_frame.text
    assert contrast('#047857','#'+str(changed.text_frame.paragraphs[0].runs[0].font.color.rgb))>=4.5
