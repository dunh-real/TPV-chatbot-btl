"""Local slide option catalogue shared by discovery, validation and rendering."""
import re
from app.core.config import get_settings
from app.documents.slide_deck import THEME_PRESETS
from app.services.integration_errors import IntegrationError

ID_PATTERN = re.compile(r'[A-Za-z0-9 _.\-]{0,100}\Z')
TEMPLATES = (
    ('modern', 'Hiện đại', 'Bố cục sáng, phù hợp báo cáo.'),
    ('momentum', 'Momentum', 'Bố cục gọn, biểu đồ kèm điểm nổi bật.'),
    ('pulse', 'Pulse', 'Nền sáng, thanh bên xanh navy.'),
    ('civic', 'Civic', 'Bố cục tối giản cho báo cáo.'),
)


def catalogue():
    cfg = get_settings()
    templates = [dict(id=key, label=label, description=description) for key,label,description in TEMPLATES]
    fonts = [dict(id='',label='Theo mẫu thiết kế'),dict(id='Roboto',label='Roboto'),
             dict(id='Times New Roman',label='Times New Roman')]
    default_font = cfg.presenton_font
    if not ID_PATTERN.fullmatch(default_font):
        raise IntegrationError('CONFIG_INVALID','Font mặc định chưa được cấu hình hợp lệ',503)
    if default_font not in {f['id'] for f in fonts}:
        fonts.append(dict(id=default_font,label=default_font))
    if cfg.presenton_template not in {t['id'] for t in templates}:
        raise IntegrationError('CONFIG_INVALID','Mẫu slide mặc định chưa nằm trong danh mục hỗ trợ',503)
    themes = [dict(id=key,label=preset['label'],colors=[preset['colors'][c] for c in
              ('primary','background','accent')]) for key,preset in THEME_PRESETS.items()]
    return dict(templates=templates,themes=themes,fonts=fonts,
                defaults=dict(template=cfg.presenton_template,theme='corporate',font=default_font))


def validate_option(name, value):
    if value is None:
        return value
    labels = {'template':'Mẫu slide','theme':'Bảng màu','font':'Font chữ'}
    if not isinstance(value,str) or not ID_PATTERN.fullmatch(value):
        raise IntegrationError('INVALID_REQUEST',f'{labels[name]} không hợp lệ: ID tối đa 100 ký tự, chỉ gồm chữ không dấu, số, dấu cách, _, . hoặc -',422)
    entries = catalogue()[{'template':'templates','theme':'themes','font':'fonts'}[name]]
    if value not in {item['id'] for item in entries}:
        raise IntegrationError('INVALID_REQUEST',f'{labels[name]} không được hỗ trợ. Hãy chọn ID từ GET /api/presentations/options',422)
    return value


def resolve_options(template=None,theme=None,font=None):
    values=dict(template=template,theme=theme,font=font)
    defaults=catalogue()['defaults']
    return {name:defaults[name] if value is None else validate_option(name,value)
            for name,value in values.items()}
