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



    def test_leading_block_comment_keeps_statement(self):
        # A statement after a block comment must not be discarded as if the
        # comment ran to end-of-string.
        self.assertEqual(
            db_utils.split_statements("/* note */ DELETE FROM t;"),
            ["/* note */ DELETE FROM t;"],
        )
        self.assertEqual(
            db_utils.split_statements("/* a */ /* b */ SELECT 1;"),
            ["/* a */ /* b */ SELECT 1;"],
        )
        self.assertEqual(db_utils.split_statements("/* only a comment */"), [])
        self.assertEqual(db_utils.split_statements("/* unterminated"), [])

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


    def test_without_rowid_comment_between_keywords_refuses_mutation(self):
        # SQLite accepts comments between WITHOUT and ROWID; the detection
        # must not be fooled into offering a nonexistent rowid alias.
        self.conn.execute(
            "CREATE TABLE wr_comment (a TEXT, b TEXT, name TEXT, "
            "PRIMARY KEY (a, b)) WITHOUT /* note */ ROWID"
        )
        self.conn.execute(
            "CREATE TABLE wr_line_comment (a TEXT, b TEXT, name TEXT, "
            "PRIMARY KEY (a, b)) WITHOUT -- note\nROWID"
        )
        for table in ("wr_comment", "wr_line_comment"):
            self.conn.executemany(
                f"INSERT INTO {table} VALUES (?, ?, ?)",
                [("k1", "k2", "a"), ("k1", "k3", "b")],
            )
            self.conn.commit()
            cols = self._cols(table)
            self.assertIsNone(
                db_utils.row_identifier_column(self.conn, table, cols), table
            )
            with self.assertRaises(ValueError):
                db_utils.delete_row_ids(self.conn, table, ["k1"], columns=cols)
            self.assertEqual(self._names(table), ["a", "b"], table)

    @unittest.skipUnless(
        sqlite3.sqlite_version_info >= (3, 31),
        "generated columns require SQLite 3.31+",
    )
    def test_generated_rowid_column_not_used_as_identifier(self):
        # PRAGMA table_info omits generated columns, but a generated column
        # named _rowid_ holding the same value on every row must never be
        # used to target a row: deleting by it would delete every row.
        self.conn.execute(
            "CREATE TABLE gen_rowid (name TEXT, "
            "\"_rowid_\" TEXT GENERATED ALWAYS AS ('same') VIRTUAL)"
        )
        self.conn.executemany(
            "INSERT INTO gen_rowid (name) VALUES (?)", [("a",), ("b",)]
        )
        self.conn.commit()
        cols = self._cols("gen_rowid")
        self.assertEqual(
            db_utils.row_identifier_column(self.conn, "gen_rowid", cols), "rowid"
        )
        _rows, ids, _total, _page = db_utils.fetch_table_page(
            self.conn, "gen_rowid", cols
        )
        self.assertEqual(ids, ["1", "2"])
        db_utils.delete_row_ids(self.conn, "gen_rowid", [ids[0]], columns=cols)
        self.conn.commit()
        self.assertEqual(self._names("gen_rowid"), ["b"])

    def test_temp_without_rowid_composite_refuses_mutation(self):
        # A TEMP table shadows a main table of the same name; detecting
        # WITHOUT ROWID must look at the TEMP table, not the main one.
        self.conn.execute("CREATE TABLE temp_shadow (a TEXT, name TEXT)")
        self.conn.executemany(
            "INSERT INTO temp_shadow VALUES (?, ?)", [("m1", "main1"), ("m2", "main2")]
        )
        self.conn.commit()
        self.conn.execute(
            "CREATE TEMP TABLE temp_shadow (a TEXT, b TEXT, name TEXT, "
            "PRIMARY KEY (a, b)) WITHOUT ROWID"
        )
        self.conn.executemany(
            "INSERT INTO temp.temp_shadow VALUES (?, ?, ?)",
            [("k1", "k2", "x"), ("k1", "k3", "y")],
        )
        cols = self._cols("temp_shadow")
        self.assertIsNone(
            db_utils.row_identifier_column(self.conn, "temp_shadow", cols)
        )
        with self.assertRaises(ValueError):
            db_utils.delete_row_ids(
                self.conn, "temp_shadow", ["k1"], columns=cols
            )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM temp.temp_shadow").fetchone()[0],
            2,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM main.temp_shadow").fetchone()[0],
            2,
        )

    def test_temp_without_rowid_single_pk_uses_pk(self):
        self.conn.execute("CREATE TABLE temp_shadow (a TEXT, name TEXT)")
        self.conn.executemany(
            "INSERT INTO temp_shadow VALUES (?, ?)", [("m1", "main1"), ("m2", "main2")]
        )
        self.conn.commit()
        self.conn.execute(
            "CREATE TEMP TABLE temp_shadow (a TEXT PRIMARY KEY, name TEXT) "
            "WITHOUT ROWID"
        )
        self.conn.executemany(
            "INSERT INTO temp.temp_shadow VALUES (?, ?)", [("t1", "x"), ("t2", "y")]
        )
        cols = self._cols("temp_shadow")
        self.assertEqual(
            db_utils.row_identifier_column(self.conn, "temp_shadow", cols), "a"
        )
        db_utils.delete_row_ids(self.conn, "temp_shadow", ["t1"], columns=cols)
        self.conn.commit()
        self.assertEqual(
            [r[0] for r in self.conn.execute("SELECT a FROM temp.temp_shadow")],
            ["t2"],
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM main.temp_shadow").fetchone()[0],
            2,
        )

    def test_integer_primary_key_desc_falls_back_to_rowid(self):
        # INTEGER PRIMARY KEY DESC is not a rowid alias (legacy quirk) and
        # its column can hold many NULLs, so it cannot identify a row here;
        # fetched ids must come from the implicit rowid instead.
        self.conn.execute(
            "CREATE TABLE ipk_desc (id INTEGER PRIMARY KEY DESC, name TEXT)"
        )
        self.conn.executemany(
            "INSERT INTO ipk_desc VALUES (NULL, ?)", [("a",), ("b",)]
        )
        self.conn.execute("INSERT INTO ipk_desc VALUES (7, 'c')")
        self.conn.commit()
        cols = self._cols("ipk_desc")
        self.assertEqual(
            db_utils.row_identifier_column(self.conn, "ipk_desc", cols), "_rowid_"
        )
        _rows, ids, _total, _page = db_utils.fetch_table_page(
            self.conn, "ipk_desc", cols
        )
        self.assertEqual(ids, ["1", "2", "3"])
        db_utils.delete_row_ids(self.conn, "ipk_desc", [ids[1]], columns=cols)
        self.conn.commit()
        self.assertEqual(
            [
                r[0]
                for r in self.conn.execute("SELECT name FROM ipk_desc ORDER BY rowid")
            ],
            ["a", "c"],
        )

    def test_mutation_requires_exactly_one_row(self):
        # A target that matches nothing (stale id, type mismatch) must fail
        # loudly instead of silently changing zero rows.
        cols = self._cols("pk_table")
        with self.assertRaises(ValueError):
            db_utils.update_row_cell(
                self.conn, "pk_table", "name", "999", "new", columns=cols
            )
        self.conn.rollback()
        with self.assertRaises(ValueError):
            db_utils.delete_row_ids(self.conn, "pk_table", ["999"], columns=cols)
        self.conn.rollback()
        self.assertEqual(
            self.conn.execute("SELECT name FROM pk_table WHERE id = 7").fetchone()[0],
            "old",
        )


    def test_typeless_pk_mixed_types_uses_rowid(self):
        # Integer 1 and text '1' are distinct typeless-PK keys, but str()
        # makes their fetched ids collide; the rowid must be used so that
        # deleting the first row cannot remove the second instead.
        self.conn.execute(
            "CREATE TABLE typeless_pk (id PRIMARY KEY NOT NULL, name TEXT)"
        )
        self.conn.executemany(
            "INSERT INTO typeless_pk VALUES (?, ?)", [(1, "int"), ("1", "text")]
        )
        self.conn.commit()
        cols = self._cols("typeless_pk")
        self.assertEqual(
            db_utils.row_identifier_column(self.conn, "typeless_pk", cols),
            "_rowid_",
        )
        _rows, ids, _total, _page = db_utils.fetch_table_page(
            self.conn, "typeless_pk", cols
        )
        self.assertEqual(ids, ["1", "2"])
        db_utils.delete_row_ids(self.conn, "typeless_pk", [ids[0]], columns=cols)
        self.conn.commit()
        self.assertEqual(
            self.conn.execute(
                "SELECT id, typeof(id), name FROM typeless_pk"
            ).fetchall(),
            [("1", "text", "text")],
        )

    def test_count_changes_pragma_mutations(self):
        # Under PRAGMA count_changes=ON, rowcount is only final after the
        # cursor is drained; updates/deletes must not look like 0 matches.
        self.conn.execute("PRAGMA count_changes=ON")
        cols = self._cols("pk_table")
        db_utils.update_row_cell(
            self.conn, "pk_table", "name", "7", "new", columns=cols
        )
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT name FROM pk_table WHERE id = 7").fetchone()[0],
            "new",
        )
        db_utils.delete_row_ids(self.conn, "pk_table", ["7"], columns=cols)
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM pk_table").fetchone()[0], 0
        )

    def test_fk_cascade_delete_parent_and_child(self):
        # Deleting a selected parent cascades to its selected child; the
        # child's own delete then affects 0 rows because it is already gone,
        # which must not roll back the whole batch.
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute(
            "CREATE TABLE fk_tree (id INTEGER PRIMARY KEY, "
            "parent_id INTEGER REFERENCES fk_tree(id) ON DELETE CASCADE, "
            "name TEXT)"
        )
        self.conn.executemany(
            "INSERT INTO fk_tree VALUES (?, ?, ?)",
            [(1, None, "parent"), (2, 1, "child")],
        )
        self.conn.commit()
        cols = self._cols("fk_tree")
        _rows, ids, _total, _page = db_utils.fetch_table_page(
            self.conn, "fk_tree", cols
        )
        db_utils.delete_row_ids(self.conn, "fk_tree", ids, columns=cols)
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM fk_tree").fetchone()[0], 0
        )

if __name__ == "__main__":
    unittest.main()
