"""Content keeps vectors and vector work atomic with source text writes."""

from datetime import timedelta

import pytest

from mcp_dispatch_pg import Content, EmbedFailed, Holder
from mcp_dispatch_pg.content import EmbedFailed as ContentEmbedFailed
from mcp_dispatch_pg.derived import derive
from mcp_dispatch_pg.work import work_take
from tests.content_api import CountingConnection, ReadConnection, raw_record


class FakeEmbed:
    name = "tiny"

    def __init__(self):
        self.calls = []
        self.failure = None
        self.wrong_length = False
        self.wrong_count = False

    def __call__(self, texts):
        self.calls.append(list(texts))
        if self.failure is not None:
            raise self.failure
        if self.wrong_count:
            return []
        if self.wrong_length:
            return [[1.0, 0.0] for _ in texts]
        return [[0.0, 1.0, 0.0] if "new" in text else [1.0, 0.0, 0.0] for text in texts]


@pytest.fixture
def vectors(content):
    content.execute(
        "INSERT INTO core.embedder (name, dim) VALUES ('tiny', 3), ('other', 3)"
    )
    content.execute(
        """UPDATE core.type SET derive =
        ARRAY['summary', 'keyword', 'vector', 'after-vector@vector']
        WHERE slug = 'note'"""
    )
    return content


def stored_vectors(connection, id):
    return connection.execute(
        """SELECT embedder, part, vector::text, of_hash FROM core.embedding
        WHERE record = %s ORDER BY embedder, part""",
        (id,),
    ).fetchall()


def add_parts(connection, row):
    for embedder, part in (
        ("tiny", "title"),
        ("tiny", "summary:card"),
        ("other", "body"),
    ):
        assert derive(
            connection,
            record=row.id,
            of_hash=row.hash,
            actor="writer",
            vector=[1, 0, 0],
            embedder=embedder,
            part=part,
        )
    connection.execute(
        """INSERT INTO core.embedding
        (record, embedder, part, vector, of_hash, type, root)
        VALUES (%s, 'other', 'unknown', '[1,0,0]', %s, %s, %s)""",
        (row.id, bytes(32), row.type, row.root or row.id),
    )


def snapshot(connection):
    return [
        connection.execute(
            f"SELECT pg_catalog.to_jsonb(t) FROM core.{table} AS t "
            "ORDER BY pg_catalog.to_jsonb(t)::text"
        ).fetchall()
        for table in (
            "record",
            "embedding",
            "work",
            "event",
            "blob",
            "alias",
            "tagging",
        )
    ]


def test_a_put_record_is_found_by_meaning_immediately(vectors):
    embed = FakeEmbed()
    api = Content(vectors, actor="writer", embed=embed)
    row = api.put("note", title="old title", text="old body")
    assert embed.calls == [["old title\n\nold body"]]
    assert stored_vectors(vectors, row.id) == [("tiny", "body", "[1,0,0]", row.hash)]
    assert [r.id for r in api.find(q="unrelated words", by="meaning")] == [row.id]


def test_put_and_each_text_edit_embed_once_and_data_edits_do_not(vectors):
    embed = FakeEmbed()
    api = Content(vectors, actor="writer", embed=embed)
    row = api.put("note", title="old title", text="old body")
    row = api.edit(row.id, title="new title", text="new body")
    assert embed.calls == [["old title\n\nold body"], ["new title\n\nnew body"]]
    before = stored_vectors(vectors, row.id)
    recolored = api.edit(row.id, data={"color": "blue"})
    assert len(embed.calls) == 2
    assert stored_vectors(vectors, row.id) == [
        (embedder, part, vector, recolored.hash) for embedder, part, vector, _ in before
    ]
    api.edit(row.id, title="new title", text="new body")
    assert len(embed.calls) == 2
    api.edit(row.id, title=None)
    api.edit(row.id, text="changed")
    assert embed.calls[-2:] == [["new body"], ["changed"]]


def test_a_text_edit_replaces_all_earlier_parts_embedders_and_unknown_hashes(vectors):
    api = Content(vectors, actor="writer", embed=FakeEmbed())
    old = api.put("note", title="old title", text="old body")
    add_parts(vectors, old)
    assert len(stored_vectors(vectors, old.id)) == 5
    fresh = api.edit(old.id, text="new body")
    assert fresh.hash != old.hash
    assert stored_vectors(vectors, old.id) == [("tiny", "body", "[0,1,0]", fresh.hash)]


