# apps/finance/reqcache.py
"""
Per-request memory for Finance read helpers.

Reports and dashboards ask the same questions many times in one request (settings, the financial year,
ledger balances on a date...). Inside a Finance GET request, @memo remembers each answer so the database
is asked once. Safety rules:
  * only active while FinanceTimezoneMiddleware runs a GET/HEAD request — writes never see it;
  * any data-changing SQL during the request (insert/update/delete/...) wipes the memory;
  * callers always get a deep copy, so changing a returned dict can't corrupt the next caller's answer;
  * arguments that can't be hashed (lists, querysets) simply skip the memory.
"""
import contextvars
import copy
import functools
from contextlib import contextmanager

from django.db import connection

_store = contextvars.ContextVar('finance_request_cache', default=None)


_WRITES = ('INSERT', 'UPDATE', 'DELETE', 'TRUNCA', 'MERGE', 'COPY', 'ALTER', 'CREATE', 'DROP')


def _clear_on_write(execute, sql, params, many, context):
    store = _store.get()
    if store:
        head = sql.lstrip()[:6].upper()
        # WITH ... can hide an INSERT/UPDATE (CTE); treat it as a write unless it is plainly a SELECT
        if head.startswith(_WRITES) or (head.startswith('WITH') and any(w in sql.upper() for w in ('INSERT', 'UPDATE', 'DELETE'))):
            store.clear()
    return execute(sql, params, many, context)


@contextmanager
def request_cache():
    token = _store.set({})
    try:
        with connection.execute_wrapper(_clear_on_write):
            yield
    finally:
        _store.reset(token)


def memo(fn):
    name = f'{fn.__module__}.{fn.__qualname__}'

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        store = _store.get()
        if store is None:
            return fn(*args, **kwargs)
        try:
            key = (name, args, tuple(sorted(kwargs.items())))
            hash(key)
        except TypeError:
            return fn(*args, **kwargs)
        if key not in store:
            store[key] = fn(*args, **kwargs)
        return copy.deepcopy(store[key])

    return wrapper
