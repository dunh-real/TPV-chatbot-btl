"""Pipeline discovery nội bộ: model gọi tool khám phá, sinh SQL, kiểm tra và sửa lỗi."""
from __future__ import annotations

import json
import re
import time
from openai import APIConnectionError, APITimeoutError, APIStatusError

ACCURACY_RULES = """
Resolve source entities, time boundaries, grouping, aggregation units and join cardinality.
COUNT rows differs from SUM quantities. Preserve real zero, NULL and unassigned groups.
Aggregate one-to-many branches separately to avoid multiplying totals. Never invent identifiers.
Return one complete read-only T-SQL SELECT, optionally WITH/CTEs, in one sql code block.
If the authorized schema cannot answer the business question, return ONLY {"status":"no_data"}; never substitute unrelated data.
"""


def tool_schemas(catalog):
    tables = {"tables": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 8}}
    specs = [
        ("describe_tables", "Inspect authorized columns, types and primary keys.", tables, ["tables"]),
        ("get_relations", "Inspect declared foreign keys between authorized tables.", tables, ["tables"]),
        ("validate_sql", "Validate read-only SQL and table/column/tenant policy without executing it.",
         {"sql": {"type": "string"}}, ["sql"]),
    ]
    if catalog.lookup_columns:
        specs.append(("lookup_values", "Look up catalog values ONLY in: " + ", ".join(sorted(catalog.lookup_columns)),
            {"table": {"type": "string"}, "column": {"type": "string"}, "search": {"type": "string"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, ["table", "column"]))
    return [{"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False}}} for name, description, properties, required in specs]


class NoSuitableSchema(ValueError):
    """Explicit model abstention: no matching authorized business source."""


class SQLFormatError(ValueError):
    """Phản hồi cần được model gộp lại thành một khối SQL."""


def extract_sql(content):
    from app.services.llm import strip_reasoning
    content=strip_reasoning(content or '')
    try:
        value = json.loads((content or '').strip())
    except (ValueError, TypeError):
        value = None
    if isinstance(value, dict) and value.get('status') == 'no_data':
        raise NoSuitableSchema('Không có dữ liệu phù hợp')
    if isinstance(value,dict) and isinstance(value.get('sql'),str):
        content=value['sql']
    blocks = re.findall(r"```(?:sql|tsql|postgresql|postgres|pgsql)?\s*\n(.*?)```", content or "", re.I | re.S)
    if len(blocks) > 1:
        raise SQLFormatError("Model trả nhiều khối SQL")
    result=(blocks[0] if blocks else content or "").strip()
    if not result:raise SQLFormatError('Model chưa trả câu SQL hoàn chỉnh')
    return result


class DiscoveryPipeline:
    """Chỉ dùng executor được cấp; pipeline không có đường thực thi SQL trực tiếp."""
    def __init__(self, client, catalog, executor, model, system_prompt, *, max_repairs=2,
                 max_tool_rounds=4, max_tool_calls=12, max_tokens=8192, timeout=180):
        self.client, self.catalog, self.executor = client, catalog, executor
        self.model, self.system_prompt = model, system_prompt
        self.max_repairs, self.max_tool_rounds = max_repairs, max_tool_rounds
        self.max_tool_calls, self.max_tokens, self.timeout = max_tool_calls, max_tokens, timeout
        self.tool_log, self.attempts, self.calls = [], [], 0

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Text-to-SQL hết thời gian xử lý")
        return remaining

    def generate(self, messages):
        tools = tool_schemas(self.catalog)
        for round_no in range(self.max_tool_rounds + 1):
            request = {"model": self.model, "temperature": 0, "messages": list(messages),
                       "max_tokens": self.max_tokens, "timeout": self.remaining(),
                       "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
            allow_tools = round_no < self.max_tool_rounds and len(self.tool_log) < self.max_tool_calls
            if allow_tools:
                request.update(tools=tools, tool_choice="auto", parallel_tool_calls=False)
            self.calls += 1
            choice = self.client.chat.completions.create(**request).choices[0]
            if choice.finish_reason == "length":
                raise ValueError("SQL bị cắt do hết token; không được thực thi")
            message = choice.message
            calls = message.tool_calls or []
            if not calls:
                messages.append({"role": "assistant", "content": message.content or ""})
                return extract_sql(message.content)
            if not allow_tools or len(calls) > min(4, self.max_tool_calls - len(self.tool_log)):
                raise ValueError("Vượt giới hạn gọi tool discovery")
            messages.append({"role": "assistant", "content": message.content,
                             "tool_calls": [call.model_dump() for call in calls]})
            for call in calls:
                self.remaining()
                name = call.function.name
                try:
                    args = json.loads(call.function.arguments)
                    if not isinstance(args, dict):
                        raise ValueError("Tham số tool phải là object")
                    if name == "validate_sql":
                        result = self.executor.validate(**args)
                    elif name in {"describe_tables", "get_relations", "lookup_values"}:
                        result = getattr(self.catalog, name)(**args)
                    else:
                        raise ValueError("Tool không tồn tại")
                except Exception as exc:
                    result = {"ok": False, "error": str(exc)[:400]}
                self.tool_log.append({"name": name, "ok": not isinstance(result, dict) or result.get("ok", True)})
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": json.dumps(result, ensure_ascii=False, default=str)})
        raise ValueError("Không có SQL cuối cùng trong giới hạn discovery")

    def run(self, question):
        self.tool_log, self.attempts, self.calls = [], [], 0
        self.deadline = time.monotonic() + self.timeout
        messages = [{"role": "system", "content": self.system_prompt + ACCURACY_RULES.replace("T-SQL", "PostgreSQL" if getattr(self.catalog, "dialect", "tsql") == "postgres" else "T-SQL")},
                    {"role": "user", "content": question}]
        sql, result = "", {"ok": False}
        try:
            for attempt in range(self.max_repairs + 1):
                sql = ""
                try:
                    sql = self.generate(messages)
                    self.remaining()
                    validation = self.executor.validate(sql)
                    self.remaining()
                    result = self.executor.execute(sql) if validation["ok"] else validation
                except SQLFormatError as exc:
                    validation = {"ok": False}
                    result = {"ok": False, "error": str(exc), "error_type": "generation_error"}
                self.attempts.append({"attempt": attempt, "valid": validation["ok"], "ok": result["ok"]})
                if result["ok"] or attempt == self.max_repairs:
                    break
                messages.append({"role": "user", "content": json.dumps({
                    "task": "Repair failed SQL without changing the original question. Combine all requested metrics into ONE read-only SELECT (CTEs allowed) in ONE sql code block.",
                    "question": question, "sql": sql, "error": result.get("error")}, ensure_ascii=False)})
        except Exception as exc:
            kind=('no_data' if isinstance(exc,NoSuitableSchema) else
                  'timeout' if isinstance(exc,(TimeoutError,APITimeoutError)) else
                  'model_unreachable' if isinstance(exc,APIConnectionError) else
                  ('overloaded' if exc.status_code in (429,503) else 'model_error')
                  if isinstance(exc,APIStatusError) else 'generation_error')
            error = ("Text-to-SQL hết thời gian xử lý" if isinstance(exc, TimeoutError) else
                     "Không hoàn tất được sinh SQL trong giới hạn xử lý") if getattr(self.catalog, "dialect", "tsql") == "postgres" else str(exc)[:500]
            result = {"ok": False, "error": error,
                      "error_type":kind,"error_class":type(exc).__name__}
        return {"exec_ok": result["ok"], "result": result, "error_type": result.get("error_type"),
                "error": result.get("error"), "sql": sql, "llm_calls": self.calls,
                "error_class":result.get('error_class'),
                "tool_calls": len(self.tool_log), "attempts": self.attempts}