@pytest.mark.parametrize("method", ["put", "edit"])
@pytest.mark.parametrize("failure", ["raises", "length", "count"])
def test_an_embedding_failure_rolls_back_the_entire_write(vectors, method, failure):
    embed = FakeEmbed()
    api = Content(vectors, actor="writer", embed=embed)
    old = api.put("note", title="old title", text="old body")
    add_parts(vectors, old)
    before = snapshot(vectors)
    cause = RuntimeError("embedding service failed")
    if failure == "raises":
        embed.failure = cause
    elif failure == "length":
        embed.wrong_length = True
    else:
        embed.wrong_count = True
    # A caller transaction makes this a savepoint rollback, with usable SQL after it.
    with vectors.transaction():
        with pytest.raises(EmbedFailed) as failed:
            if method == "put":
                api.put(
                    "note", text="new body", blob=b"temporary", names=[("ref", "new")]
                )
            else:
                api.edit(old.id, text="new body", blob=b"temporary")
        assert failed.value.cause is failed.value.__cause__
        if failure == "raises":
            assert failed.value.cause is cause
        else:
            assert isinstance(failed.value.cause, ValueError)
        assert snapshot(vectors) == before
        assert api.get(old.id)[0].text == "old body"


def test_without_an_embedder_put_has_no_vector_and_text_edits_remove_old_vectors(
    vectors,
):
    api = Content(vectors, actor="writer")
    row = api.put("note", text="old body")
    assert stored_vectors(vectors, row.id) == []
    add_parts(vectors, row)
    api.edit(row.id, text="new searchable body")
    assert stored_vectors(vectors, row.id) == []
    search = Content(vectors, actor="writer", embed=FakeEmbed())
    assert search.find(q="new", by="meaning") == []
    assert [r.id for r in api.find(q="searchable", by="words")] == [row.id]
    with pytest.raises(ValueError, match="stored vector"):
        api.find(near=row.id)


def test_a_type_without_the_vector_artifact_never_calls_embed(vectors):
    vectors.execute(
        "UPDATE core.type SET derive = ARRAY['summary', 'keyword@vector'] WHERE slug = 'note'"
    )
    embed = FakeEmbed()
    embed.failure = RuntimeError("must not be called")
    api = Content(vectors, actor="writer", embed=embed)
    row = api.put("note", title="old title", text="old body")
    api.edit(row.id, text="new body")
    assert embed.calls == []
    assert stored_vectors(vectors, row.id) == []


def test_a_vector_artifact_with_a_prerequisite_is_also_embedded(vectors):
    vectors.execute(
        "UPDATE core.type SET derive = ARRAY['summary', 'vector@summary'] WHERE slug = 'note'"
    )
    embed = FakeEmbed()
    row = Content(vectors, actor="writer", embed=embed).put("note", text="body")
    assert embed.calls == [["body"]]
    assert stored_vectors(vectors, row.id) == [("tiny", "body", "[1,0,0]", row.hash)]
    assert vectors.execute(
        "SELECT artifact FROM core.work WHERE record = %s", (row.id,)
    ).fetchall() == [("summary",)]


@pytest.mark.parametrize("with_embed", [False, True])
@pytest.mark.parametrize("method", ["put", "edit"])
def test_only_unsatisfied_vector_work_remains_claimable(vectors, with_embed, method):
    api = Content(vectors, actor="writer", embed=FakeEmbed() if with_embed else None)
    row = api.put("note", text="old body")
    if method == "edit":
        row = api.edit(row.id, text="new body")
    claims = work_take(
        vectors, "vector", Holder("host", "process", "boot"), 10, timedelta(minutes=1)
    )
    assert [w.record for w in claims] == ([] if with_embed else [row.id])
    assert vectors.execute(
        "SELECT artifact FROM core.work WHERE record = %s AND artifact <> 'vector' ORDER BY artifact",
        (row.id,),
    ).fetchall() == (
        [("after-vector",), ("keyword",), ("summary",)]
        if with_embed
        else [("keyword",), ("summary",)]
    )


@pytest.mark.parametrize("with_embed", [False, True])
def test_near_after_an_edit_uses_the_new_vector(vectors, with_embed):
    embed = FakeEmbed()
    api = Content(vectors, actor="writer", embed=embed)
    subject = api.put("note", text="old source")
    old_neighbor = api.put("note", text="old neighbor")
    new_neighbor = api.put("note", text="new neighbor")
    add_parts(vectors, subject)
    subject = api.edit(subject.id, text="new source")
    search = api if with_embed else Content(vectors, actor="writer")
    assert [
        r.id
        for r in search.find(near=subject.id, among=[old_neighbor.id, new_neighbor.id])
    ] == [new_neighbor.id, old_neighbor.id]
    assert len(embed.calls) == 4


