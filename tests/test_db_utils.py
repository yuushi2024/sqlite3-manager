"""Unit tests for :mod:`db_utils`.

These tests run against real in-memory SQLite databases (no mocks) so they
exercise the exact SQL the GUI issues.
"""

import os
import sqlite3
import tempfile
import unittest

import db_utils


class QuoteIdentifierTests(unittest.TestCase):
    def test_plain_name(self):
        self.assertEqual(db_utils.quote_identifier("users"), '"users"')

    def test_embedded_quote_is_doubled(self):
        self.assertEqual(db_utils.quote_identifier('we"ird'), '"we""ird"')

    def test_rejects_empty_and_nul(self):
        with self.assertRaises(ValueError):
            db_utils.quote_identifier("")
        with self.assertRaises(ValueError):
            db_utils.quote_identifier("a\x00b")


class TableIntrospectionTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT)")
        self.conn.execute("CREATE TABLE notes (body TEXT)")  # no primary key
        # AUTOINCREMENT makes SQLite create the internal `sqlite_sequence` table,
        # which must be hidden from the explorer.
        self.conn.execute("CREATE TABLE seq (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT)")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_list_tables_excludes_internal(self):
        self.assertEqual(db_utils.list_tables(self.conn), ["notes", "people", "seq"])

    def test_list_tables_keeps_names_resembling_internal_prefix(self):
        self.conn.execute('CREATE TABLE sqlite1_data (id INTEGER)')
        self.assertIn("sqlite1_data", db_utils.list_tables(self.conn))
        self.assertNotIn("sqlite_sequence", db_utils.list_tables(self.conn))

    def test_primary_key_detection(self):
        cols = db_utils.table_columns(self.conn, "people")
        self.assertEqual(db_utils.primary_key_column(cols), "id")

    def test_primary_key_absent(self):
        cols = db_utils.table_columns(self.conn, "notes")
        self.assertIsNone(db_utils.primary_key_column(cols))

    def test_composite_primary_key_uses_rowid(self):
        self.conn.execute("CREATE TABLE composite (a, b, PRIMARY KEY (a, b))")
        self.conn.executemany("INSERT INTO composite VALUES (?, ?)", [(1, 1), (1, 2)])
        cols = db_utils.table_columns(self.conn, "composite")
        self.assertIsNone(db_utils.primary_key_column(cols))
        rows, ids, _, _ = db_utils.fetch_table_page(self.conn, "composite", cols)
        self.assertEqual(rows, [(1, 1), (1, 2)])
        self.assertEqual(ids, ["1", "2"])

    def test_quoted_table_with_special_name(self):
        self.conn.execute('CREATE TABLE "odd name" ("a b" INTEGER)')
        self.conn.execute('INSERT INTO "odd name" VALUES (1)')
        cols = db_utils.table_columns(self.conn, "odd name")
        self.assertEqual(cols[0][1], "a b")


class SearchClauseTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE t (name TEXT, note TEXT)")
        self.conn.executemany(
            "INSERT INTO t VALUES (?, ?)",
            [("Alice", "hello"), ("bob", "100% done"), ("Carol", None)],
        )
        self.conn.commit()
        self.cols = db_utils.table_columns(self.conn, "t")

    def tearDown(self):
        self.conn.close()

    def _search(self, text):
        where, params = db_utils.build_search_clause(self.cols, text)
        sql = f"SELECT name FROM t WHERE {where} ORDER BY name"
        return [r[0] for r in self.conn.execute(sql, params)]

    def test_empty_search_returns_no_clause(self):
        self.assertEqual(db_utils.build_search_clause(self.cols, ""), ("", []))

    def test_case_insensitive_contains(self):
        self.assertEqual(self._search("ali"), ["Alice"])

    def test_percent_is_literal_not_wildcard(self):
        # '%' in the input must match the literal percent, not "any string".
        self.assertEqual(self._search("100%"), ["bob"])


