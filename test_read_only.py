"""Read-only mode tests. Run: python -m unittest test_read_only
Set MCP_POSTGRESQL_TEST_DATABASE=postgresql://... (a disposable database) to also run the live checks."""

import os
import unittest
from unittest import mock

import psycopg2

from db_connection import DatabaseExecutor, DatabaseManager, ReadOnlyViolation

WRITE = "UPDATE acct SET balance = 0 WHERE id = 1"

REFUSED = [
    WRITE,
    f"SELECT 1; {WRITE}",
    f"SELECT '--'; {WRITE}; COMMIT; SELECT 1 AS done",
    f"SELECT '/*'; {WRITE}; COMMIT; SELECT '*/' AS done",
    f"SELECT 'a\\'; {WRITE}; COMMIT; --'",                  # backslash is literal outside E''
    f"SELECT name'x\\'; {WRITE}; COMMIT; --'",              # typed literal, not an E-string
    f"SELECT 1 AS x$a$; {WRITE}; COMMIT; SELECT 1 AS y$a$",  # aliases, not a dollar quote
    f"SELECT /* /* */ ' */; {WRITE}; COMMIT; -- '",           # block comments nest
    f"SELECT 1; COMMIT; BEGIN READ WRITE; {WRITE}; COMMIT",
    "SELECT 'unterminated",
    "SELECT $$unterminated",
]

ALLOWED = [
    "SELECT ';' AS a",
    "SELECT '--' AS a;",
    "SELECT 'DELETE' AS a",
    "SELECT $$a;b$$ AS a",
    "SELECT $t$ it's $$ ; $t$ AS a",
    "SELECT E'it\\'s;' AS a",
    "SELECT \"a;b\" FROM (SELECT 1 AS \"a;b\") s",
    "SELECT 1; -- note",
    "SELECT /* ; */ 1",
    "SELECT %s::text AS a",
]


class ValidatorTest(unittest.TestCase):
    executor = DatabaseExecutor(pool=None, read_only=True)

    def test_refused(self):
        for sql in REFUSED:
            with self.subTest(sql=sql), self.assertRaises(ReadOnlyViolation):
                self.executor.validate_read_only_query(sql)

    def test_allowed(self):
        for sql in ALLOWED:
            with self.subTest(sql=sql):
                self.assertTrue(self.executor.validate_read_only_query(sql))

    def test_refuses_server_without_standard_conforming_strings(self):
        pool = mock.Mock()
        pool.get_connection.return_value.get_parameter_status.return_value = "off"
        with self.assertRaises(ReadOnlyViolation):
            DatabaseExecutor(pool, read_only=True).execute_query("SELECT 1")


@unittest.skipUnless(os.getenv("MCP_POSTGRESQL_TEST_DATABASE"), "MCP_POSTGRESQL_TEST_DATABASE not set")
class LiveTest(unittest.TestCase):
    url = os.getenv("MCP_POSTGRESQL_TEST_DATABASE")

    def setUp(self):
        self.admin = psycopg2.connect(self.url)
        self.admin.autocommit = True
        self.admin.cursor().execute(
            "DROP SEQUENCE IF EXISTS s; CREATE SEQUENCE s; DROP TABLE IF EXISTS acct; CREATE TABLE acct (id int, balance int); INSERT INTO acct VALUES (1, 50)")
        self.manager = DatabaseManager(self.url, read_only=True)

    def tearDown(self):
        self.manager.close()
        self.admin.cursor().execute("DROP TABLE acct; DROP SEQUENCE s")
        self.admin.close()

    def balance(self):
        cur = self.admin.cursor()
        cur.execute("SELECT balance FROM acct WHERE id = 1")
        return cur.fetchone()[0]

    def test_bypasses_do_not_write(self):
        attempts = [(sql, None) for sql in REFUSED] + [
            ("SELECT '%s'", [f"; {WRITE}; COMMIT; --"]),  # params are filled in client-side
        ]
        for sql, params in attempts:
            with self.subTest(sql=sql, params=params):
                with self.assertRaises(ReadOnlyViolation):  # not the server's read-only error
                    self.manager.execute_query(sql, params)
                self.assertEqual(self.balance(), 50)

    def test_reads_still_work(self):
        for sql in ALLOWED:
            with self.subTest(sql=sql):
                self.manager.execute_query(sql, ["x"] if "%s" in sql else None)
        self.assertEqual(self.manager.execute_query("SELECT balance FROM acct")[0]["balance"], 50)

    def test_server_refuses_writes_in_read_only_session(self):
        with self.assertRaises(Exception):
            self.manager.execute_query("SELECT nextval('s')")
        self.assertEqual(self.manager.execute_query("SHOW default_transaction_read_only")[0]
                         ["default_transaction_read_only"], "on")


if __name__ == "__main__":
    unittest.main()
