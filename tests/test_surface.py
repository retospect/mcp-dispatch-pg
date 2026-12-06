"""The public SQL surface and its combined operations."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mcp_dispatch_pg.alias import name
from mcp_dispatch_pg.anchor import anchor
from mcp_dispatch_pg.blob import blob_put, blob_put_path
from mcp_dispatch_pg.derived import derive
from mcp_dispatch_pg.group import grant
from mcp_dispatch_pg.link import link, links
from mcp_dispatch_pg.pool import Holder
from mcp_dispatch_pg.record import edit, retire
from mcp_dispatch_pg.search import index
from mcp_dispatch_pg.state import state
from mcp_dispatch_pg.tag import tag, tag_id
from mcp_dispatch_pg.upkeep import Sweep, sweep
from mcp_dispatch_pg.work import work_done, work_put, work_take
from tests.content import new

# Input names/types, count of trailing defaults, and complete result signature.
PUBLIC = {
    "get": (
        "ids bigint[], viewer text, groups bigint[], follow boolean",
        3,
        "TABLE(asked bigint, record core.record)",
    ),
    "find": (
        "types text[], tags bigint[], none_of bigint[], parent bigint, owner text, data jsonb, since timestamp with time zone, until timestamp with time zone, retired boolean, order text, n integer, skip integer, viewer text, groups bigint[]",
        13,
        "SETOF core.record",
    ),
    "links": (
        "records bigint[], viewer text, groups bigint[], types text[], incoming boolean",
        4,
        "TABLE(record bigint, id bigint, type text, other bigint, other_name text, title text, note jsonb, created_at timestamp with time zone, created_by text)",
    ),
    "history": (
        "ids bigint[], viewer text, groups bigint[], n integer, before bigint",
        4,
        "SETOF core.event",
    ),
    "put": (
        "type text, actor text, title text, text text, data jsonb, blob bytea, root bigint, parent bigint, pos double precision, owner text, tokens integer, note jsonb",
        10,
        "bigint",
    ),
    "edit": (
        "id bigint, actor text, title text, text text, data jsonb, merge jsonb, blob bytea, type text, clear text[], expect text, tokens integer, note jsonb",
        10,
        "boolean",
    ),
    "retire": ("ids bigint[], actor text, note jsonb, below boolean", 2, "bigint[]"),
    "restore": ("ids bigint[], actor text, note jsonb", 1, "bigint[]"),
    "tag": (
        "records bigint[], tag bigint, actor text, expires_at timestamp with time zone, note jsonb, remove boolean",
        3,
        "bigint[]",
    ),
    "link": (
        "src bigint, type text, actor text, dst bigint, dst_name text, note jsonb, pin boolean, remove boolean",
        5,
        "bigint",
    ),
    "name": (
        "scheme text, value text, record bigint, actor text, move boolean, remove boolean",
        2,
        "boolean",
    ),
    "state": ("key text, value jsonb, record bigint", 1, "boolean"),
    "states": (
        "key text, record bigint, prefix boolean",
        2,
        "SETOF core._state_value",
    ),
    "type_put": (
        "slug text, code text, module text, history boolean, purge boolean, summary text, retired_after interval, fields jsonb, derive text[], parents text[]",
        7,
        "boolean",
    ),
    "link_type_put": (
        "slug text, inverse text, symmetrical boolean, acyclic boolean, single boolean, src_types text[], dst_types text[]",
        6,
        "boolean",
    ),
    "derive": (
        "record bigint, of_hash bytea, actor text, summary text, kind text, terms text[], numbers numeric[], vector public.vector, embedder text, part text",
        7,
        "boolean",
    ),
    "work_take": (
        "artifact text, h core.holder, n integer, lease interval",
        0,
        "SETOF core.work",
    ),
    "work_done": (
        "record bigint, artifact text, h core.holder, error text, retry_at timestamp with time zone",
        2,
        "boolean",
    ),
    "sweep": (
        "actor text, older_than interval, n integer",
        2,
        "TABLE(blob_paths text[], blobs bigint, tags bigint, records bigint)",
    ),
    "purge": ("ids bigint[], actor text", 0, "bigint[]"),
    "index": ("type text, embedder text", 0, "text"),
    "grant": (
        "group bigint, actor text, grantee text, mode text, expect text",
        1,
        "boolean",
    ),
    "anchor": (
        "target_type text, place jsonb, quote text, fingerprint text, note text",
        1,
        "bigint",
    ),
    "holder_beat": ("h core.holder", 0, "void"),
    "lease_dead": ("h core.holder, lease_until timestamp with time zone", 0, "boolean"),
    "event_put": (
        "event text, actor text, payload jsonb, record bigint, run bigint",
        3,
        "bigint",
    ),
    "event_remove": ("run bigint", 0, "bigint"),
}


def test_fresh_core_has_exactly_the_public_names_and_signatures(content):
    rows = content.execute("""
        SELECT p.proname,
            (SELECT pg_catalog.string_agg(p.proargnames[a.ord] || ' ' || pg_catalog.format_type(a.type, NULL), ', ' ORDER BY a.ord)
             FROM pg_catalog.unnest(p.proargtypes::oid[]) WITH ORDINALITY AS a(type, ord)),
            p.pronargdefaults, pg_catalog.pg_get_function_result(p.oid)
        FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'core' AND pg_catalog.left(p.proname, 1) <> '_'
    """).fetchall()
    assert len(rows) == 27
    assert {
        name: (args, defaults, result) for name, args, defaults, result in rows
    } == PUBLIC


def test_every_core_function_is_an_invoker_with_a_local_catalog_path(content):
    rows = content.execute("""
        SELECT p.proname, p.prosecdef, p.proconfig
        FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'core'
    """).fetchall()
    assert rows
    for function_name, definer, config in rows:
        assert not definer, function_name
        assert [
            setting for setting in config or [] if setting.startswith("search_path=")
        ] == ["search_path=pg_catalog"], function_name


def test_shipped_definitions_have_exactly_the_public_signatures():
    directory = Path(__file__).parents[1] / "src/mcp_dispatch_pg/migrations/core"
    definitions = {}
    for path in sorted(directory.glob("*.sql")):
        for match in re.finditer(
            r"CREATE (?:OR REPLACE )?FUNCTION core\.(\w+)\((.*?)\)\s*RETURNS\s+(.*?)\s*LANGUAGE",
            path.read_text(encoding="utf-8"),
            re.S,
        ):
            function_name, arguments, result = match.groups()
            if function_name.startswith("_"):
                continue
            # Public defaults are scalar literals, with no embedded commas.
            args = [re.sub(r"\s+", " ", arg.strip()) for arg in arguments.split(",")]
            identity = ", ".join(
                arg.split(" DEFAULT ")[0].replace('"', "") for arg in args
            )
            identity = identity.replace("timestamptz", "timestamp with time zone")
            result = re.sub(r"\s+", " ", result).replace("TABLE (", "TABLE(")
            result = result.replace("timestamptz", "timestamp with time zone")
            defaults = sum(" DEFAULT " in arg for arg in args)
            # CREATE OR REPLACE with the same identity replaces a declaration.
            # Keep overloads distinct so the pinned count still rejects them.
            identity_types = tuple(arg.split(" ", 1)[1] for arg in identity.split(", "))
            definitions[function_name, identity_types] = (
                function_name,
                (identity, defaults, result),
            )
    assert len(definitions) == 27
    assert dict(definitions.values()) == PUBLIC


def test_tag_adds_and_removes_with_the_same_verb(content):
    record = new(content)
    marker = tag_id(content, name="marker", actor="writer")
    assert tag(content, records=[record], tag=marker, actor="writer") == [record]
    assert tag(
        content,
        records=[record],
        tag=marker,
        actor="writer",
        remove=True,
        note="removed",
    ) == [record]
    assert tag(content, records=[record], tag=marker, actor="writer", remove=True) == []
    assert content.execute(
        "SELECT payload -> 'note' FROM core.event WHERE event = 'untag'"
    ).fetchone() == ("removed",)


@pytest.mark.parametrize("kind,reverse", [("cites", "cited-by"), ("friend", "friend")])
def test_link_put_and_remove_share_endpoint_normalization(content, kind, reverse):
    a, b = new(content), new(content)
    edge = link(content, src=a, dst=b, type=kind, actor="writer")
    assert [(hop.id, hop.other) for hop in links(content, records=[a])] == [(edge, b)]
    retire(content, ids=[a, b], actor="writer")
    assert (
        link(
            content,
            src=b,
            dst=a,
            type=reverse,
            actor="editor",
            remove=True,
            note="gone",
        )
        == edge
    )
    assert (
        link(content, src=b, dst=a, type=reverse, actor="editor", remove=True) is None
    )
    assert content.execute(
        "SELECT payload -> 'note' FROM core.event WHERE event = 'unlink'"
    ).fetchone() == ("gone",)


def test_link_removes_unresolved_and_resolved_names(content):
    a, b = new(content), new(content)
    for resolve in (False, True):
        edge = link(content, src=a, dst_name="id:target", type="cites", actor="writer")
        if resolve:
            name(content, scheme="id", value="target", record=b, actor="writer")
        assert (
            link(
                content,
                src=a,
                dst_name="id:target",
                type="cites",
                actor="writer",
                remove=True,
            )
            == edge
        )


def test_name_registers_moves_and_removes_an_alias(content):
    a, b = new(content), new(content)
    assert name(content, scheme="id", value="item", record=a, actor="writer")
    assert not name(content, scheme="id", value="item", record=a, actor="writer")
    assert name(content, scheme="id", value="item", record=b, actor="writer", move=True)
    assert name(content, scheme="id", value="item", actor="writer", remove=True)
    assert not name(content, scheme="id", value="item", actor="writer", remove=True)


@pytest.mark.parametrize("global_state", [False, True])
def test_state_null_removes_while_json_null_is_a_value(content, global_state):
    record = None if global_state else new(content)
    assert state(content, key="test.value", value=1, record=record)
    assert not state(content, key="test.value", value=1, record=record)
    assert state(content, key="test.value", value=Jsonb(None), record=record)
    assert content.execute("SELECT value FROM core.state").fetchone() == (None,)
    assert state(content, key="test.value", value=None, record=record)
    assert not state(content, key="test.value", value=None, record=record)


@pytest.mark.parametrize(
    "payload,table",
    [
        ({"summary": "summary", "kind": "card"}, "summary"),
        ({"terms": [], "numbers": []}, "keyword"),
        ({"vector": [1, 2], "embedder": "tiny", "part": "body"}, "embedding"),
    ],
)
def test_derive_writes_each_complete_group_and_rejects_stale_hashes(
    content, payload, table
):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('tiny', 2)")
    record = new(content)
    of_hash = content.execute(
        "SELECT hash FROM core.record WHERE id = %s", (record,)
    ).fetchone()[0]
    assert derive(content, record=record, of_hash=of_hash, actor="writer", **payload)
    assert content.execute(f"SELECT of_hash FROM core.{table}").fetchall() == [
        (of_hash,)
    ]
    assert not derive(
        content, record=record, of_hash=b"stale", actor="writer", **payload
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"summary": "summary"},
        {"kind": "card"},
        {"terms": []},
        {"numbers": []},
        {"vector": [1, 2]},
        {"embedder": "tiny", "part": "body"},
    ],
)
def test_derive_refuses_missing_or_incomplete_groups(content, payload):
    with pytest.raises(psycopg.Error, match="Pass"):
        derive(
            content, record=new(content), of_hash=b"stale", actor="writer", **payload
        )


def test_derive_stores_all_groups_routes_work_and_rolls_back_as_one_call(content):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('tiny', 2)")
    content.execute(
        "UPDATE core.type SET derive = ARRAY['after-summary@summary', 'after-keyword@keyword', 'after-vector@vector'] WHERE slug = 'note'"
    )
    record = new(content)
    of_hash = content.execute(
        "SELECT hash FROM core.record WHERE id = %s", (record,)
    ).fetchone()[0]
    payload = {
        "summary": "text",
        "kind": "card",
        "terms": ["term"],
        "numbers": [],
        "vector": [1, 2],
        "embedder": "tiny",
        "part": "body",
    }
    with pytest.raises(RuntimeError), content.transaction():
        assert derive(
            content, record=record, of_hash=of_hash, actor="writer", **payload
        )
        assert content.execute(
            "SELECT artifact FROM core.work ORDER BY artifact"
        ).fetchall() == [("after-keyword",), ("after-summary",), ("after-vector",)]
        raise RuntimeError("rollback")
    for table in ("summary", "keyword", "embedding", "work"):
        assert content.execute(f"SELECT count(*) FROM core.{table}").fetchone() == (0,)
    assert derive(content, record=record, of_hash=of_hash, actor="writer", **payload)


@pytest.mark.parametrize(
    "error,retry", [(None, False), ("failed", False), ("failed", True)]
)
def test_work_done_completes_requeues_or_parks_a_held_claim(content, error, retry):
    record = new(content)
    holder = Holder("host", "process", "boot")
    work_put(content, record, "unit")
    assert len(work_take(content, "unit", holder, 1, timedelta(minutes=1))) == 1
    retry_at = datetime.now(UTC) + timedelta(minutes=1) if retry else None
    assert not work_done(
        content, record, "unit", Holder("host", "other", "boot"), error, retry_at
    )
    assert work_done(content, record, "unit", holder, error, retry_at)
    row = content.execute(
        "SELECT state, error, CASE WHEN pg_catalog.isfinite(due_at) THEN due_at END,"
        " claimed_at, lease_until FROM core.work WHERE artifact = 'unit'"
    ).fetchone()
    if error is None:
        assert row is None
    else:
        assert row[:2] == ("pending" if retry else "failed", error)
        assert row[3:] == (None, None)
        if retry:
            assert row[2] == retry_at


def test_sweep_returns_external_paths_and_counts_all_deleted_record_rows(content):
    content.execute(
        "UPDATE core.type SET retired_after = interval '2 days' WHERE slug = 'cache'"
    )
    root = new(content, type="cache")
    new(content, type="piece", root=root)
    edit(content, id=root, actor="writer", text="new version")
    retire(content, ids=[root], actor="writer")
    content.execute(
        "UPDATE core.record SET retired_at = now() - interval '3 days' WHERE retired_at IS NOT NULL"
    )
    keep = new(content, type="cache")
    marker = tag_id(content, name="expired", actor="writer")
    tag(
        content,
        records=[keep],
        tag=marker,
        actor="writer",
        expires_at=datetime.now(UTC) - timedelta(days=1),
    )
    blob_put_path(content, hash=b"x" * 32, path="objects/x", size=1, media="a/b")
    blob_put(content, bytes=b"unused", media="a/b")
    blob_put(content, bytes=b"referenced", media="a/b")
    key = blob_put(content, bytes=b"referenced", media=None)
    new(content, blob=key)
    result = sweep(
        content,
        actor="writer",
        older_than=timedelta(0),
    )
    assert result == Sweep(["objects/x"], 2, 1, 3)
    assert content.execute(
        "SELECT id FROM core.record WHERE type = 'cache'"
    ).fetchall() == [(keep,)]
    assert sweep(
        content,
        actor="writer",
        older_than=timedelta(0),
    ) == Sweep([], 0, 0, 0)


def test_sweep_is_bounded_and_rolls_back_with_the_caller(content):
    blob_put_path(content, hash=b"x" * 32, path="objects/x", size=1, media="a/b")
    assert sweep(content, actor="writer", older_than=timedelta(0), n=0) == Sweep(
        [], 0, 0, 0
    )
    with pytest.raises(RuntimeError), content.transaction():
        assert sweep(content, actor="writer", older_than=timedelta(0)) == Sweep(
            ["objects/x"], 1, 0, 0
        )
        raise RuntimeError("rollback")
    assert content.execute("SELECT count(*) FROM core.blob").fetchone() == (1,)


@pytest.mark.parametrize("kind,age", [("note", "1 day"), ("cache", "-1 day")])
def test_type_refuses_retention_without_purge_or_a_nonnegative_age(content, kind, age):
    with pytest.raises(psycopg.errors.CheckViolation), content.transaction():
        content.execute(
            "UPDATE core.type SET retired_after = %s::interval WHERE slug = %s",
            (age, kind),
        )


@pytest.mark.parametrize("kind", ["text", "code", "part"])
def test_anchor_creates_each_sort_with_its_initial_resolution(content, kind):
    record = new(content)
    piece = new(content, type="piece", root=record)
    places = {
        "text": {"record": record, "piece": piece, "char_start": 0, "char_end": 5},
        "code": {
            "repo": "project",
            "symbol_path": "module.symbol",
            "line_start": 1,
            "line_end": 2,
        },
        "part": {"record": record, "part_kind": "section", "selector": "intro"},
    }
    id = anchor(
        content,
        target_type=kind,
        place=places[kind],
        quote="quote",
        fingerprint="hash",
        note="note",
    )
    row = content.execute(
        "SELECT target_type, quote, fingerprint, note, resolved ->> 'state', observed_at = resolved_at FROM core.anchor WHERE id = %s",
        (id,),
    ).fetchone()
    assert row == (kind, "quote", "hash", "note", "ok", True)


@pytest.mark.parametrize(
    "kind,place",
    [
        ("unknown", {}),
        ("text", {}),
        (
            "code",
            {
                "repo": "x",
                "symbol_path": "s",
                "line_start": 1,
                "line_end": 2,
                "record": 1,
            },
        ),
        ("part", {"record": 1.5, "part_kind": "x", "selector": "s"}),
    ],
)
def test_anchor_refuses_unknown_sorts_missing_extra_or_untyped_place_fields(
    content, kind, place
):
    with pytest.raises(psycopg.Error, match=r"Choose|Pass"):
        anchor(
            content, target_type=kind, place=place, quote="quote", fingerprint="hash"
        )


def test_grant_and_index_public_wrappers_use_the_existing_behavior(grouped):
    group = new(grouped, type="group")
    assert grant(grouped, group=group, actor="writer", grantee="editor", mode="read")
    assert not grant(
        grouped, group=group, actor="writer", grantee="editor", mode="read"
    )
    assert grant(grouped, group=group, actor="writer", grantee="editor", mode=None)
    grouped.execute("INSERT INTO core.embedder (name, dim) VALUES ('tiny', 2)")
    assert index(grouped, type="note", embedder="tiny").startswith(
        "core.embedding_hnsw_"
    )


def test_link_removes_a_named_edge_whose_resolution_was_blocked(content):
    a, b = new(content), new(content)
    edge = link(content, src=a, dst_name="id:blocked", type="typed", actor="writer")
    name(content, scheme="id", value="blocked", record=b, actor="writer")
    assert content.execute(
        "SELECT dst_name FROM core.link WHERE id = %s", (edge,)
    ).fetchone() == ("id:blocked",)
    assert (
        link(
            content,
            src=a,
            dst_name="id:blocked",
            type="typed",
            actor="writer",
            remove=True,
        )
        == edge
    )


def test_sweep_collects_a_blob_made_unused_by_purging_in_the_same_call(content):
    content.execute(
        "UPDATE core.type SET retired_after = interval '0 days' WHERE slug = 'cache'"
    )
    key = blob_put_path(content, hash=b"x" * 32, path="objects/x", size=1, media="a/b")
    record = new(content, type="cache", blob=key)
    retire(content, ids=[record], actor="writer")
    assert sweep(
        content,
        actor="writer",
        older_than=timedelta(0),
    ) == Sweep(["objects/x"], 1, 0, 1)


def test_sweep_limits_retired_things_per_type(content):
    content.execute(
        "UPDATE core.type SET retired_after = interval '0 days' WHERE slug = 'cache'"
    )
    ids = [new(content, type="cache") for _ in range(2)]
    retire(content, ids=ids, actor="writer")
    assert sweep(content, actor="writer", n=1).records == 1
    assert content.execute(
        "SELECT id FROM core.record WHERE type = 'cache'"
    ).fetchall() == [(ids[1],)]
