"""The type registry owns automatic retirement retention."""

import inspect
from datetime import timedelta

import psycopg
import pytest

from mcp_dispatch_pg.record import retire
from mcp_dispatch_pg.upkeep import sweep
from tests.content import new
from tests.content_api import ReadConnection


def test_a_type_without_a_retirement_age_keeps_its_retired_records(content):
    subject = new(content, type="cache")
    retire(content, ids=[subject], actor="writer")
    content.execute(
        "UPDATE core.record SET retired_at = now() - interval '100 years' WHERE id = %s",
        (subject,),
    )
    assert sweep(content, actor="writer").records == 0
    assert content.execute(
        "SELECT id FROM core.record WHERE id = %s", (subject,)
    ).fetchone() == (subject,)


def test_a_type_loses_its_records_only_after_its_own_retirement_age(content):
    content.execute(
        "UPDATE core.type SET retired_after = interval '2 days' WHERE slug = 'cache'"
    )
    old, recent = [new(content, type="cache") for _ in range(2)]
    retire(content, ids=[old, recent], actor="writer")
    content.execute(
        "UPDATE core.record SET retired_at = now() - interval '3 days' WHERE id = %s",
        (old,),
    )
    assert sweep(content, actor="writer").records == 1
    assert content.execute(
        "SELECT id FROM core.record WHERE type = 'cache'"
    ).fetchall() == [(recent,)]


def test_python_sweep_no_longer_accepts_a_callers_retirement_policy():
    connection = ReadConnection(0)
    assert "retired_after" not in inspect.signature(sweep).parameters
    with pytest.raises(TypeError, match="retired_after"):
        sweep(connection, actor="writer", retired_after={"cache": "0 days"})  # type: ignore[call-arg]
    assert connection.statements == []


def test_sql_sweep_no_longer_accepts_a_callers_retirement_policy(content):
    with pytest.raises(psycopg.errors.UndefinedFunction), content.transaction():
        content.execute(
            "SELECT * FROM core.sweep(actor => 'writer', retired_after => '{}'::jsonb)"
        )


def test_sweep_still_passes_the_blob_age_and_count_in_one_statement():
    from tests.content_api import Rows

    class Connection(ReadConnection):
        def execute(self, query, values=None):
            self.statements.append((query, values))
            return Rows([([], 0, 0, 0)])

    connection = Connection(0)
    assert (
        sweep(connection, actor="writer", older_than=timedelta(days=2), n=4).records
        == 0
    )
    assert connection.statements == [
        (
            "SELECT blob_paths, blobs, tags, records FROM core.sweep(%s, %s, %s)",
            ("writer", timedelta(days=2), 4),
        )
    ]
