"""Reusable SQLite helpers for the SQLite Studio GUI.

Everything in this module is free of Tkinter so it can be unit tested without a
display.  The GUI layer in :mod:`main` only deals with widgets and delegates the
database work to the functions below.
"""

from __future__ import annotations

import csv
import re
import sqlite3
import sys
from typing import Any, Iterable, Sequence

_NUL = "\x00"


def quote_identifier(name: str) -> str:
    """Return *name* as a safely quoted SQLite identifier.

    Identifiers (table/column names) cannot be passed as bound parameters, so
    they must be quoted.  Wrapping in double quotes with embedded quotes doubled
    handles reserved words, spaces and other special characters, and prevents
    the values from being interpreted as SQL.
    """
    if not isinstance(name, str) or not name:
        raise ValueError("identifier must be a non-empty string")
    if _NUL in name:
        raise ValueError("identifier must not contain NUL bytes")
    return '"' + name.replace('"', '""') + '"'


def list_tables(conn: sqlite3.Connection) -> list[str]:
    """Return user table names, excluding SQLite's internal ``sqlite_*`` tables."""
    cur = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
        "ORDER BY name"
    )
    return [row[0] for row in cur.fetchall()]


def table_columns(conn: sqlite3.Connection, table: str) -> list[tuple]:
    """Return ``PRAGMA table_info`` rows for *table*.

    Each row is ``(cid, name, type, notnull, dflt_value, pk)``.
    """
    return conn.execute(
        f"PRAGMA table_info({quote_identifier(table)})"
    ).fetchall()


def primary_key_column(columns: Sequence[tuple]) -> str | None:
    """Return the name of the single primary-key column, or ``None``.

    A nullable single-column primary key is *not* a unique row identifier in
    an ordinary rowid table: SQLite historically allows any number of NULLs
    in a ``TEXT PRIMARY KEY`` column, so ``WHERE pk = ?`` cannot target one
    row when the displayed value is NULL (or the string ``"None"`` produced
    by ``str(None)`` in the GUI).  Such columns return ``None`` here and
    callers fall back to the implicit rowid.  The exception is an
    ``INTEGER PRIMARY KEY``, which is an alias for the rowid and can never
    hold NULL.  In a ``WITHOUT ROWID`` table SQLite reports primary-key
    columns as NOT NULL, so they are accepted as before.
    """
    keys = [col for col in columns if len(col) > 5 and col[5]]
    if len(keys) != 1:
        return None
    name, col_type, notnull = keys[0][1], keys[0][2], keys[0][3]
    if notnull or str(col_type).strip().upper() == "INTEGER":
        return name
    return None


#: Names SQLite accepts for the implicit rowid, in preference order.  Any of
#: them can be shadowed by a declared column of the same name, in which case
#: it refers to that column and must not be used to identify a row.
ROWID_ALIASES = ("_rowid_", "rowid", "oid")


