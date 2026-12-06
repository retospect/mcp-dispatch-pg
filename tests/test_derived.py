"""Current-hash writes, routing and concurrent content edits on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from time import monotonic

import psycopg
import pytest

from mcp_dispatch_pg.derived import embedding_put, keyword_put, summary_put
from mcp_dispatch_pg.record import edit, move, retire
from tests.content import address_of, events, new

WRITERS = ["summary", "keyword", "vector"]


def current_hash(connection, record):
    return connection.execute(
        "SELECT hash FROM core.record WHERE id = %s", (record,)
    ).fetchone()[0]


def write(connection, record, artifact, of_hash=None):
    if of_hash is None:
        of_hash = current_hash(connection, record)
    if artifact == "summary":
        return summary_put(
            connection,
            record=record,
            kind="card",
            text="card",
            of_hash=of_hash,
            actor="writer",
        )
    if artifact == "keyword":
        return keyword_put(
            connection,
            record=record,
            terms=["word"],
            numbers=[Decimal("1.25")],
            of_hash=of_hash,
        )
    return embedding_put(
        connection,
        record=record,
        embedder="tiny",
        part="body",
        vector=[1, 2],
        of_hash=of_hash,
    )


def seed_embedder(connection):
    connection.execute("INSERT INTO core.embedder (name, dim) VALUES ('tiny', 2)")


def artifact_table(artifact):
    return "embedding" if artifact == "vector" else artifact


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_derived_row_is_upserted_only_for_the_current_hash(content, artifact):
    seed_embedder(content)
    record = new(content)
    before = events(content, record)
    assert write(content, record, artifact)
    assert write(content, record, artifact)
    table = artifact_table(artifact)
    assert content.execute(f"SELECT count(*) FROM core.{table}").fetchone()[0] == 1
    assert events(content, record) == before
    if artifact == "summary":
        assert content.execute(
            "SELECT text, made_by, of_hash FROM core.summary"
        ).fetchone() == ("card", "writer", current_hash(content, record))
    elif artifact == "keyword":
        assert content.execute(
            "SELECT terms, numbers FROM core.keyword"
        ).fetchone() == (
            ["word"],
            [Decimal("1.25")],
        )


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_derived_row_for_a_hash_the_record_no_longer_has_is_not_written(
    content, artifact
):
    seed_embedder(content)
    record = new(content)
    old_hash = current_hash(content, record)
    edit(content, id=record, actor="editor", text="new")
    assert not write(content, record, artifact, old_hash)
    assert (
        content.execute(
            f"SELECT count(*) FROM core.{artifact_table(artifact)}"
        ).fetchone()[0]
        == 0
    )


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_derived_row_for_a_retired_record_is_not_written(content, artifact):
    seed_embedder(content)
    record = new(content)
    retire(content, ids=[record], actor="writer")
    assert not write(content, record, artifact)


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_derived_row_for_a_version_is_not_written(content, artifact):
    seed_embedder(content)
    record = new(content)
    edit(content, id=record, actor="editor", text="new")
    version = content.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    assert not write(content, version, artifact)


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_missing_record_or_null_hash_cannot_receive_derived_rows(content, artifact):
    seed_embedder(content)
    assert not write(content, 999999, artifact, b"missing")
    record = new(content)
    query = {
        "summary": "SELECT core._summary_put(%s, 'card', 'text', NULL, 'writer')",
        "keyword": "SELECT core._keyword_put(%s, '{}', '{}', NULL)",
        "vector": "SELECT core._embedding_put(%s, 'tiny', 'body', '[1,2]', NULL)",
    }[artifact]
    assert content.execute(query, (record,)).fetchone() == (False,)


@pytest.mark.parametrize("piece", [False, True])
@pytest.mark.parametrize("partition", [False, True])
def test_an_embedding_has_its_things_type_root_and_partition(content, piece, partition):
    seed_embedder(content)
    if partition:
        content.execute("SELECT core._embedding_partition('note')")
    root = new(content)
    record = new(content, type="piece", root=root) if piece else root
    assert write(content, record, "vector")
    assert content.execute(
        "SELECT type, root, tableoid::pg_catalog.regclass::text FROM core.embedding"
    ).fetchone() == (
        "note",
        root,
        "core.embedding_note" if partition else "core.embedding_shared",
    )


def test_an_embedding_removes_the_same_logical_key_under_another_type(content):
    seed_embedder(content)
    record = new(content)
    content.execute(
        "INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root) "
        "VALUES (%s, 'tiny', 'body', '[2,3]', 'old', 'cache', %s)",
        (record, record),
    )
    assert write(content, record, "vector")
    assert content.execute("SELECT type FROM core.embedding").fetchall() == [("note",)]


def test_a_wrong_vector_length_names_both_lengths(content):
    seed_embedder(content)
    record = new(content)
    with pytest.raises(psycopg.Error, match=r"length 2.*length 3"):
        embedding_put(
            content,
            record=record,
            embedder="tiny",
            part="body",
            vector=[1, 2, 3],
            of_hash=current_hash(content, record),
        )


@pytest.mark.parametrize("completed", WRITERS)
def test_dependent_work_is_enqueued_only_when_its_prerequisite_is_written(
    content, completed
):
    seed_embedder(content)
    content.execute(
        "UPDATE core.type SET derive = %s WHERE slug = 'note'",
        ([completed, f"next@{completed}", "unrelated@other", f"next@{completed}"],),
    )
    record = new(content)
    assert content.execute("SELECT artifact FROM core.work").fetchall() == [
        (completed,)
    ]
    assert write(content, record, completed)
    assert content.execute(
        "SELECT artifact FROM core.work ORDER BY artifact"
    ).fetchall() == sorted([(completed,), ("next",)])


@pytest.mark.parametrize("entry", ["@vector", "keyword@", "a@b@c", "", None])
def test_a_malformed_derive_entry_is_quoted_and_refused_at_record_write(content, entry):
    content.execute("UPDATE core.type SET derive = %s WHERE slug = 'note'", ([entry],))
    with pytest.raises(psycopg.Error, match="derive entry") as error:
        new(content)
    assert ("NULL" if entry is None else "'" + entry + "'") in str(error.value)
    assert content.execute("SELECT count(*) FROM core.record").fetchone() == (0,)


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_malformed_derive_entry_at_completion_rolls_back_the_derived_write(
    content, artifact
):
    seed_embedder(content)
    record = new(content)
    content.execute(
        "UPDATE core.type SET derive = ARRAY['bad@@vector'] WHERE slug = 'note'"
    )
    with pytest.raises(psycopg.Error, match="'bad@@vector'"), content.transaction():
        write(content, record, artifact)
    assert content.execute(
        f"SELECT count(*) FROM core.{artifact_table(artifact)}"
    ).fetchone() == (0,)


@pytest.mark.parametrize("artifact", WRITERS)
def test_an_edit_waits_for_a_derived_writer_holding_the_record(content, artifact):
    seed_embedder(content)
    record = new(content)
    with psycopg.connect(address_of(content), autocommit=True) as second:
        second.execute("SET lock_timeout = '100ms'")
        with content.transaction():
            assert write(content, record, artifact)
            with pytest.raises(psycopg.errors.LockNotAvailable):
                edit(second, id=record, actor="editor", text="new")
        assert edit(second, id=record, actor="editor", text="new")


def wait_for_lock(observer, pid):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        observer.execute("SELECT pg_catalog.pg_stat_clear_snapshot()")
        if observer.execute(
            "SELECT wait_event_type = 'Lock' FROM pg_catalog.pg_stat_activity WHERE pid = %s",
            (pid,),
        ).fetchone() == (True,):
            return
        Event().wait(0.01)
    pytest.fail("The concurrent writer did not reach its lock wait")


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_derived_writer_waiting_for_an_edit_answers_false_after_it_commits(
    content, artifact
):
    seed_embedder(content)
    record = new(content)
    of_hash = current_hash(content, record)
    with psycopg.connect(address_of(content), autocommit=True) as second:
        second.execute("SET statement_timeout = '8s'")
        with ThreadPoolExecutor(max_workers=1) as executor:
            with content.transaction():
                edit(content, id=record, actor="editor", text="new")
                pending = executor.submit(write, second, record, artifact, of_hash)
                wait_for_lock(content, second.info.backend_pid)
            assert pending.result(timeout=10) is False


def test_an_embedding_writer_serializes_with_a_containing_thing_retype(content):
    seed_embedder(content)
    root = new(content)
    piece = new(content, type="piece", root=root)
    with psycopg.connect(address_of(content), autocommit=True) as second:
        second.execute("SET lock_timeout = '100ms'")
        with content.transaction():
            assert write(content, piece, "vector")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                edit(second, id=root, actor="editor", type="cache")
        assert edit(second, id=root, actor="editor", type="cache")
    assert content.execute("SELECT type, root FROM core.embedding").fetchone() == (
        "cache",
        root,
    )


def test_an_embedding_writer_reads_the_new_type_after_waiting_for_a_retype(content):
    seed_embedder(content)
    root = new(content)
    piece = new(content, type="piece", root=root)
    of_hash = current_hash(content, piece)
    with psycopg.connect(address_of(content), autocommit=True) as second:
        second.execute("SET statement_timeout = '8s'")
        with ThreadPoolExecutor(max_workers=1) as executor:
            with content.transaction():
                edit(content, id=root, actor="editor", type="cache")
                pending = executor.submit(write, second, piece, "vector", of_hash)
                wait_for_lock(content, second.info.backend_pid)
            assert pending.result(timeout=10)
    assert content.execute("SELECT type, root FROM core.embedding").fetchone() == (
        "cache",
        root,
    )


def test_a_move_keeps_an_existing_embedding_in_its_new_things_type_and_root(content):
    seed_embedder(content)
    root, other = new(content), new(content, type="cache")
    piece = new(content, type="piece", root=root)
    assert write(content, piece, "vector")
    move(content, id=piece, actor="editor", root=other)
    assert write(content, piece, "vector")
    assert content.execute("SELECT type, root FROM core.embedding").fetchone() == (
        "cache",
        other,
    )


def test_derived_writes_do_not_change_the_callers_search_path(content):
    seed_embedder(content)
    record = new(content)
    for artifact in WRITERS:
        assert write(content, record, artifact)
    assert content.execute("SHOW search_path").fetchone() == ("pg_catalog",)


def test_summary_upsert_replaces_its_text_actor_and_creation_time(content):
    record = new(content)
    of_hash = current_hash(content, record)
    assert write(content, record, "summary", of_hash)
    stamp = content.execute("SELECT created_at FROM core.summary").fetchone()[0]
    assert summary_put(
        content,
        record=record,
        kind="card",
        text="replacement",
        actor="editor",
        of_hash=of_hash,
    )
    assert content.execute(
        "SELECT text, made_by, created_at > %s FROM core.summary", (stamp,)
    ).fetchone() == ("replacement", "editor", True)
    assert summary_put(
        content,
        record=record,
        kind="other",
        text="other",
        actor="writer",
        of_hash=of_hash,
    )
    assert content.execute("SELECT count(*) FROM core.summary").fetchone() == (2,)


def test_keyword_upsert_replaces_the_supplied_arrays(content):
    record = new(content)
    assert write(content, record, "keyword")
    assert keyword_put(
        content,
        record=record,
        terms=["new", "words"],
        numbers=[],
        of_hash=current_hash(content, record),
    )
    assert content.execute("SELECT terms, numbers FROM core.keyword").fetchone() == (
        ["new", "words"],
        [],
    )


def test_embedding_upsert_replaces_the_vector_and_preserves_distinct_parts(content):
    seed_embedder(content)
    record = new(content)
    assert write(content, record, "vector")
    assert embedding_put(
        content,
        record=record,
        embedder="tiny",
        part="body",
        vector=[3, 4],
        of_hash=current_hash(content, record),
    )
    assert embedding_put(
        content,
        record=record,
        embedder="tiny",
        part="card",
        vector=[5, 6],
        of_hash=current_hash(content, record),
    )
    assert content.execute(
        "SELECT part, vector::text FROM core.embedding ORDER BY part"
    ).fetchall() == [("body", "[3,4]"), ("card", "[5,6]")]


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_stale_derived_write_preserves_the_existing_result_and_queue(
    content, artifact
):
    seed_embedder(content)
    content.execute(
        "UPDATE core.type SET derive = %s WHERE slug = 'note'",
        ([artifact, f"next@{artifact}"],),
    )
    record = new(content)
    assert write(content, record, artifact)
    table = artifact_table(artifact)
    before = content.execute(f"SELECT * FROM core.{table}").fetchall()
    queue = content.execute("SELECT * FROM core.work ORDER BY artifact").fetchall()
    assert not write(content, record, artifact, b"stale")
    assert content.execute(f"SELECT * FROM core.{table}").fetchall() == before
    assert (
        content.execute("SELECT * FROM core.work ORDER BY artifact").fetchall() == queue
    )


@pytest.mark.parametrize("artifact", WRITERS)
def test_a_derived_write_and_its_dependent_work_roll_back_with_the_caller(
    content, artifact
):
    seed_embedder(content)
    content.execute(
        "UPDATE core.type SET derive = %s WHERE slug = 'note'", ([f"next@{artifact}"],)
    )
    record = new(content)
    with pytest.raises(RuntimeError), content.transaction():
        assert write(content, record, artifact)
        raise RuntimeError("rollback")
    assert content.execute(
        f"SELECT count(*) FROM core.{artifact_table(artifact)}"
    ).fetchone() == (0,)
    assert content.execute("SELECT count(*) FROM core.work").fetchone() == (0,)


@pytest.mark.parametrize(
    "actor,kind,text",
    [("unknown", "card", "text"), ("writer", "", "text"), ("writer", "card", None)],
)
def test_summary_put_refuses_an_unknown_actor_or_invalid_payload(
    content, actor, kind, text
):
    record = new(content)
    with pytest.raises(psycopg.Error, match=r"Register the actor|summary"):
        summary_put(
            content,
            record=record,
            actor=actor,
            kind=kind,
            text=text,
            of_hash=current_hash(content, record),
        )


@pytest.mark.parametrize("terms,numbers", [(None, []), ([], None)])
def test_keyword_put_requires_nonnull_arrays(content, terms, numbers):
    record = new(content)
    with pytest.raises(psycopg.Error, match="nonnull term and number"):
        content.execute(
            "SELECT core._keyword_put(%s, %s::text[], %s::numeric[], %s)",
            (record, terms, numbers, current_hash(content, record)),
        )


def test_embedding_put_requires_a_registered_embedder_and_nonempty_part(content):
    record = new(content)
    with pytest.raises(psycopg.Error, match="Register the embedder"):
        write(content, record, "vector")
    seed_embedder(content)
    with pytest.raises(psycopg.Error, match="nonempty embedding part"):
        embedding_put(
            content,
            record=record,
            embedder="tiny",
            part="",
            vector=[1, 2],
            of_hash=current_hash(content, record),
        )


def test_put_edit_and_restore_enqueue_only_immediate_artifacts(content):
    from mcp_dispatch_pg.record import restore

    content.execute(
        "UPDATE core.type SET derive = ARRAY['vector', 'keyword@vector'] WHERE slug = 'note'"
    )
    record = new(content)
    for operation in (
        lambda: edit(content, id=record, actor="editor", text="new"),
        lambda: restore(content, ids=[record], actor="writer"),
    ):
        if content.execute(
            "SELECT text FROM core.record WHERE id = %s", (record,)
        ).fetchone() == ("new",):
            retire(content, ids=[record], actor="writer")
        else:
            content.execute("DELETE FROM core.work")
        operation()
        assert content.execute("SELECT artifact FROM core.work").fetchall() == [
            ("vector",)
        ]


def test_an_embedding_writer_refuses_a_root_change_that_committed_while_it_waited(
    content,
):
    seed_embedder(content)
    root, other = new(content), new(content, type="cache")
    piece = new(content, type="piece", root=root)
    of_hash = current_hash(content, piece)
    with psycopg.connect(address_of(content), autocommit=True) as second:
        second.execute("SET statement_timeout = '8s'")
        with ThreadPoolExecutor(max_workers=1) as executor:
            with content.transaction():
                move(content, id=piece, actor="editor", root=other)
                pending = executor.submit(write, second, piece, "vector", of_hash)
                wait_for_lock(content, second.info.backend_pid)
            with pytest.raises(psycopg.Error, match="retry the embedding"):
                pending.result(timeout=10)
    assert content.execute("SELECT count(*) FROM core.embedding").fetchone() == (0,)
    assert write(content, piece, "vector", of_hash)
    assert content.execute("SELECT type, root FROM core.embedding").fetchone() == (
        "cache",
        other,
    )
