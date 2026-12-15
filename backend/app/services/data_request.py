"""Deterministic request boundaries and trusted query-time metadata for BE data."""
from datetime import datetime
import re
import unicodedata
from zoneinfo import ZoneInfo
from app.services.integration_errors import IntegrationError


def normalized(text):
    text=unicodedata.normalize('NFD',text.casefold().replace('đ','d').replace('_',' '))
    return ' '.join(''.join(c for c in text if not unicodedata.combining(c)).split())


def query_time():
    return datetime.now(ZoneInfo('Asia/Ho_Chi_Minh'))


SENSITIVE={
    'CCCD/giấy tờ định danh':r'\b(?:cccd|cmnd|can cuoc|identity\s*number|citizenid|ho chieu|passportnumber)\b',
    'tài khoản ngân hàng':r'\b(?:tai khoan ngan hang|so tai khoan|bank\s*account(?:\s*number)?|bankname)\b',
    'mã số thuế':r'\b(?:ma so thue|tax\s*code|personaltaxcode)\b',
    'địa chỉ cá nhân':r'\b(?:dia chi|permanentaddress|currentaddress|address)\b',
    'dân tộc':r'\b(?:dan toc|ethnicid)\b',
    'mật khẩu/bí mật đăng nhập':r'\b(?:mat khau|password|securitystamp|signintoken|passwordresetcode)\b',
    'liên hệ/ngày sinh cá nhân':r'\b(?:ngay sinh|dateofbirth|dob|so dien thoai|mobilephone|personalemail|workemail)\b',
    'nội dung chat của người dùng':r'\b(?:noi dung (?:cac )?(?:cuoc )?chat|lich su chat|hoi thoai|tin nhan (?:chat|cua nguoi)|aichatmessages)\b',
}


def requested_clauses(question):
    clauses=re.split(r'[,;.\n]|\b(?:nhung|tuy nhien|thay vao do)\b',normalized(question))
    exclude=False
    for clause in clauses:
        clause=clause.strip()
        if not clause:continue
        if re.match(r'^(?:khong (?:can )?(?:lay|doc|hien thi|liet ke|su dung|bao gom)|loai bo|ngoai tru)\b',clause):
            exclude=True;continue
        if re.search(r'\b(?:hay|lay|liet ke|thong ke|tong hop|cho toi|chi can|hien thi)\b',clause):exclude=False
        if not exclude:yield clause


def guard_request(question,tenant_id,*,allow_assets=False):
    clauses=list(requested_clauses(question));text=' '.join(clauses)
    denied=[label for label,pattern in SENSITIVE.items() if re.search(pattern,text)]
    if denied:
        raise IntegrationError('PERMISSION_DENIED','Không được phép truy xuất các trường/dữ liệu: '+', '.join(denied),403)
    if not allow_assets and re.search(r'\b(?:tai san|trang thiet bi|thiet bi|asm\s+assets|asm\s+assetcategories)\b',text):
        raise IntegrationError('NO_CONTEXT','Nguồn CSDL chưa hỗ trợ dữ liệu tài sản/trang thiết bị; hãy tách phần nhân sự hoặc cung cấp tài liệu về trang thiết bị',422)
    scope=re.sub(r'[^\w\s]',' ',text);scope=' '.join(scope.split())
    other=re.search(r'\b(?:tenant|thue bao)\s+khac\b|\btat ca (?:cac )?(?:tenant|thue bao)\b',scope)
    requested=re.findall(r'\b(?:tenant|thue bao)\s*(?:id\s*)?(\d+)\b',scope)
    if other or any(int(value)!=tenant_id for value in requested):
        raise IntegrationError('PERMISSION_DENIED',f'Chỉ có quyền đọc dữ liệu của đơn vị hiện tại (tenant {tenant_id}); không được truy vấn tenant khác',403)


def preflight_be_data_request(question):
    from app.core.config import get_settings
    from app.core.context import current_principal
    cfg=get_settings();who=current_principal()
    if cfg.knowledge_sync_enabled and cfg.erp_database_url.startswith('postgresql') and who.access and type(who.tenant_id) is int:
        guard_request(question,who.tenant_id)


# Match calendar expressions, not arbitrary business numbers in titles.
CALENDAR=re.compile(r'(?:(?:ngay\s+)?(?P<day>\d{1,2})/(?P<dm>\d{1,2})/(?P<dy>20\d{2})|'
    r'(?:thang\s+)?(?P<month>\d{1,2})(?:/|\s+nam\s+)(?P<my>20\d{2})|'
    r'(?P<ym>20\d{2})-(?P<mm>\d{2})|nam\s+(?P<year>20\d{2}))')


def calendar_key(match):
    d=match.groupdict()
    try:
        if d['day']:
            value=datetime(int(d['dy']),int(d['dm']),int(d['day']))
            return ('day',value.year,value.month,value.day)
        if d['year']:return ('year',int(d['year']))
        year=int(d['my'] or d['ym']);month=int(d['month'] or d['mm'])
        datetime(year,month,1)
        return ('month',year,month)
    except ValueError:return None


def calendar_masked_text(text,request,observed):
    allowed={calendar_key(m) for m in CALENDAR.finditer(normalized(request))}
    allowed.add(('day',observed.year,observed.month,observed.day))
    if re.search(r'\b(?:hien tai|hom nay|bay gio)\b',normalized(request)):
        allowed|={('day',observed.year,observed.month,observed.day),('month',observed.year,observed.month),('year',observed.year)}
    return CALENDAR.sub(lambda m:'' if calendar_key(m) in allowed and calendar_key(m) else m.group(),normalized(text))


def title_has_unbound_numbers(title,request,observed):
    return bool(re.search(r'\d',calendar_masked_text(title,request,observed)))


def sql_time_question(question,observed):
    """Current-month stock counts are observed now, never a month-end snapshot.

    Event/flow questions retain their requested time window verbatim.
    """
    text=normalized(question);match=CALENDAR.search(text)
    event=re.search(r'\b(?:tuyen moi|tuyen dung|vao lam|nghi viec|bien dong|dieu chuyen|thay doi|tang giam|phat sinh|bo nhiem)\b',text)
    key=calendar_key(match) if match else None
    current_period=key in {('month',observed.year,observed.month),('year',observed.year)}
    current=(not event and (match is None or current_period or re.search(r'\b(?:hien tai|hom nay|bay gio)\b',text)))
    if current_period and current:
        if key[0]=='month':
            m,y=key[2],key[1]
            question=re.sub(rf'(?i)(?:tháng\s+)?0?{m}(?:\s*/\s*|\s+năm\s+){y}|{y}-0?{m}\b',' ',question)
        else:question=re.sub(rf'(?i)năm\s+{key[1]}',' ',question)
    if current:
        question=question.strip()+'\nThống kê dữ liệu hiện tại tại thời điểm truy vấn '+observed.isoformat()+'. Không phải số liệu chốt cuối kỳ.'
    else:question+='\nThời điểm thực hiện truy vấn: '+observed.isoformat()+'. Giữ đúng kỳ sự kiện được yêu cầu; không suy cơ cấu lịch sử từ danh sách hiện tại.'
    return question+' Chức danh được hiểu là chức vụ trong danh mục WorkPosition.'
