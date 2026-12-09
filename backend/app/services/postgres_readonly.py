"""Transaction boundary for PostgreSQL ERP reads; never commits caller data."""
from contextlib import contextmanager
from sqlalchemy import text
from app.core.config import get_settings


@contextmanager
def read_transaction(connection, *, query_timeout=None):
    if connection.dialect.name != "postgresql":
        yield connection
        return
    transaction = None if connection.in_transaction() else connection.begin()
    savepoint = None
    try:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        seconds=get_settings().erp_text2sql_query_timeout
        if query_timeout is not None:
            seconds=min(seconds,query_timeout)
        timeout_ms = max(1, int(seconds * 1000))
        connection.execute(text("SELECT set_config('statement_timeout', :timeout, true)"),
                           {"timeout": str(timeout_ms)})
        connection.execute(text("SELECT set_config('lock_timeout', :timeout, true)"),
                           {"timeout": str(min(timeout_ms, 5000))})
        if transaction is None:
            savepoint = connection.begin_nested()
        yield connection
    finally:
        if savepoint is not None and savepoint.is_active:
            savepoint.rollback()
        if transaction is not None and transaction.is_active:
            transaction.rollback()
