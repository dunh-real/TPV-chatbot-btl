"""Materialize palette colours in Presenton UI; deck.theme alone cannot recolour literals."""
import re


def rgb(value):
    if not isinstance(value,str):return None
    value=value.lstrip('#')
    if not re.fullmatch('[0-9A-Fa-f]{6}',value):return None
    return tuple(int(value[i:i+2],16)/255 for i in (0,2,4))


def luminance(value):
    channels=rgb(value) or (0,0,0)
    linear=[c/12.92 if c<=.04045 else ((c+.055)/1.055)**2.4 for c in channels]
    return sum(c*w for c,w in zip(linear,(.2126,.7152,.0722)))


def contrast(a,b):
    x,y=sorted((luminance(a),luminance(b)))
    return (y+.05)/(x+.05)


def text_color(background,preferred,palette):
    if contrast(background,preferred)>=4.5:return preferred
    return max((palette['background_text'],palette['primary_text'],'#FFFFFF','#0F172A'),
               key=lambda color:contrast(background,color))


def _box(element):
    if element.get('points'):
        xs=[p['x'] for p in element['points']];ys=[p['y'] for p in element['points']]
        return min(xs),min(ys),max(xs),max(ys)
    pos=element.get('position') or {};size=element.get('size') or {}
    x,y=pos.get('x',0),pos.get('y',0)
    return x,y,x+size.get('width',0),y+size.get('height',0)


def _contains(background,element):
    x,y,xx,yy=_box(element);a,b,aa,bb=_box(background)
    return aa>a and bb>b and a<=(x+xx)/2<=aa and b<=(y+yy)/2<=bb


def apply_ui_theme(ui,palette):
    """Update presentation styles only. Leave text, source notes and chart/image data intact."""
    def fill_role(element):
        fill=element.get('fill')
        if not isinstance(fill,dict) or rgb(fill.get('color')) is None:return None
        old=rgb(fill['color']);name=element.get('name','')
        colourful=max(old)-min(old)>.12
        if colourful or luminance(fill['color'])<.2:
            role='accent' if element.get('shape')=='ellipse' or any(k in name for k in ('badge','accent')) else 'primary'
        else:role='card'
        fill['color']=palette[role]
        return fill['color']

    def font(holder,background,role=None):
        value=holder.get('font')
        if not isinstance(value,dict):
            value={}
            holder['font']=value
        old=rgb(value.get('color'))
        preferred=palette['background_text']
        if old:
            if max(old)-min(old)>.12:preferred=palette['primary']
            elif .1<luminance(value['color'])<.6:preferred=palette['muted']
        if role:preferred=palette[role]
        value['color']=text_color(background,preferred,palette)

    def visit(element,background):
        if not isinstance(element,dict):return
        kind=element.get('type')
        own=fill_role(element)
        current=own or background
        stroke=element.get('stroke')
        if isinstance(stroke,dict) and rgb(stroke.get('color')):stroke['color']=palette['stroke']
        if kind=='table':
            for header,cells in [(True,element.get('columns',[])),*[(False,r) for r in element.get('rows',[])]]:
                for cell in cells:
                    bg=palette['primary' if header else 'card']
                    cell['color']={**(cell.get('color') or {}),'color':bg}
                    font(cell,bg)
                    for run in cell.get('runs',[]):font(run,bg)
                    for border in (cell.get('borders') or {}).values():
                        if isinstance(border,dict):border['color']=palette['stroke']
        else:
            if kind in {'text','text-list'}:
                name=element.get('name','')
                role='accent' if 'badge' in name else 'primary' if any(k in name for k in ('heading','title','headline')) else None
                font(element,current,role)
                for run in element.get('runs',[]):font(run,current,role)
            children=element.get('children') or ([element['child']] if element.get('child') else [])
            siblings(children,current)

    def siblings(elements,background):
        layers=[]
        for element in elements:
            if not isinstance(element,dict):continue
            below=next((e['fill']['color'] for e in reversed(layers) if _contains(e,element)),background)
            visit(element,below)
            fill=element.get('fill') or {}
            if rgb(fill.get('color')) and fill.get('opacity',1)>=.5:
                layers.append(element)

    # SlideLayout has no canvas-background field. An explicit first component renders
    # the same background in Presenton's editor and PPTX exporter.
    ui['components']=[c for c in ui['components'] if c['id']!='tpv_theme_background']
    for component in ui['components']:siblings(component['elements'],palette['background'])
    ui['components'].insert(0,dict(id='tpv_theme_background',description='Theme canvas background',
        position={'x':0,'y':0},elements=[dict(type='container',position={'x':0,'y':0},
        size={'width':1280,'height':720},fill={'color':palette['background'],'opacity':1}),
        dict(type='container',position={'x':0,'y':0},size={'width':1280,'height':6},
             fill={'color':palette['accent'],'opacity':1})]))


def apply_pptx_theme(content,palette):
    """Normalize exporter-generated fills (notably table cells) to the same UI palette.

    Presenton can replace table cell styles with its default blue/grey during export.
    Raster images and chart colours stay untouched. Text and notes are never changed.
    """
    from io import BytesIO
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.dml import MSO_FILL_TYPE, MSO_COLOR_TYPE
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    deck=Presentation(BytesIO(content))
    known={v.upper() for v in palette.values()}
    def hex_color(color):
        return '#'+str(color.rgb) if color.type==MSO_COLOR_TYPE.RGB else None
    def set_rgb(color,value):color.rgb=RGBColor.from_string(value.lstrip('#'))
    def solid(fill):
        return hex_color(fill.fore_color) if fill.type==MSO_FILL_TYPE.SOLID else None
    def mapped_fill(color,shape):
        if color.upper() in known:return color
        channels=rgb(color)
        if max(channels)-min(channels)>.12 or luminance(color)<.2:return palette['primary']
        if shape.width>=deck.slide_width*.9 and shape.height>=deck.slide_height*.9:return palette['background']
        return palette['card']
    def shapes(items,background):
        layers=[]
        for shape in items:
            if shape.shape_type==MSO_SHAPE_TYPE.PICTURE:continue
            if shape.shape_type==MSO_SHAPE_TYPE.GROUP:
                shapes(shape.shapes,background);continue
            x,y=shape.left+shape.width/2,shape.top+shape.height/2
            bg=next((color for left,top,right,bottom,color in reversed(layers)
                     if left<=x<=right and top<=y<=bottom),background)
            if hasattr(shape,'fill'):
                old=solid(shape.fill)
                if old:
                    bg=mapped_fill(old,shape);set_rgb(shape.fill.fore_color,bg)
                    layers.append((shape.left,shape.top,shape.left+shape.width,shape.top+shape.height,bg))
            if hasattr(shape,'line'):
                old=solid(shape.line.fill)
                if old:set_rgb(shape.line.color,palette['stroke'])
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    for font in [paragraph.font,*(r.font for r in paragraph.runs)]:
                        old=hex_color(font.color)
                        preferred=old if old and old.upper() in known else palette['background_text']
                        set_rgb(font.color,text_color(bg,preferred,palette))
    for slide in deck.slides:shapes(slide.shapes,palette['background'])
    output=BytesIO();deck.save(output);return output.getvalue()
