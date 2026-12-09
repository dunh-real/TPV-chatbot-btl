"""Consistent incomplete-result diagnostics for direct responses and task polling."""


def describe_result(value):
    result = dict(value)
    missing = result.get('missing_input') or []
    error = result.get('error') or ''
    incomplete = bool(result.get('incomplete') or missing or error)
    reason = result.get('reason') or ''
    code = result.get('reason_code') or ''
    if incomplete and not reason:
        if missing:
            reason = 'Chưa thể hoàn tất báo cáo. Cần bổ sung: ' + '; '.join(str(v) for v in missing)
            code = 'MISSING_INPUT'
        elif error:
            reason, code = str(error), 'WORKFLOW_ERROR'
        else:
            reason, code = 'Báo cáo chưa hoàn tất; cần kiểm tra nguồn dữ liệu và thông tin đầu vào.', 'INCOMPLETE'
    result.update(incomplete=incomplete, reason=reason, reason_code=code)
    return result