@pytest.mark.parametrize("field", ["data", "blob", "parent", "after"])
def test_edits_outside_title_and_text_leave_every_vector_untouched(vectors, field):
    vectors.execute(
        "UPDATE core.type SET derive = ARRAY['vector'] WHERE slug = 'piece'"
    )
    embed = FakeEmbed()
    api = Content(vectors, actor="writer", embed=embed)
    root = api.put("note")
    branch = api.put("piece", under=root.id)
    sibling = api.put("piece", under=root.id)
    row = api.put("piece", under=root.id, title="old title", text="old body")
    add_parts(vectors, row)
    before = stored_vectors(vectors, row.id)
    values = {
        "data": {"a": 1},
        "blob": b"bytes",
        "parent": branch.id,
        "after": sibling.id,
    }
    counted = CountingConnection(vectors)
    edited = Content(counted, actor="writer", embed=embed).edit(
        row.id, **{field: values[field]}
    )
    # Data and blob are part of the hash: body vectors follow it. Vectors of
    # other parts and every vector's values are as they were.
    assert stored_vectors(vectors, row.id) == [
        (embedder, part, vector, edited.hash if part == "body" else of_hash)
        for embedder, part, vector, of_hash in before
    ]
    assert len(embed.calls) == 1
    assert not any("core.derive(" in query for query, _ in counted.statements)
    assert any(
        "core._content_vector_carry" in query for query, _ in counted.statements
    ) == (edited.hash != row.hash)
    assert not vectors.execute(
        "SELECT 1 FROM core.work WHERE record = %s AND artifact = 'vector'", (row.id,)
    ).fetchall()


@pytest.mark.parametrize(
    "title,text", [(None, None), ("", ""), ("title", None), (None, "body")]
)
def test_only_nonempty_titles_or_text_are_embedded(vectors, title, text):
    embed = FakeEmbed()
    api = Content(vectors, actor="writer", embed=embed)
    row = api.put("note", title=title, text=text)
    assert embed.calls == ([[title or text]] if title or text else [])
    api.edit(row.id, title=None, text=None)
    assert stored_vectors(vectors, row.id) == []
    assert len(embed.calls) == (1 if title or text else 0)


@pytest.mark.parametrize("method", ["put", "edit"])
@pytest.mark.parametrize("with_embed", [False, True])
def test_write_statement_counts_do_not_depend_on_text_length(
    vectors, method, with_embed
):
    counted = CountingConnection(vectors)
    api = Content(counted, actor="writer", embed=FakeEmbed() if with_embed else None)
    row = api.put("note", text="original")
    counts = []
    for text in ("short", "long body " * 10000):
        counted.statements.clear()
        if method == "put":
            api.put("note", text=text)
        else:
            api.edit(row.id, text=text)
        counts.append(len(counted.statements))
    expected = 10 if with_embed else 7
    assert counts == [expected, expected]


def test_a_text_edit_removes_summaries_and_keywords_of_the_earlier_wording_and_a_data_edit_keeps_them(
    vectors,
):
    api = Content(vectors, actor="writer", embed=FakeEmbed())
    row = api.put("note", text="old body")
    assert derive(
        vectors,
        record=row.id,
        of_hash=row.hash,
        actor="writer",
        summary="old card",
        kind="card",
        terms=["old"],
        numbers=[],
    )
    recolored = api.edit(row.id, data={"color": "blue"})
    assert recolored.hash != row.hash
    assert vectors.execute(
        "SELECT text, of_hash FROM core.summary WHERE record = %s", (row.id,)
    ).fetchall() == [("old card", row.hash)]
    assert vectors.execute(
        "SELECT terms, of_hash FROM core.keyword WHERE record = %s", (row.id,)
    ).fetchall() == [(["old"], row.hash)]
    fresh = api.edit(row.id, text="new body")
    assert fresh.hash != recolored.hash
    assert not vectors.execute(
        "SELECT 1 FROM core.summary WHERE record = %s", (row.id,)
    ).fetchall()
    assert not vectors.execute(
        "SELECT 1 FROM core.keyword WHERE record = %s", (row.id,)
    ).fetchall()
    assert api.get(row.id)[0].text == "new body"


@pytest.mark.parametrize("failure", ["raises", "length", "count", None])
def test_write_embedding_validates_the_answer_and_preserves_its_cause_locally(
    monkeypatch, failure
):
    from mcp_dispatch_pg import derived

    embed = FakeEmbed()
    embed.failure = (
        RuntimeError("private service details") if failure == "raises" else None
    )
    embed.wrong_length = failure == "length"
    embed.wrong_count = failure == "count"
    api = Content(ReadConnection(1), actor="writer", embed=embed)
    subject = api._assemble([raw_record(1)])[0]
    stored = []
    completed = []

    def store(*args, **kwargs):
        stored.append(kwargs)
        return True

    monkeypatch.setattr(derived, "_content_vector_dim", lambda *a, **k: 3)
    monkeypatch.setattr(derived, "derive", store)
    monkeypatch.setattr(
        derived, "_content_vector_done", lambda *a, **k: completed.append(k)
    )
    assert EmbedFailed is ContentEmbedFailed
    if failure is not None:
        with pytest.raises(EmbedFailed) as failed:
            api._write_vector(subject)
        assert failed.value.cause is failed.value.__cause__
        assert "private service details" not in str(failed.value)
        assert stored == completed == []
    else:
        api._write_vector(subject)
        assert stored == [
            dict(
                record=subject.id,
                of_hash=subject.hash,
                actor="writer",
                vector=[1.0, 0.0, 0.0],
                embedder="tiny",
                part="body",
            )
        ]
        assert completed == [dict(record=subject.id, of_hash=subject.hash)]
    assert embed.calls == [[subject.title]]
