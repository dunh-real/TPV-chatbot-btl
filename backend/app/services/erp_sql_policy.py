"""Cấp quyền từ permission ERP; hợp đồng schema chỉ giới hạn bảng/cột SQL được đọc."""
from __future__ import annotations

import json
import hashlib
import logging
from copy import deepcopy
from pathlib import Path
from typing import Literal

import sqlglot
from sqlalchemy import text
from pydantic import BaseModel, ConfigDict, Field
from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from app.core.context import current_principal
from app.services.erp_sql_catalog import fingerprint
from app.tools.base import ToolError, NoAuthorizedData

logger = logging.getLogger(__name__)

def _chuoi_unicode(node: exp.Expression) -> exp.Expression:
    """'Tồn cuối kỳ' -> N'Tồn cuối kỳ'. Chuỗi không có tiền tố N là varchar theo code page của DB:
    ký tự ngoài code page (ồ, ố, ờ, ỏ...) thành '?' trên nhãn kết quả, và tệ hơn, điều kiện lọc
    như LIKE N'%đ%' viết thiếu N sẽ so với '%?%' - ra số sai mà không báo lỗi."""
    if isinstance(node, exp.Literal) and node.is_string and not str(node.this).isascii():
        return exp.National(this=node.this)
    return node


SAFE_FUNCTIONS = frozenset("AND OR CASE COUNT COUNT_BIG SUM AVG MIN MAX COALESCE NULLIF IF IIF CAST TRY_CAST CONVERT TRY_CONVERT ABS ROUND CEIL CEILING FLOOR ROW_NUMBER RANK DENSE_RANK LAG LEAD FIRST_VALUE LAST_VALUE LENGTH CHAR_LENGTH LEN TRIM LTRIM RTRIM LOWER UPPER SUBSTRING REPLACE CONCAT CONCAT_WS DATE_ADD DATEADD DATE_DIFF DATEDIFF DATEDIFF_BIG DATE_FROM_PARTS DATEFROMPARTS EXTRACT YEAR MONTH DAY ISNULL CURRENT_DATE CURRENT_TIMESTAMP".split())


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    permissions_any: list[str] = Field(min_length=1)
    columns: list[str] = Field(min_length=1)
    lookup_columns: list[str] = []
    column_permissions: dict[str, list[str]] = {}
    tenant_column: str = "TenantId"
    meaning: str = ""
    self_column: str | None = None
    department_column: str | None = None
    scope_permissions: dict[Literal["tenant", "self", "department"], list[str]] = {}


class UserScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    columns: list[str] | None = None
    row_filters: dict[str, list[int | str]] = {}


class GroupTable(UserScope):
    permissions_any: list[str] | None = None
    scope: Literal["tenant", "self", "department"] = "tenant"
    scope_column: str | None = None


class AccountGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tables: dict[str, GroupTable]


class PolicyDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    tables: dict[str, Rule]
    require_soft_delete: bool = False
    reject_wildcards: bool = False
    max_rows: int = Field(default=20000, ge=1, le=20000)
    query_timeout_seconds: float | None = Field(default=None, gt=0, le=120)
    # Nếu khai tài khoản thì chỉ được đọc các bảng/cột/dòng trong mục của tài khoản đó.
    users: dict[str, dict[str, UserScope]] = {}
    # Cột nghiệp vụ bổ sung cho Admin; không tự mở bảng/cột mới từ schema.
    admin_columns: dict[str, list[str]] = {}
    denied_columns: list[str] = []
    denied_tables: list[str] = []


