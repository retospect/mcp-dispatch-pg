"""Shared actor, transaction, privilege, array and lock contracts."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mcp_dispatch_pg.alias import alias_put, alias_remove
from mcp_dispatch_pg.blob import blob_put, blob_put_path, blob_sweep
from mcp_dispatch_pg.link import link_note, link_put, link_remove
from mcp_dispatch_pg.record import purge, purge_retired, retire
from mcp_dispatch_pg.tag import tag, tag_id, tag_namespace, tag_sweep, untag
from tests.content import new

WRITERS = [
    "blob_put",
    "blob_put_path",
    "blob_sweep",
    "purge",
    "purge_retired",
    "link_put",
    "link_note",
    "link_remove",
    "alias_put",
    "alias_remove",
    "tag_namespace",
    "tag_id",
    "tag",
    "untag",
    "tag_sweep",
]
ACTOR_WRITERS = [
    name
    for name in WRITERS
    if name not in {"blob_put", "blob_put_path", "blob_sweep", "tag_sweep"}
]


def operations(connection, actor="writer"):
    a, b = new(connection), new(connection, type="cache")
    id = link_put(connection, src=a, dst=b, type="cites", actor="writer")
    marker = tag_id(connection, name="marker", actor="writer")
    alias_put(connection, scheme="old", value=str(b), record=b, actor="writer")
    tag(connection, records=[b], tag=marker, actor="writer")
    retire(connection, ids=[b], actor="writer")
    return {
        "purge": lambda: purge(connection, ids=[b], actor=actor),
        "purge_retired": lambda: purge_retired(
            connection, type="cache", before=datetime.now(UTC), actor=actor
        ),
        "link_put": lambda: link_put(
            connection, src=a, dst=b, type="cites", actor=actor, note={"changed": 1}
        ),
        "link_note": lambda: link_note(connection, id=id, actor=actor, note={"a": 1}),
        "link_remove": lambda: link_remove(connection, ids=[id], actor=actor),
        "alias_put": lambda: alias_put(
            connection, scheme="id", value=str(b), record=b, actor=actor
        ),
        "alias_remove": lambda: alias_remove(
            connection, scheme="old", value=str(b), actor=actor
        ),
        "tag_namespace": lambda: tag_namespace(connection, name="AXIS", actor=actor),
        "tag_id": lambda: tag_id(connection, name="AXIS:value", actor=actor),
        "tag": lambda: tag(connection, records=[a], tag=marker, actor=actor),
        "untag": lambda: untag(connection, records=[b], tag=marker, actor=actor),
    }


@pytest.mark.parametrize("name", ACTOR_WRITERS)
def test_every_actor_writer_requires_a_registered_actor_before_any_other_work(
    content, name
):
    operation = operations(content, actor="unregistered")[name]
    with (
        pytest.raises(psycopg.Error, match="Register the actor"),
        content.transaction(),
    ):
        operation()


@pytest.mark.parametrize("function", ["purge", "link_remove", "tag", "untag"])
@pytest.mark.parametrize(
    "array",
    [
        "NULL::bigint[]",
        "ARRAY[NULL]::bigint[]",
        "ARRAY[[1,2],[3,4]]::bigint[]",
        "'[0:1]={1,2}'::bigint[]",
    ],
)
def test_batch_writers_refuse_null_multidimensional_and_non_one_based_arrays(
    content, function, array
):
    marker = tag_id(content, name="marker", actor="writer")
    args = (
        f"{array}, 'writer'"
        if function in {"purge", "link_remove"}
        else f"{array}, {marker}, 'writer'"
    )
    with (
        pytest.raises(psycopg.Error, match=r"nonnull|one-dimensional|indexed"),
        content.transaction(),
    ):
        content.execute(f"SELECT core.{function}({args})")


def test_empty_batches_write_nothing(content):
    marker = tag_id(content, name="marker", actor="writer")
    before = content.execute("SELECT count(*) FROM core.event").fetchone()[0]
    assert purge(content, ids=[], actor="writer") == []
    assert link_remove(content, ids=[], actor="writer") == []
    assert tag(content, records=[], tag=marker, actor="writer") == []
    assert untag(content, records=[], tag=marker, actor="writer") == []
    assert content.execute("SELECT count(*) FROM core.event").fetchone()[0] == before


def test_all_new_functions_are_volatile_security_invokers_and_install_no_triggers(
    content,
):
    rows = content.execute(
        """SELECT p.proname, p.prosecdef, p.provolatile, p.proconfig
        FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'core' AND p.proname = ANY(%s)""",
        (WRITERS,),
    ).fetchall()
    assert len(rows) == len(WRITERS)
    assert all(
        not definer and volatility == "v" and config == ["search_path=pg_catalog"]
        for _, definer, volatility, config in rows
    )
    assert (
        content.execute("""SELECT count(*) FROM pg_catalog.pg_trigger AS t
        JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = 'core' AND NOT t.tgisinternal""").fetchone()[0]
        == 0
    )


def test_all_writers_work_with_pg_catalog_only_and_leave_the_path_unchanged(content):
    for name in ACTOR_WRITERS:
        operation = operations(content)[name]
        operation()
        assert content.execute("SHOW search_path").fetchone()[0] == "pg_catalog"
    blob_put(content, bytes=b"a", media="a/b")
    blob_put_path(content, hash=b"b" * 32, path="objects/b", size=1, media="a/b")
    blob_sweep(content, older_than=timedelta())
    tag_sweep(content)
    assert content.execute("SHOW search_path").fetchone()[0] == "pg_catalog"


def test_no_new_writer_takes_a_lock_on_a_whole_table(content):
    with content.transaction():
        for name in ACTOR_WRITERS:
            operations(content)[name]()
        blob_put(content, bytes=b"a", media="a/b")
        blob_put_path(content, hash=b"b" * 32, path="objects/b", size=1, media="a/b")
        blob_sweep(content, older_than=timedelta())
        tag_sweep(content)
        modes = content.execute("""SELECT DISTINCT l.mode FROM pg_catalog.pg_locks AS l
            JOIN pg_catalog.pg_class AS c ON c.oid = l.relation
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE l.pid = pg_backend_pid() AND n.nspname = 'core' AND c.relkind IN ('r', 'p')""").fetchall()
        assert {mode for (mode,) in modes} <= {
            "AccessShareLock",
            "RowShareLock",
            "RowExclusiveLock",
        }
    definitions = content.execute(
        """SELECT p.prosrc FROM pg_catalog.pg_proc AS p
        JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'core' AND (p.proname = ANY(%s) OR p.proname LIKE '\\_link\\_%%' OR p.proname LIKE '\\_tag\\_%%')""",
        (WRITERS,),
    ).fetchall()
    assert all("LOCK TABLE" not in source.upper() for (source,) in definitions)


@pytest.mark.parametrize("name", ACTOR_WRITERS)
def test_each_actor_writer_leaves_its_writes_to_the_callers_rollback(content, name):
    operation = operations(content)[name]
    tables = ["record", "event", "work", "link", "alias", "tagging"]

    def snapshot():
        return [
            content.execute(
                f"SELECT to_jsonb(t) FROM core.{table} AS t ORDER BY to_jsonb(t)::text"
            ).fetchall()
            for table in tables
        ]

    before = snapshot()
    with pytest.raises(RuntimeError), content.transaction():
        operation()
        raise RuntimeError
    assert snapshot() == before


def test_json_null_notes_are_values_and_piece_tag_events_are_not_suppressed(content):
    root = new(content)
    subject = new(content, type="piece", root=root)
    marker = tag_id(content, name="marker", actor="writer")
    tag(content, records=[subject], tag=marker, actor="writer", note=Jsonb(None))
    assert content.execute(
        "SELECT payload FROM core.event WHERE record = %s", (subject,)
    ).fetchone()[0] == {"tag": marker, "note": None}


def test_the_new_partial_indexes_cover_waiting_names_and_expiration(content):
    definitions = dict(
        content.execute(
            "SELECT indexname, indexdef FROM pg_catalog.pg_indexes WHERE schemaname = 'core'"
        ).fetchall()
    )
    assert "(dst_name) WHERE (dst_name IS NOT NULL)" in definitions["link_dst_name_idx"]
    assert (
        "(expires_at) WHERE (expires_at IS NOT NULL)"
        in definitions["tagging_expires_at_idx"]
    )


@pytest.mark.parametrize(
    "name", ["link_put", "alias_put", "alias_remove", "tag_namespace", "tag_id"]
)
def test_name_writers_and_acyclic_links_refuse_a_fixed_repeatable_read_snapshot(
    content, name
):
    a, b = new(content), new(content)
    operation = operations(content)[name]
    with content.transaction():
        content.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with (
            pytest.raises(psycopg.Error, match="READ COMMITTED"),
            content.transaction(),
        ):
            if name == "link_put":
                link_put(content, src=a, dst=b, type="tree", actor="writer")
            else:
                operation()


def test_a_direct_non_acyclic_link_also_refuses_repeatable_read_for_duplicate_safety(
    content,
):
    a, b = new(content), new(content)
    with content.transaction():
        content.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with (
            pytest.raises(psycopg.Error, match="READ COMMITTED"),
            content.transaction(),
        ):
            link_put(content, src=a, dst=b, type="cites", actor="writer")