class PaginationTests(unittest.TestCase):
    def test_offset_within_range(self):
        self.assertEqual(db_utils.page_offset(1, 100, 250), (100, 1))

    def test_page_clamped_to_last(self):
        self.assertEqual(db_utils.page_offset(99, 100, 250), (200, 2))

    def test_empty_table(self):
        self.assertEqual(db_utils.page_offset(0, 100, 0), (0, 0))

    def test_negative_page_clamped(self):
        self.assertEqual(db_utils.page_offset(-5, 100, 250), (0, 0))


class FetchTablePageTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        self.conn.executemany(
            "INSERT INTO items (id, name) VALUES (?, ?)",
            [(i, f"item{i}") for i in range(1, 251)],
        )
        self.conn.execute("CREATE TABLE no_pk (val TEXT)")
        self.conn.executemany("INSERT INTO no_pk VALUES (?)", [("a",), ("b",), ("c",)])
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_first_page_and_total(self):
        cols = db_utils.table_columns(self.conn, "items")
        rows, ids, total, page = db_utils.fetch_table_page(
            self.conn, "items", cols, page=0, page_size=100
        )
        self.assertEqual(total, 250)
        self.assertEqual(page, 0)
        self.assertEqual(len(rows), 100)
        self.assertEqual(ids[0], "1")

    def test_last_page_clamped(self):
        cols = db_utils.table_columns(self.conn, "items")
        rows, _ids, total, page = db_utils.fetch_table_page(
            self.conn, "items", cols, page=99, page_size=100
        )
        self.assertEqual(total, 250)
        self.assertEqual(page, 2)
        self.assertEqual(len(rows), 50)

    def test_search_filters_rows(self):
        cols = db_utils.table_columns(self.conn, "items")
        rows, ids, total, _page = db_utils.fetch_table_page(
            self.conn, "items", cols, page_size=500, search_text="item1"
        )
        # item1, item10..item19, item100..item199 => 111 matches in total
        self.assertEqual(total, 111)
        self.assertEqual(len(rows), 111)
        self.assertIn("1", ids)

    def test_table_without_pk_uses_rowid(self):
        cols = db_utils.table_columns(self.conn, "no_pk")
        rows, ids, total, _page = db_utils.fetch_table_page(self.conn, "no_pk", cols)
        self.assertEqual(total, 3)
        self.assertEqual(rows[0], ("a",))
        self.assertEqual(ids, ["1", "2", "3"])


class SplitStatementsTests(unittest.TestCase):
    def test_multiple_statements(self):
        script = "CREATE TABLE t (a);\nINSERT INTO t VALUES (1);\n"
        self.assertEqual(len(db_utils.split_statements(script)), 2)

    def test_semicolon_inside_string_literal(self):
        script = "INSERT INTO t VALUES ('a;b');"
        self.assertEqual(db_utils.split_statements(script), ["INSERT INTO t VALUES ('a;b');"])

    def test_trailing_statement_without_semicolon(self):
        self.assertEqual(db_utils.split_statements("SELECT 1"), ["SELECT 1"])

    def test_multiple_statements_on_one_line(self):
        self.assertEqual(
            db_utils.split_statements("SELECT 'a;b'; SELECT 2;"),
            ["SELECT 'a;b';", "SELECT 2;"],
        )

    def test_trailing_comments_are_ignored(self):
        for tail in ("-- trailing comment", "/* trailing; comment */", "-- a;\n/* b */"):
            with self.subTest(tail=tail):
                self.assertEqual(db_utils.split_statements("SELECT 1; " + tail), ["SELECT 1;"])

    def test_trigger_body_is_one_statement(self):
        trigger = "CREATE TRIGGER tr AFTER INSERT ON t BEGIN UPDATE t SET a=1; UPDATE t SET a=2; END;"
        self.assertEqual(db_utils.split_statements(trigger + " SELECT 1;"), [trigger, "SELECT 1;"])


class ExportCsvTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE t (id INTEGER, name TEXT)")
        self.conn.executemany(
            "INSERT INTO t VALUES (?, ?)", [(1, "日本語"), (2, "ascii")]
        )
        self.conn.commit()
        self.cols = db_utils.table_columns(self.conn, "t")

    def tearDown(self):
        self.conn.close()

    def test_export_writes_bom_header_and_rows(self):
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        try:
            count = db_utils.export_table_to_csv(self.conn, "t", self.cols, path)
            self.assertEqual(count, 2)
            with open(path, "rb") as fh:
                raw = fh.read()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM
            text = raw.decode("utf-8-sig")
            self.assertIn("id,name", text)
            self.assertIn("日本語", text)
        finally:
            os.remove(path)


class RowMutationSqlTests(unittest.TestCase):
    """Exercise the same UPDATE/DELETE helpers the GUI calls.

    The GUI cannot run headlessly (no Tk display), so these tests drive
    ``db_utils.update_row_cell`` / ``delete_row_ids`` directly, including
    the rowid fallback for tables whose primary key cannot identify a row.
    """

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE pk_table (id INTEGER PRIMARY KEY, name TEXT)")
        self.conn.execute("INSERT INTO pk_table VALUES (7, 'old')")
        self.conn.execute("CREATE TABLE nopk (name TEXT)")
        self.conn.executemany("INSERT INTO nopk VALUES (?)", [("a",), ("b",), ("c",)])
        # Nullable TEXT primary key: SQLite allows multiple NULL keys, so
        # this key cannot identify a row; the rowid must be used instead.
        self.conn.execute("CREATE TABLE nullable_pk (id TEXT PRIMARY KEY, name TEXT)")
        self.conn.executemany(
            "INSERT INTO nullable_pk VALUES (?, ?)",
            [(None, "a"), (None, "b"), ("None", "c")],
        )
        # A declared column named "rowid" shadows that alias; _rowid_ is the
        # unshadowed implicit-rowid alias here.  Both rows share rowid='x'.
        self.conn.execute("CREATE TABLE shadow_rowid (rowid TEXT, name TEXT)")
        self.conn.executemany(
            "INSERT INTO shadow_rowid VALUES (?, ?)", [("x", "a"), ("x", "b")]
        )
        # Every rowid alias shadowed by a declared column: no identifier.
        self.conn.execute(
            'CREATE TABLE shadow_all ("rowid" TEXT, "_rowid_" TEXT, "oid" TEXT, name TEXT)'
        )
        self.conn.execute(
            "INSERT INTO shadow_all VALUES ('r1', 'u1', 'o1', 'a')"
        )
        # WITHOUT ROWID with a composite key: no rowid and no single-column key.
        self.conn.execute(
            "CREATE TABLE wr_composite (a TEXT, b TEXT, name TEXT, "
            "PRIMARY KEY (a, b)) WITHOUT ROWID"
        )
        self.conn.execute("INSERT INTO wr_composite VALUES ('k1', 'k2', 'a')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def _cols(self, table):
        return db_utils.table_columns(self.conn, table)

    def _names(self, table):
        return [
            r[0]
            for r in self.conn.execute(
                f"SELECT name FROM {db_utils.quote_identifier(table)}"
            )
        ]

    def test_update_by_primary_key(self):
        db_utils.update_row_cell(
            self.conn, "pk_table", "name", "7", "new", columns=self._cols("pk_table")
        )
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT name FROM pk_table WHERE id = 7").fetchone()[0],
            "new",
        )

    def test_update_by_rowid_when_no_pk(self):
        cols = self._cols("nopk")
        _rows, ids, _total, _page = db_utils.fetch_table_page(self.conn, "nopk", cols)
        db_utils.update_row_cell(
            self.conn, "nopk", "name", ids[1], "z", columns=cols
        )
        self.conn.commit()
        self.assertEqual(self._names("nopk"), ["a", "z", "c"])

    def test_delete_by_rowid_when_no_pk(self):
        cols = self._cols("nopk")
        _rows, ids, _total, _page = db_utils.fetch_table_page(self.conn, "nopk", cols)
        db_utils.delete_row_ids(self.conn, "nopk", [ids[1]], columns=cols)
        self.conn.commit()
        self.assertEqual(self._names("nopk"), ["a", "c"])

    def test_nullable_primary_key_uses_rowid(self):
        cols = self._cols("nullable_pk")
        # A nullable TEXT PK is treated as non-unique and falls back to rowid.
        self.assertIsNone(db_utils.primary_key_column(cols))
        self.assertEqual(
            db_utils.row_identifier_column(self.conn, "nullable_pk", cols), "_rowid_"
        )
        _rows, ids, _total, _page = db_utils.fetch_table_page(
            self.conn, "nullable_pk", cols
        )
        self.assertEqual(ids, ["1", "2", "3"])
        # The second NULL-key row (and only it) is updated...
        db_utils.update_row_cell(
            self.conn, "nullable_pk", "name", ids[1], "B", columns=cols
        )
        # ...and the row whose key is the literal text "None" keeps its own id.
        db_utils.update_row_cell(
            self.conn, "nullable_pk", "name", ids[2], "C", columns=cols
        )
        self.conn.commit()
        self.assertEqual(
            [
                r[0]
                for r in self.conn.execute("SELECT name FROM nullable_pk ORDER BY rowid")
            ],
            ["a", "B", "C"],
        )
        # Deleting by rowid removes exactly the targeted NULL-key row.
        db_utils.delete_row_ids(self.conn, "nullable_pk", [ids[0]], columns=cols)
        self.conn.commit()
        self.assertEqual(
            [
                r[0]
                for r in self.conn.execute("SELECT name FROM nullable_pk ORDER BY rowid")
            ],
            ["B", "C"],
        )

    def test_rowid_shadowing_uses_unshadowed_alias(self):
        cols = self._cols("shadow_rowid")
        # "rowid" names a declared column here; _rowid_ is the hidden rowid.
        self.assertEqual(
            db_utils.row_identifier_column(self.conn, "shadow_rowid", cols), "_rowid_"
        )
        _rows, ids, _total, _page = db_utils.fetch_table_page(
            self.conn, "shadow_rowid", cols
        )
        # Fetched ids come from the implicit rowid, not the duplicated 'x'.
        self.assertEqual(ids, ["1", "2"])
        db_utils.update_row_cell(
            self.conn, "shadow_rowid", "name", ids[1], "B", columns=cols
        )
        self.conn.commit()
        self.assertEqual(self._names("shadow_rowid"), ["a", "B"])
        db_utils.delete_row_ids(
            self.conn, "shadow_rowid", [ids[0]], columns=cols
        )
        self.conn.commit()
        self.assertEqual(self._names("shadow_rowid"), ["B"])

    def test_all_rowid_aliases_shadowed_refuses_mutation(self):
        cols = self._cols("shadow_all")
        self.assertIsNone(
            db_utils.row_identifier_column(self.conn, "shadow_all", cols)
        )
        rows, ids, _total, _page = db_utils.fetch_table_page(
            self.conn, "shadow_all", cols
        )
        # The row still displays, but its id cannot target a mutation.
        self.assertEqual(len(rows), 1)
        self.assertTrue(ids[0].startswith("__unidentifiable__:"))
        with self.assertRaises(ValueError):
            db_utils.update_row_cell(
                self.conn, "shadow_all", "name", ids[0], "x", columns=cols
            )
        with self.assertRaises(ValueError):
            db_utils.delete_row_ids(
                self.conn, "shadow_all", ids, columns=cols
            )
        self.assertEqual(self._names("shadow_all"), ["a"])

    def test_without_rowid_composite_pk_refuses_mutation(self):
        cols = self._cols("wr_composite")
        self.assertIsNone(
            db_utils.row_identifier_column(self.conn, "wr_composite", cols)
        )
        rows, ids, _total, _page = db_utils.fetch_table_page(
            self.conn, "wr_composite", cols
        )
        self.assertEqual(len(rows), 1)
        self.assertTrue(ids[0].startswith("__unidentifiable__:"))
        with self.assertRaises(ValueError):
            db_utils.update_row_cell(
                self.conn, "wr_composite", "name", ids[0], "x", columns=cols
            )
        self.assertEqual(self._names("wr_composite"), ["a"])


if __name__ == "__main__":
    unittest.main()
