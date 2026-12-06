"""Immutable blob storage and reference-aware collection."""

import hashlib
from datetime import timedelta

import psycopg
import pytest

from mcp_dispatch_pg.blob import blob_put, blob_put_path, blob_sweep
from mcp_dispatch_pg.record import commit, edit
from tests.content import new
from tests.test_record import draft


def test_the_same_bytes_twice_are_one_blob_with_the_first_media(content):
    key = blob_put(content, bytes=b"abc", media="text/plain")
    assert key == hashlib.sha256(b"abc").digest()
    assert blob_put(content, bytes=b"abc", media="ignored") == key
    assert content.execute("SELECT bytes, size, media FROM core.blob").fetchall() == [
        (b"abc", 3, "text/plain")
    ]


def test_empty_bytes_are_a_blob_and_existing_bytes_need_no_media(content):
    key = blob_put(content, bytes=b"", media="application/octet-stream")
    assert blob_put(content, bytes=b"", media=None) == key


def test_a_path_blob_keeps_the_first_source_size_and_media(content):
    key = hashlib.sha256(b"abc").digest()
    assert (
        blob_put_path(content, hash=key, path="objects/a", size=3, media="a/b") == key
    )
    assert blob_put_path(content, hash=key, path="other", size=99, media="c/d") == key
    assert blob_put(content, bytes=b"abc", media=None) == key
    assert content.execute(
        "SELECT bytes, path, size, media FROM core.blob"
    ).fetchone() == (None, "objects/a", 3, "a/b")


@pytest.mark.parametrize(
    "arguments",
    [
        {"hash": b"short", "path": "a", "size": 1, "media": "a/b"},
        {"hash": b"x" * 32, "path": "", "size": 1, "media": "a/b"},
        {"hash": b"x" * 32, "path": "a", "size": -1, "media": "a/b"},
        {"hash": b"x" * 32, "path": "a", "size": 1, "media": ""},
    ],
)
def test_new_path_blobs_require_a_hash_path_size_and_media(content, arguments):
    with pytest.raises(psycopg.Error), content.transaction():
        blob_put_path(content, **arguments)
    assert content.execute("SELECT count(*) FROM core.blob").fetchone()[0] == 0


@pytest.mark.parametrize("media", [None, ""])
def test_new_bytes_require_nonempty_media(content, media):
    with pytest.raises(psycopg.Error, match="media"), content.transaction():
        blob_put(content, bytes=b"new", media=media)


def test_null_blob_bytes_are_refused(content):
    with pytest.raises(psycopg.Error, match="nonnull"), content.transaction():
        content.execute("SELECT core._blob_put(NULL, 'a/b')")


def test_a_commit_writes_its_blob_through_the_shared_blob_writer(content):
    subject = new(content)
    draft(content, subject, bytes=b"committed")
    assert commit(content, record=subject, holder="draft", actor="writer", media="a/b")
    assert (
        blob_put(content, bytes=b"committed", media=None)
        == hashlib.sha256(b"committed").digest()
    )
    assert content.execute("SELECT count(*) FROM core.blob").fetchone()[0] == 1


def test_the_blob_sweep_takes_old_orphans_and_keeps_version_references(content):
    orphan = blob_put_path(
        content, hash=b"x" * 32, path="objects/x", size=1, media="a/b"
    )
    historical = blob_put(content, bytes=b"old", media="a/b")
    live = blob_put(content, bytes=b"live", media="a/b")
    retired = blob_put(content, bytes=b"retired", media="a/b")
    subject = new(content, blob=historical)
    edit(content, id=subject, actor="writer", blob=live)
    from mcp_dispatch_pg.record import retire

    other = new(content, blob=retired)
    retire(content, ids=[other], actor="writer")
    content.execute(
        "UPDATE core.blob SET created_at = statement_timestamp() - interval '3 days'"
    )
    young = blob_put(content, bytes=b"young", media="a/b")
    assert blob_sweep(content, older_than=timedelta(days=1)) == [(orphan, "objects/x")]
    assert {r[0] for r in content.execute("SELECT hash FROM core.blob")} == {
        historical,
        live,
        retired,
        young,
    }


def test_the_blob_sweep_limits_its_batch_and_returns_null_paths_for_bytes(content):
    for value in (b"a", b"b"):
        blob_put(content, bytes=value, media="a/b")
    assert blob_sweep(content, older_than=timedelta(), n=0) == []
    removed = blob_sweep(content, older_than=timedelta(), n=1)
    assert len(removed) == 1 and removed[0][1] is None
    assert len(blob_sweep(content, older_than=timedelta())) == 1


@pytest.mark.parametrize(
    "age,n",
    [(timedelta(days=-1), 1), (timedelta(), -1), (None, 1), (timedelta(), None)],
)
def test_the_blob_sweep_refuses_invalid_age_or_count(content, age, n):
    with pytest.raises(psycopg.Error, match="nonnegative"), content.transaction():
        blob_sweep(content, older_than=age, n=n)


def test_blob_writes_and_sweeps_roll_back_with_the_caller(content):
    with pytest.raises(RuntimeError), content.transaction():
        blob_put(content, bytes=b"rolled back", media="a/b")
        raise RuntimeError
    assert content.execute("SELECT count(*) FROM core.blob").fetchone()[0] == 0
    key = blob_put(content, bytes=b"retained", media="a/b")
    with pytest.raises(RuntimeError), content.transaction():
        blob_sweep(content, older_than=timedelta())
        raise RuntimeError
    assert blob_put(content, bytes=b"retained", media=None) == key


def test_blob_collection_skips_a_row_held_by_another_transaction(content, database):
    from psycopg.conninfo import make_conninfo

    first = blob_put(content, bytes=b"held", media="a/b")
    second = blob_put(content, bytes=b"free", media="a/b")
    address = make_conninfo(database, options="-csearch_path=pg_catalog")
    with psycopg.connect(address) as holder:
        holder.execute(
            "SELECT hash FROM core.blob WHERE hash = %s FOR UPDATE", (first,)
        )
        assert blob_sweep(content, older_than=timedelta()) == [(second, None)]
    assert blob_sweep(content, older_than=timedelta()) == [(first, None)]
