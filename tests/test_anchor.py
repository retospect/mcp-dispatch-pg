"""Anchor observations, resolutions, deletion and replacement read hops."""

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mcp_dispatch_pg.alias import alias_put
from mcp_dispatch_pg.anchor import (
    anchor_code,
    anchor_part,
    anchor_remove,
    anchor_resolve,
    anchor_text,
)
from mcp_dispatch_pg.link import link_put
from mcp_dispatch_pg.record import edit, replace, retire, successor
from tests.content import new, row


def insert(connection, kind):
    record = new(connection)
    if kind == "text":
        piece = new(connection, type="piece", root=record, text="quoted")
        return anchor_text(
            connection,
            record=record,
            piece=piece,
            char_start=0,
            char_end=6,
            quote="quoted",
            fingerprint="hash",
            note="observation",
        )
    if kind == "code":
        return anchor_code(
            connection,
            repo="project",
            symbol_path="file::symbol",
            line_start=1,
            line_end=2,
            quote="one\ntwo",
            fingerprint="commit",
            note="observation",
        )
    return anchor_part(
        connection,
        record=record,
        part_kind="custom",
        selector="selector",
        quote="quoted",
        fingerprint="hash",
        note="observation",
    )


@pytest.mark.parametrize("kind", ["text", "code", "part"])
def test_an_anchor_insert_fills_the_initial_resolution_from_the_observation(
    content, kind
):
    id = insert(content, kind)
    anchor = row(content, "anchor", id)
    resolved = anchor["resolved"]
    assert resolved["state"] == "ok" and resolved["method"] == "fingerprint"
    keys = {
        "text": ["piece", "char_start", "char_end"],
        "code": ["symbol_path", "line_start", "line_end"],
        "part": ["selector"],
    }[kind]
    for key in keys:
        assert resolved[key] == anchor[key]
    assert anchor["observed_at"] == anchor["resolved_at"]
    assert anchor["note"] == "observation"


@pytest.mark.parametrize("kind", ["text", "code", "part"])
def test_anchor_resolve_changes_only_the_resolution_and_its_time(content, kind):
    id = insert(content, kind)
    before = row(content, "anchor", id)
    assert anchor_resolve(content, id=id, resolved={"state": "stale", "method": "none"})
    after = row(content, "anchor", id)
    assert after.pop("resolved") == {"state": "stale", "method": "none"}
    assert after.pop("resolved_at") > before.pop("resolved_at")
    before.pop("resolved")
    assert after == before


def test_resolving_the_same_value_still_stamps_a_new_observation_of_the_resolution(
    content,
):
    id = insert(content, "part")
    before = row(content, "anchor", id)
    assert anchor_resolve(content, id=id, resolved=before["resolved"])
    assert row(content, "anchor", id)["resolved_at"] > before["resolved_at"]


@pytest.mark.parametrize("resolved", [None, Jsonb(None), [], "stale", 1, {}])
def test_anchor_resolve_requires_a_json_object_with_a_state(content, resolved):
    id = insert(content, "part")
    with pytest.raises(psycopg.Error, match="object with a state"):
        anchor_resolve(content, id=id, resolved=resolved)


def test_anchor_resolve_leaves_the_state_vocabulary_to_the_resolver(content):
    id = insert(content, "part")
    assert anchor_resolve(content, id=id, resolved={"state": "custom"})


def test_anchor_resolve_refuses_a_missing_id(content):
    with pytest.raises(psycopg.Error, match="existing anchor"):
        anchor_resolve(content, id=999999, resolved={"state": "stale"})


def test_anchor_remove_returns_distinct_ids_in_first_input_order(content):
    first, second = insert(content, "part"), insert(content, "code")
    assert anchor_remove(content, ids=[second, first, second]) == [second, first]
    assert anchor_remove(content, ids=[]) == []
    assert content.execute("SELECT count(*) FROM core.anchor").fetchone() == (0,)