def _is_without_rowid(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if not row or not row[0]:
        return False
    # Ignore string literals so a DEFAULT 'WITHOUT ROWID' cannot mislead us.
    sql = re.sub(r"'(?:[^']|'')*'", "''", row[0])
    return re.search(r"\bWITHOUT\s+ROWID\b", sql, re.IGNORECASE) is not None


def rowid_alias(
    conn: sqlite3.Connection, table: str, columns: Sequence[tuple] | None = None
) -> str | None:
    """Return an unshadowed implicit-rowid alias for *table*, or ``None``.

    ``None`` means the table has no usable rowid: it is a ``WITHOUT ROWID``
    table, or it declares columns named ``_rowid_``, ``rowid`` and ``oid``
    so every alias refers to declared data instead of the hidden rowid.
    """
    if _is_without_rowid(conn, table):
        return None
    if columns is None:
        columns = table_columns(conn, table)
    declared = {str(col[1]).lower() for col in columns}
    for alias in ROWID_ALIASES:
        if alias not in declared:
            return alias
    return None


def row_identifier_column(
    conn: sqlite3.Connection, table: str, columns: Sequence[tuple] | None = None
) -> str | None:
    """Return the column that identifies exactly one row of *table*.

    This is the single-column primary key when :func:`primary_key_column`
    accepts it, otherwise an unshadowed rowid alias.  ``None`` means no
    single column can target a row safely; editing and deleting must be
    refused rather than guessing (a declared column that merely happens to
    be called ``rowid`` can repeat across rows).
    """
    if columns is None:
        columns = table_columns(conn, table)
    pk = primary_key_column(columns)
    if pk is not None:
        return pk
    return rowid_alias(conn, table, columns)


def update_row_cell(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    row_id: str,
    value: Any,
    columns: Sequence[tuple] | None = None,
) -> None:
    """Set one cell in the row identified by *row_id*.

    The row is targeted through :func:`row_identifier_column`, so the same
    identifier used to fetch the row is used here.  Raises ``ValueError``
    without touching the database when no unique identifier exists.  Does
    not commit: the caller owns the transaction.
    """
    ident = row_identifier_column(conn, table, columns)
    if ident is None:
        raise ValueError(
            "このテーブルでは行を一意に特定できないため、編集できません"
        )
    sql = (
        f"UPDATE {quote_identifier(table)} "
        f"SET {quote_identifier(column)} = ? "
        f"WHERE {quote_identifier(ident)} = ?"
    )
    conn.execute(sql, (value, row_id))


def delete_row_ids(
    conn: sqlite3.Connection,
    table: str,
    row_ids: Iterable[str],
    columns: Sequence[tuple] | None = None,
) -> int:
    """Delete the rows identified by *row_ids* and return how many were targeted.

    Raises ``ValueError`` without touching the database when no unique
    identifier exists.  Does not commit: the caller owns the transaction and
    should roll back on error so a partial multi-delete cannot be committed
    later by an unrelated action.
    """
    ident = row_identifier_column(conn, table, columns)
    if ident is None:
        raise ValueError(
            "このテーブルでは行を一意に特定できないため、削除できません"
        )
    ids = list(row_ids)
    sql = (
        f"DELETE FROM {quote_identifier(table)} "
        f"WHERE {quote_identifier(ident)} = ?"
    )
    for row_id in ids:
        conn.execute(sql, (row_id,))
    return len(ids)


def _escape_like(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def build_search_clause(
    columns: Sequence[tuple], search_text: str
) -> tuple[str, list[str]]:
    """Build a ``WHERE`` fragment and parameters for a "contains" search.

    Every column is cast to text and matched case-insensitively.  LIKE
    wildcards in the user's input are escaped so they are treated literally.
    """
    names = [col[1] for col in columns]
    if not search_text or not names:
        return "", []

    fragment = " OR ".join(
        f"CAST({quote_identifier(name)} AS TEXT) LIKE ? ESCAPE '\\'"
        for name in names
    )
    like = f"%{_escape_like(search_text)}%"
    return fragment, [like] * len(names)


def page_offset(page: int, page_size: int, total: int) -> tuple[int, int]:
    """Clamp *page* to the valid range and return ``(offset, page)``.

    Keeps the pagination from running past the last page (e.g. after rows were
    deleted) and handles the empty-table case.
    """
    if page_size <= 0:
        page_size = 1
    max_page = max(0, (total - 1) // page_size) if total else 0
    page = min(max(page, 0), max_page)
    return page * page_size, page


def fetch_table_page(
    conn: sqlite3.Connection,
    table: str,
    columns: Sequence[tuple],
    page: int = 0,
    page_size: int = 100,
    search_text: str = "",
) -> tuple[list[tuple], list[str], int, int]:
    """Fetch one page of a table for display.

    Returns ``(rows, row_ids, total, page)`` where *row_ids* are stable strings
    identifying each row (see :func:`row_identifier_column`) so edits and
    deletes can target the same row.  Tables with no usable single-column
    identifier still display rows, with ``__unidentifiable__:`` placeholder
    ids that the mutation helpers refuse to act on.
    """
    table_q = quote_identifier(table)
    where, params = build_search_clause(columns, search_text)

    count_sql = f"SELECT COUNT(*) FROM {table_q}"
    if where:
        count_sql += f" WHERE {where}"
    total = conn.execute(count_sql, params).fetchone()[0]

    offset, page = page_offset(page, page_size, total)

    ident = row_identifier_column(conn, table, columns)
    # Select the row identifier explicitly (primary key or an unshadowed
    # rowid alias) so the fetched id is the same one edits/deletes target.
    prefix = f"{quote_identifier(ident)} AS __rowid__, " if ident else ""
    data_sql = f"SELECT {prefix}* FROM {table_q}"
    if where:
        data_sql += f" WHERE {where}"
    data_sql += " LIMIT ? OFFSET ?"
    raw = conn.execute(data_sql, [*params, page_size, offset]).fetchall()

    rows: list[tuple] = []
    row_ids: list[str] = []
    for index, record in enumerate(raw):
        if ident is None:
            # Display-only placeholder: unique within the page for the GUI,
            # but update_row_cell/delete_row_ids refuse to act on it.
            row_ids.append(f"__unidentifiable__:{offset + index}")
            rows.append(tuple(record))
        else:
            row_ids.append(str(record[0]))
            rows.append(tuple(record[1:]))
    return rows, row_ids, total, page


def split_statements(sql: str) -> list[str]:
    """Split a SQL script into individual statements.

    Uses ``sqlite3.complete_statement`` so semicolons inside string literals or
    triggers do not break the script apart.
    """
    statements: list[str] = []
    buffer = ""
    def has_sql(fragment: str) -> bool:
        return not re.fullmatch(r"(?:\s|--[^\n]*(?:\n|$)|/\*.*?(?:\*/|$)|;)*", fragment, re.DOTALL)

    for char in sql:
        buffer += char
        if char == ";" and sqlite3.complete_statement(buffer):
            stripped = buffer.strip()
            if has_sql(stripped):
                statements.append(stripped)
            buffer = ""
    if has_sql(buffer):
        statements.append(buffer.strip())
    return statements


def export_table_to_csv(
    conn: sqlite3.Connection,
    table: str,
    columns: Sequence[tuple],
    path: str,
    encoding: str = "utf-8-sig",
) -> int:
    """Write *table* to *path* as CSV and return the number of data rows.

    ``utf-8-sig`` adds a BOM so Excel opens Japanese text correctly.
    """
    names = [col[1] for col in columns]
    cur = conn.execute(f"SELECT * FROM {quote_identifier(table)}")
    rows = cur.fetchall()
    with open(path, "w", newline="", encoding=encoding) as handle:
        writer = csv.writer(handle)
        writer.writerow(names)
        writer.writerows(rows)
    return len(rows)


def enable_dpi_awareness() -> bool:
    """Best-effort high-DPI awareness on Windows; a no-op elsewhere."""
    if sys.platform != "win32":
        return False
    try:
        from ctypes import windll

        windll.shcore.SetProcessDpiAwareness(1)
        return True
    except Exception:
        return False


def pick_font_family(root: Any, candidates: Iterable[str], fallback: str = "TkDefaultFont") -> str:
    """Return the first font in *candidates* installed on the system."""
    from tkinter import font as tkfont

    available = set(tkfont.families(root))
    for name in candidates:
        if name in available:
            return name
    return fallback