class SQLPolicy:
    def __init__(self, snapshot, path: str | Path, principal=None, connection=None):
        principal = principal or current_principal()
        access = principal.access
        if access is None or not principal.user_id:
            raise ToolError("Cần xác định tài khoản và quyền ERP trước khi truy vấn dữ liệu")
        if type(principal.tenant_id) is not int or access.tenant_id != principal.tenant_id:
            raise ToolError("Tenant của tài khoản ERP không hợp lệ hoặc không khớp request")
        document = PolicyDocument.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))
        self.require_soft_delete = document.require_soft_delete
        self.reject_wildcards = document.reject_wildcards
        self.max_rows = document.max_rows
        self.query_timeout_seconds = document.query_timeout_seconds
        self.dialect = "postgres" if snapshot["database"]["dialect"] == "postgresql" else "tsql"
        self.default_schema = "public" if self.dialect == "postgres" else "dbo"
        self.version = document.version + ":" + fingerprint(document.model_dump())[:16]
        self.user_id = access.user_id
        self.tenant_id, self.tables, self.rules = principal.tenant_id, {}, {}
        self.group = None
        group = None
        account_key = f"{self.tenant_id}:{access.user_id}"
        rules = document.tables
        self.group = "db_permissions"
        entries = {}
        for name, rule in rules.items():
            if not any(access.has(grant) for grant in rule.permissions_any):
                continue
            scope = next((kind for kind in ("tenant", "self", "department")
                          if any(access.has(p) for p in rule.scope_permissions.get(kind, []))), None)
            if rule.scope_permissions and scope is None:
                continue
            scope = scope or "tenant"
            entry = GroupTable(scope=scope, scope_column=(rule.self_column if scope == "self"
                               else rule.department_column if scope == "department" else None))
            entries[name] = entry
        group = AccountGroup(tables=entries)
        # Chỉ đọc liên kết định danh khi nhóm cần phạm vi cá nhân/phòng ban.
        employee = None
        if any(t.scope != "tenant" for t in group.tables.values()):
            if connection is None:
                raise ToolError("Cần kết nối ERP để xác định phạm vi nhân viên của tài khoản")
            employee_sql = ('SELECT "Id", "WorkDepartmentId" FROM "public"."Dms_Employee" '
                'WHERE "UserId"=:uid AND "TenantId"=:tenant AND NOT "IsDeleted"') if self.dialect == "postgres" else (
                "SELECT Id, WorkDepartmentId FROM " + ("dbo." if connection.dialect.name == "mssql" else "") +
                "Dms_Employee WHERE UserId=:uid AND TenantId=:tenant AND IsDeleted=0")
            rows = connection.execute(text(employee_sql),
                {"uid": access.user_id, "tenant": self.tenant_id}).fetchmany(2)
            if len(rows) != 1:
                raise ToolError("Tài khoản cần đúng một liên kết nhân viên ERP đang hoạt động trong tenant")
            employee = rows[0]
        user_scope = document.users.get(account_key)
        for name, rule in rules.items():
            key = name.lower()
            if key in {n.lower() for n in document.denied_tables}:continue
            grouped = group.tables.get(name) if group else None
            if group and grouped is None:
                continue
            scoped = user_scope.get(name) if user_scope is not None else None
            if user_scope is not None and scoped is None:
                continue
            if not any(access.has(grant) for grant in rule.permissions_any):
                continue
            if grouped and grouped.permissions_any is not None and not any(
                access.has(grant) for grant in grouped.permissions_any
            ):
                continue
            if key not in snapshot["tables"]:
                continue
            table = deepcopy(snapshot["tables"][key])
            allowed = {c.lower() for c in rule.columns}
            if access.is_static_admin:
                allowed.update(c.lower() for c in document.admin_columns.get(name, []))
            if grouped and grouped.columns is not None:
                allowed &= {c.lower() for c in grouped.columns}
            if scoped and scoped.columns is not None:
                allowed &= {c.lower() for c in scoped.columns}
            for column, grants in rule.column_permissions.items():
                if not grants or not any(access.has(g) for g in grants):
                    allowed.discard(column.lower())
            allowed -= {c.lower() for c in document.denied_columns}
            table["columns"] = {c: info for c, info in table["columns"].items() if c in allowed}
            tenant = rule.tenant_column.lower()
            if tenant not in snapshot["tables"][key]["columns"] or not table["columns"]:
                raise ToolError("Schema thay đổi làm mất cột bắt buộc của chính sách ERP; cần quản trị kiểm tra")
            if self.require_soft_delete and 'isdeleted' not in snapshot['tables'][key]['columns']:
                raise ToolError('Schema thiếu IsDeleted bắt buộc của chính sách ERP')
            filters = list((scoped.row_filters if scoped else {}).items())
            scope_name = grouped.scope
            filters.extend(grouped.row_filters.items())
            if grouped.scope != "tenant":
                if not grouped.scope_column:
                    raise ToolError("Nhóm thiếu cột giới hạn phạm vi")
                value = employee[0 if grouped.scope == "self" else 1]
                filters.append((grouped.scope_column, [] if value is None else [value]))
            if any(c.lower() not in snapshot["tables"][key]["columns"] for c, _ in filters):
                raise ToolError("Chính sách giới hạn dòng dùng cột không tồn tại")
            self.rules[key] = {"tenant_column": rule.tenant_column, "row_filters": filters,
                "soft_delete_column": snapshot['tables'][key]['columns']['isdeleted']['name'] if self.require_soft_delete else None,
                "scope": scope_name,
                "lookup_columns": [c.lower() for c in rule.lookup_columns if c.lower() in table["columns"]]}
            table["meaning"] = rule.meaning
            if grouped:
                table["meaning"] += " Phạm vi quyền: " + {
                    "tenant": "trong tenant tài khoản",
                    "self": "chỉ hồ sơ của bản thân tài khoản, không phải toàn công ty",
                    "department": "chỉ phòng ban hiện tại của tài khoản, không phải toàn công ty",
                }[scope_name] + "; bộ lọc được engine bắt buộc áp dụng."
            self.tables[key] = table
        if not self.tables:
            raise NoAuthorizedData("Tài khoản chưa được cấp bảng/cột ERP phù hợp trong chính sách truy vấn")
        for info in self.tables.values():
            info["relations"] = [r for r in info["relations"] if r["target"].lower() in self.tables
                and all(a.lower() in info["columns"] and b.lower() in self.tables[r["target"].lower()]["columns"] for a, b in r["columns"])]
            info["primary_key"] = [c for c in info["primary_key"] if c.lower() in info["columns"]]
        self.schema = {}
        for info in self.tables.values():
            self.schema.setdefault(info["schema"].lower(), {})[info["table"].lower()] = {
                c: value["type"] for c, value in info["columns"].items()}

    def _qualified_input(self, sql):
        tree = sqlglot.parse_one(sql, read=self.dialect)
        if self.dialect == "postgres":
            for identifier in tree.find_all(exp.Identifier):
                identifier.set("this", identifier.this.lower())
        for scope in traverse_scope(tree):
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table) and not source.db:
                    source.set("db", exp.to_identifier(self.default_schema))
        return qualify(tree, dialect=self.dialect, schema=self.schema, validate_qualify_columns=True)

    def query_columns(self, sql):
        tree = self._qualified_input(sql)
        result = set()
        for scope in traverse_scope(tree):
            for column in scope.columns:
                entry = scope.selected_sources.get(column.table)
                source = entry[1] if entry else None
                if isinstance(source, exp.Table):
                    key = f"{source.db}.{source.name}".lower()
                    info = self.tables[key]
                    if column.name.lower() in info["columns"]:
                        result.add(info["name"] + "." + info["columns"][column.name.lower()]["name"])
        return sorted(result)

    def query_conditions(self, sql, sources):
        tree = self._qualified_input(sql)
        result = [name + "." + self.rules[name.lower()]["tenant_column"] + " = :__erp_tenant" for name in sources]
        for name in sources:
            if self.rules[name.lower()]['soft_delete_column']:
                result.append(name+'.'+self.rules[name.lower()]['soft_delete_column']+' = false')
            result.extend(name + "." + column + " IN (:policy_values)" for column, _ in self.rules[name.lower()]["row_filters"])
        # Provenance describes conditions without exposing literal values from the question.
        for node in tree.walk():
            node.comments = None
        clauses = list(tree.find_all(exp.Where)) + list(tree.find_all(exp.Having))
        clauses += [j.args["on"] for j in tree.find_all(exp.Join) if j.args.get("on") is not None]
        for condition in clauses:
            safe = condition.transform(lambda n: exp.Var(this=":value") if isinstance(n, (exp.Literal, exp.National)) else n)
            result.append(safe.sql(dialect=self.dialect))
        return result

    def predicate(self, key):
        rule = self.rules[key]
        clauses = [exp.column(rule["tenant_column"], quoted=self.dialect == "postgres").eq(exp.Placeholder(this="__erp_tenant"))]
        if rule['soft_delete_column']:
            value=exp.false() if self.dialect=='postgres' else exp.Literal.number(0)
            clauses.append(exp.column(rule['soft_delete_column'],quoted=self.dialect=='postgres').eq(value))
        for column, values in rule["row_filters"]:
            clauses.append(exp.column(column, quoted=self.dialect == "postgres").isin(*values) if values else exp.false())
        return exp.and_(*clauses)

    def secure(self, sql: str, max_rows: int):
        """Trả SQL đã giới hạn quyền, bản dùng binding, tham số và bảng nguồn."""
        stage='parse'
        try:
            max_rows=min(max_rows,self.max_rows)
            if not isinstance(sql, str) or not sql.strip() or len(sql) > 64000:
                raise ValueError("SQL rỗng hoặc quá dài")
            trees = [t for t in sqlglot.parse(sql, read=self.dialect) if t is not None]
            if len(trees) != 1 or not isinstance(trees[0], (exp.Select, exp.Union, exp.Intersect, exp.Except)):
                raise ValueError("Chỉ chấp nhận một SELECT hoặc WITH ... SELECT")
            tree = trees[0]
            stage='wildcard'
            if self.reject_wildcards:
                for star in tree.find_all(exp.Star):
                    # COUNT(*) counts rows without exposing wildcard columns.
                    if (isinstance(star.parent, exp.Count) and star.parent.this is star
                            and not any(value is not None for value in star.args.values())):
                        continue
                    raise ValueError('Không cho phép SELECT * hoặc alias.*; hãy liệt kê cột được cấp phép')
            stage='structure'
            for name in ("Insert", "Update", "Delete", "Merge", "Into", "Create", "Drop", "Alter", "Command", "Execute", "Lock", "Parameter", "Placeholder", "Hint", "WithTableHint", "Collate", "Copy", "Set", "Transaction", "Commit", "Rollback", "Grant", "Revoke", "Use", "Pragma"):
                cls = getattr(exp, name, None)
                if cls and tree.find(cls):
                    raise ValueError(f"Cấu trúc SQL bị cấm: {name}")
            stage='function'
            for fn in tree.find_all(exp.Func):
                name = fn.name.upper() if isinstance(fn, exp.Anonymous) else fn.sql_name().upper()
                # SQLGlot chèn CAST ngày khi đọc DATEDIFF/DATEADD T-SQL.
                if isinstance(fn.parent, exp.Dot) or (
                    name not in SAFE_FUNCTIONS and not isinstance(fn, exp.TimeStrToTime)
                ):
                    raise ValueError(f"Hàm SQL chưa được cấp phép: {name}")
            stage='table'
            for table in tree.find_all(exp.Table):
                if not isinstance(table.this, exp.Identifier) or table.catalog:
                    raise ValueError("Không cho phép nguồn ngoài DB hoặc table function")
            if self.dialect == "postgres":
                # Qualify on canonical lowercase names; physical tables are wrapped below
                # with projections from exact, quoted catalog identifiers.
                for node in tree.walk():
                    node.comments = None
                for identifier in tree.find_all(exp.Identifier):
                    identifier.set("this", identifier.this.lower())
            def physical_tables(query):
                return [source for scope in traverse_scope(query) for _, source in scope.selected_sources.values() if isinstance(source, exp.Table)]
            for table in physical_tables(tree):
                key = f"{table.db or self.default_schema}.{table.name}".lower()
                if key not in self.tables:
                    raise ValueError("Bảng nằm ngoài quyền truy cập")
                table.set("db", exp.to_identifier(self.tables[key]["schema"]))
            stage='column'
            tree = qualify(tree, dialect=self.dialect, schema=self.schema, validate_qualify_columns=True)
            sources = set()
            for table in physical_tables(tree):
                key = f"{table.db}.{table.name}".lower()
                info = self.tables[key]
                sources.add(info["name"])
                projection = exp.select(*[(exp.column(c["name"], quoted=True).as_(key, quoted=True)
                    if self.dialect == "postgres" else exp.column(c["name"], quoted=True))
                    for key,c in info["columns"].items()])
                projection = projection.from_(exp.Table(this=exp.to_identifier(info["table"], quoted=True), db=exp.to_identifier(info["schema"], quoted=True)))
                table.replace(projection.where(self.predicate(key)).subquery(table.alias_or_name))
            if not sources:
                raise ValueError("Truy vấn ERP phải sử dụng ít nhất một bảng được cấp quyền")
            stage='limit'
            limit = tree.args.get("limit")
            if limit:
                count = limit.expression
                if not isinstance(count, exp.Literal) or not count.is_int or limit.args.get("limit_options") or int(count.this) < 1:
                    raise ValueError("TOP phải là số nguyên dương; không dùng PERCENT/WITH TIES")
                tree.limit(min(int(count.this), max_rows + 1), copy=False)
            else:
                tree.limit(max_rows + 1, copy=False)
            if self.dialect == "postgres":
                params = {"__erp_tenant": self.tenant_id}
                def bind(node):
                    if isinstance(node, exp.Placeholder):return exp.Var(this=":__erp_tenant")
                    if isinstance(node, exp.Literal):
                        key = f"__erp_value_{len(params)}"
                        from decimal import Decimal
                        params[key] = node.this if node.is_string else int(node.this) if node.is_int else Decimal(node.this)
                        return exp.Var(this=":" + key)
                    return node
                secured = tree.transform(bind).sql(dialect="postgres")
                return secured, secured, params, sorted(sources)
            tree = tree.transform(_chuoi_unicode)
            binding = tree.transform(lambda n: exp.Parameter(this=exp.Var(this="__erp_tenant")) if isinstance(n, exp.Placeholder) else n)
            return tree.sql(dialect="tsql"), binding.sql(dialect="tsql"), {"__erp_tenant": self.tenant_id}, sorted(sources)
        except Exception as exc:
            from app.core import runtime
            # Correlate rejected SQL without storing literals, prompts or driver errors.
            fingerprint=hashlib.sha256(sql.encode()).hexdigest() if isinstance(sql,str) else 'invalid'
            logger.warning('ERP SQL rejected tenant=%s user=%s request=%s stage=%s sql_sha256=%s',
                self.tenant_id,self.user_id,runtime.request_id.get(),stage,fingerprint)
            raise ToolError(f"SQL không qua kiểm tra quyền/cấu trúc: {str(exc)[:240]}") from exc
