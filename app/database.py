"""Database connections for local SQLite and optional PostgreSQL."""
from contextlib import contextmanager
from pathlib import Path
import os
import re
import sqlite3

POSTGRES = bool(os.environ.get("STUDIO_DATABASE_URL"))


class Record(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


class PgCursor:
    def __init__(self, cursor):
        self.cursor = cursor

    @property
    def rowcount(self):
        return self.cursor.rowcount

    def fetchone(self):
        row = self.cursor.fetchone()
        return Record(row) if row is not None else None

    def fetchall(self):
        return [Record(row) for row in self.cursor.fetchall()]

    def fetchmany(self, size):
        return [Record(row) for row in self.cursor.fetchmany(size)]

    def __iter__(self):
        for row in self.cursor:
            yield Record(row)


def pg_sql(sql):
    sql = sql.replace("?", "%s")
    if "INSERT OR IGNORE" in sql:
        sql = sql.replace("INSERT OR IGNORE", "INSERT").rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    return sql


class PgConnection:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=()):
        return PgCursor(self.conn.execute(pg_sql(sql), params))

    def executemany(self, sql, params):
        cursor = self.conn.cursor()
        cursor.executemany(pg_sql(sql), params)
        return PgCursor(cursor)

    def executescript(self, script):
        for statement in script.split(";"):
            statement = statement.strip()
            if not statement or statement.upper().startswith("PRAGMA "):
                continue
            self.execute(statement)


@contextmanager
def connect(sqlite_path):
    if POSTGRES:
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(os.environ["STUDIO_DATABASE_URL"], row_factory=dict_row) as conn:
            yield PgConnection(conn)
    else:
        conn = sqlite3.connect(sqlite_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def migrate_postgres(connection):
    if POSTGRES:
        schema = (Path(__file__).parent / "migrations" / "001_postgres.sql").read_text(encoding="utf-8")
        connection.executescript(schema)