def test_anchor_remove_refuses_missing_ids_and_removes_nothing(content):
    id = insert(content, "part")
    with pytest.raises(psycopg.Error, match="existing anchor"):
        anchor_remove(content, ids=[id, 999999])
    assert row(content, "anchor", id)["id"] == id


@pytest.mark.parametrize("kind", ["text", "code", "part"])
@pytest.mark.parametrize("field", ["quote", "fingerprint"])
def test_anchor_inserts_require_nonempty_observations(content, kind, field):
    record = new(content)
    args = {"quote": "quote", "fingerprint": "hash", field: ""}
    with pytest.raises(psycopg.Error, match="nonempty observed"):
        if kind == "text":
            anchor_text(
                content, record=record, piece=record, char_start=0, char_end=1, **args
            )
        elif kind == "code":
            anchor_code(
                content,
                repo="project",
                symbol_path="symbol",
                line_start=1,
                line_end=1,
                **args,
            )
        else:
            anchor_part(
                content, record=record, part_kind="custom", selector="a", **args
            )


@pytest.mark.parametrize("start,end", [(-1, 1), (0, 0), (1, 0)])
def test_text_anchors_refuse_invalid_character_ranges(content, start, end):
    record = new(content)
    with pytest.raises(psycopg.Error, match="character range"):
        anchor_text(
            content,
            record=record,
            piece=record,
            char_start=start,
            char_end=end,
            quote="quote",
            fingerprint="hash",
        )


@pytest.mark.parametrize("start,end", [(0, 1), (2, 1)])
def test_code_anchors_refuse_invalid_line_ranges(content, start, end):
    with pytest.raises(psycopg.Error, match="line range"):
        anchor_code(
            content,
            repo="project",
            symbol_path="symbol",
            line_start=start,
            line_end=end,
            quote="quote",
            fingerprint="hash",
        )


def test_part_anchors_refuse_an_empty_selector(content):
    record = new(content)
    with pytest.raises(psycopg.Error, match="selector"):
        anchor_part(
            content,
            record=record,
            part_kind="custom",
            selector="",
            quote="quote",
            fingerprint="hash",
        )


def test_anchor_writers_and_resolutions_roll_back_without_events(content):
    before = content.execute("SELECT count(*) FROM core.event").fetchone()
    with pytest.raises(RuntimeError), content.transaction():
        id = anchor_code(
            content,
            repo="project",
            symbol_path="symbol",
            line_start=1,
            line_end=1,
            quote="quote",
            fingerprint="hash",
        )
        anchor_resolve(content, id=id, resolved={"state": "stale"})
        anchor_remove(content, ids=[id])
        raise RuntimeError("rollback")
    assert content.execute("SELECT count(*) FROM core.anchor").fetchone() == (0,)
    assert content.execute("SELECT count(*) FROM core.event").fetchone() == before


def test_successor_follows_one_hop_and_leaves_links_and_aliases_as_written(content):
    old, new_id, source = new(content), new(content), new(content)
    edge = link_put(content, src=source, dst=old, type="cites", actor="writer")
    alias_put(content, scheme="test", value="old", record=old, actor="writer")
    replace(content, olds=[old], news=[new_id], actor="writer")
    assert successor(content, id=old) == new_id
    assert row(content, "link", edge)["dst"] == old
    assert content.execute(
        "SELECT record FROM core.alias WHERE scheme = 'test'"
    ).fetchone() == (old,)


def test_successor_returns_the_id_for_live_retired_version_and_missing_rows(content):
    record = new(content)
    assert successor(content, id=record) == record
    edit(content, id=record, actor="editor", text="new")
    version = content.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    assert successor(content, id=version) == version
    retire(content, ids=[record], actor="writer")
    assert successor(content, id=record) == record
    assert successor(content, id=999999) == 999999
    assert content.execute("SELECT core._successor(NULL)").fetchone() == (None,)
