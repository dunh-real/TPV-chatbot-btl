import pytest
from app.schemas.reports import DraftResponse
from app.services.draft_status import describe_result


def test_missing_template_reason_in_api_schema():
    result=DraftResponse(request='Báo cáo',missing_input=['Mẫu SQL và phiên bản đang công bố'])
    assert result.incomplete and result.reason_code=='MISSING_INPUT'
    assert result.missing_input[0] in result.reason
    assert result.sources==[]


def test_success_has_no_incomplete_reason():
    result=DraftResponse(request='Báo cáo',output_path='report.docx')
    assert not result.incomplete and result.reason==''


@pytest.mark.parametrize('result',[
    {'error':'Thiếu nguồn'},
    {'incomplete':True},
    {'missing_input':['người ký']},
])
def test_incomplete_result_always_has_reason(result):
    value=describe_result(result)
    assert value['incomplete'] and value['reason'] and value['reason_code']
    assert all(value[k]==v for k,v in result.items())


def test_optional_content_missing_is_incomplete_even_with_empty_missing_input():
    result=describe_result({'missing_input':[],'field_results':[
        {'id':'content','label':'Nội dung','kind':'narrative','status':'missing'}]})
    assert result['incomplete'] and result['reason_code']=='UNRESOLVED_FIELDS'
    assert 'Nội dung' in result['reason']


def test_optional_input_missing_does_not_invalidate_verified_content():
    result=describe_result({'field_results':[
        {'id':'signer','kind':'input','status':'missing'},
        {'id':'content','kind':'narrative','status':'verified'}]})
    assert not result['incomplete']
