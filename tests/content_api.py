"""Connection accounting and fixed embedding input shared by Content tests."""

from contextlib import nullcontext
from datetime import UTC, datetime

from mcp_dispatch_pg.read import Record
from mcp_dispatch_pg.record import record_hash


class FixedEmbed:
    name = "small"

    def __init__(self):
        self.calls = []

    def __call__(self, texts):
        self.calls.append(texts)
        return [[1.0, 0.0, 0.0] for _ in texts]


class CountingConnection:
    def __init__(self, connection):
        self.connection = connection
        self.statements = []

    def execute(self, query, values=None):
        self.statements.append((query, values))
        return self.connection.execute(query, values)

    @property
    def autocommit(self):
        return self.connection.autocommit

    @property
    def info(self):
        return self.connection.info

    def transaction(self):
        return self.connection.transaction()


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class ReadConnection:
    """A deterministic adapter double, without a server or SQL interpretation."""

    autocommit = True

    def __init__(self, n):
        self.statements = []
        self.records = [raw_record(i) for i in range(1, n + 1)]

    def transaction(self):
        return nullcontext()

    def execute(self, query, values=None):
        self.statements.append((query, values))
        if "core._resolve(" in query or "core._content_resolve(" in query:
            return Rows([(str(r.id), r.id) for r in self.records])
        if "core.get(" in query:
            from dataclasses import astuple

            return Rows([(r.id, *astuple(r)) for r in self.records])
        if "core._content_codes(" in query:
            return Rows([("note", "nt")])
        if "core._tags_of(" in query or "core._state_of(" in query:
            return Rows([])
        if "core._attend(" in query:
            return Rows([(None,)])
        raise AssertionError(query)


def raw_record(id):
    return Record(
        id=id,
        type="note",
        root=None,
        parent=None,
        pos=None,
        title=str(id),
        text=None,
        data={},
        blob=None,
        hash=record_hash("note", str(id), data={}),
        tokens=None,
        tsv="",
        owner="writer",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        created_by="writer",
        edited_at=None,
        edited_by=None,
        retired_at=None,
        replaced_by=None,
        version=False,
    )
