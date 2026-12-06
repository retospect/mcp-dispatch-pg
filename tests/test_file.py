"""Named blob states, optimistic writes and literal prefix reads."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import psycopg
import pytest
from psycopg import sql

from mcp_dispatch_pg.alias import alias_put
from mcp_dispatch_pg.blob import blob_put
from mcp_dispatch_pg.file import file_id, file_names, file_set, file_versions
from mcp_dispatch_pg.record import Conflict, edit, move, replace, retire
from tests.content import address_of, new, row


@pytest.fixture
def files(content):
    content.execute("""
        INSERT INTO core.type (slug, code, module, history) VALUES
        ('file', 'fi', 'test', true), ('asset', 'as', 'test', true)
    """)
    return content


def key(connection, value=b"A"):
    return blob_put(connection, bytes=value, media="application/octet-stream")


def write(connection, name="design/part", **kwargs):
    return file_set(
        connection, **({"name": name, "actor": "writer", "blob": None} | kwargs)
    )


def snapshot(connection):
    return [
        connection.execute(
            sql.SQL(
                "SELECT to_jsonb(t) FROM core.{} AS t ORDER BY to_jsonb(t)::text"
            ).format(sql.Identifier(table))
        ).fetchall()
        for table in ("record", "alias", "blob", "work", "event")
    ]


def test_a_first_file_write_makes_one_record_one_alias_and_one_blob_reference(files):
    blob = key(files)
    id = write(files, blob=blob)
    assert files.execute("SELECT count(*) FROM core.record").fetchone() == (1,)
    assert files.execute("SELECT scheme, value, record FROM core.alias").fetchall() == [
        ("file", "design/part", id)
    ]
    assert files.execute("SELECT blob FROM core.record").fetchall() == [(blob,)]
    assert files.execute("SELECT hash FROM core.blob").fetchall() == [(blob,)]
    record = row(files, "record", id)
    assert record["type"] == "file" and record["title"] == "design/part"
    assert record["text"] is None and record["data"] is None
    assert record["root"] is None and record["retired_at"] is None
    assert not record["version"]


def test_writing_the_present_blob_again_changes_nothing(files):
    files.execute("UPDATE core.type SET derive = ARRAY['summary'] WHERE slug = 'file'")
    blob = key(files)
    id = write(files, blob=blob)
    before = snapshot(files)
    assert write(files, blob=blob, expect=blob, actor="editor") == id
    assert snapshot(files) == before


def test_returning_to_an_earlier_blob_keeps_three_states_newest_first(files):
    a, b = key(files), key(files, b"B")
    id = write(files, blob=a)
    assert write(files, blob=b, expect=a, actor="editor") == id
    assert write(files, blob=a, expect=b) == id
    states = file_versions(files, name="design/part")
    assert [blob for blob, _, _ in states] == [a, b, a]
    assert [actor for _, _, actor in states] == ["writer", "editor", "writer"]
    assert states[0][1] > states[1][1] > states[2][1]
    assert files.execute("SELECT count(*) FROM core.blob").fetchone() == (2,)


def test_a_removal_is_a_null_blob_state_and_leaves_the_name_out_of_the_listing(files):
    blob = key(files)
    id = write(files, blob=blob)
    assert write(files, expect=blob, actor="editor") == id
    assert file_names(files) == []
    states = file_versions(files, name="design/part")
    assert [(blob, actor) for blob, _, actor in states] == [
        (None, "editor"),
        (blob, "writer"),
    ]
    assert row(files, "record", id)["retired_at"] is None


def test_a_write_after_removal_reuses_the_record_and_preserves_the_removal(files):
    blob = key(files)
    id = write(files, blob=blob)
    write(files, expect=blob)
    assert write(files, blob=blob, expect=None) == id
    assert file_names(files) == ["design/part"]
    assert [blob for blob, _, _ in file_versions(files, name="design/part")] == [
        blob,
        None,
        blob,
    ]


def test_a_null_expectation_passes_on_a_name_never_written(files):
    blob = key(files)
    assert write(files, blob=blob, expect=None) == file_id(files, name="design/part")


def test_removing_a_name_never_written_creates_its_null_state_once(files):
    id = write(files)
    before = snapshot(files)
    assert write(files) == id
    assert snapshot(files) == before
    assert file_id(files, name="design/part") == id
    assert [
        (blob, actor) for blob, _, actor in file_versions(files, name="design/part")
    ] == [(None, "writer")]
    assert file_names(files) == []


def test_a_null_expectation_conflicts_with_content_without_writing(files):
    blob = key(files)
    write(files, blob=blob)
    before = snapshot(files)
    with pytest.raises(Conflict) as raised, files.transaction():
        write(files, blob=blob)
    assert raised.value.sqlstate == "PDC01"
    assert raised.value.name == "design/part" and raised.value.present == blob
    assert "design/part" in str(raised.value)
    assert snapshot(files) == before


def test_an_expectation_of_the_present_blob_passes(files):
    a, b = key(files), key(files, b"B")
    id = write(files, blob=a)
    assert write(files, blob=b, expect=a) == id


def test_an_older_blob_expectation_exposes_the_name_and_present_blob_in_python(files):
    a, b = key(files), key(files, b"B")
    write(files, blob=a)
    write(files, blob=b, expect=a)
    before = snapshot(files)
    with pytest.raises(Conflict) as raised, files.transaction():
        write(files, blob=a, expect=a)
    assert raised.value.name == "design/part"
    assert raised.value.present == b
    assert raised.value.__cause__.diag.message_detail == b.hex()
    assert "design/part" in raised.value.__cause__.diag.message_primary
    assert snapshot(files) == before


@pytest.mark.parametrize("removed", [False, True])
def test_a_blob_expectation_conflicts_when_there_is_no_content(files, removed):
    blob = key(files)
    if removed:
        write(files, blob=blob)
        write(files, expect=blob)
    before = snapshot(files)
    with pytest.raises(Conflict) as raised, files.transaction():
        write(files, blob=blob, expect=blob)
    assert raised.value.name == "design/part" and raised.value.present is None
    assert raised.value.__cause__.diag.message_detail == "none"
    assert snapshot(files) == before


def test_unchecked_skips_the_blob_expectation(files):
    a, b = key(files), key(files, b"B")
    id = write(files, blob=a, expect=b, unchecked=True)
    assert write(files, blob=b, expect=None, unchecked=True) == id
    assert write(files, expect=a, unchecked=True) == id
    assert file_versions(files, name="design/part")[0][0] is None


def test_a_file_blob_must_have_been_put_before_the_write(files):
    before = snapshot(files)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), files.transaction():
        write(files, blob=b"x" * 32)
    assert snapshot(files) == before


def test_a_custom_history_type_is_used_for_files(files):
    id = write(files, blob=key(files), type="asset")
    assert row(files, "record", id)["type"] == "asset"


@pytest.mark.parametrize("type", ["tag", "unregistered", None])
def test_file_writes_refuse_types_without_registered_history(files, type):
    before = snapshot(files)
    with pytest.raises(psycopg.Error, match="history=true"), files.transaction():
        write(files, type=type)
    assert snapshot(files) == before


def test_an_existing_file_requires_history_even_for_an_unchanged_blob(files):
    blob = key(files)
    write(files, blob=blob)
    files.execute("UPDATE core.type SET history = false WHERE slug = 'file'")
    before = snapshot(files)
    with pytest.raises(psycopg.Error, match="history=true"), files.transaction():
        write(files, blob=blob, expect=blob)
    assert snapshot(files) == before


@pytest.mark.parametrize("actor", [None, "unregistered"])
def test_file_writes_require_a_registered_actor_even_for_a_noop(files, actor):
    write(files)
    before = snapshot(files)
    with pytest.raises(psycopg.Error, match="Register the actor"), files.transaction():
        write(files, actor=actor)
    assert snapshot(files) == before


@pytest.mark.parametrize("name", [None, ""])
def test_file_writes_require_a_nonempty_name(files, name):
    with pytest.raises(psycopg.Error, match="nonempty file name"):
        write(files, name=name)


def test_a_null_unchecked_flag_is_refused(files):
    with pytest.raises(psycopg.Error, match="nonnull unchecked"):
        write(files, unchecked=None)


@pytest.mark.parametrize("name", ["A.JSON", "../part", "a:b", " ", "a\nb", "图/é"])
def test_any_nonempty_name_is_kept_literally(files, name):
    id = write(files, name=name, blob=key(files))
    assert file_id(files, name=name) == id
    assert file_names(files) == [name]
    assert row(files, "record", id)["title"] == name


def test_file_id_finds_removed_and_retired_records_and_returns_null_for_missing(files):
    id = write(files)
    assert file_id(files, name="missing") is None
    assert file_id(files, name="design/part") == id
    retire(files, ids=[id], actor="writer")
    assert file_id(files, name="design/part") == id


def test_versions_of_a_missing_name_are_empty(files):
    assert file_versions(files, name="missing") == []


def test_null_reader_arguments_return_missing_results(files):
    write(files, blob=key(files))
    assert files.execute("SELECT core._file_id(NULL)").fetchone() == (None,)
    assert files.execute("SELECT * FROM core._file_versions(NULL)").fetchall() == []
    assert files.execute("SELECT core._file_names(NULL)").fetchall() == []


def test_the_first_state_uses_creation_time_and_actor(files):
    blob = key(files)
    id = write(files, blob=blob)
    created = files.execute(
        "SELECT created_at, created_by, edited_at, edited_by FROM core.record WHERE id = %s",
        (id,),
    ).fetchone()
    assert created[2:] == (None, None)
    assert file_versions(files, name="design/part") == [(blob, *created[:2])]


def test_three_changes_in_one_statement_share_a_time_and_break_ties_by_row(files):
    a, b, c = key(files), key(files, b"B"), key(files, b"C")
    # WITH ORDINALITY and ORDER BY also define the order of writes to one name.
    ids = files.execute(
        """SELECT core._file_set('design/part', 'writer', u.blob, u.expect)
        FROM ROWS FROM (pg_catalog.unnest(%s::bytea[]), pg_catalog.unnest(%s::bytea[]))
        WITH ORDINALITY AS u(blob, expect, ord)
        ORDER BY u.ord""",
        ([a, b, c], [None, a, b]),
    ).fetchall()
    assert len({id for (id,) in ids}) == 1
    states = file_versions(files, name="design/part")
    assert [blob for blob, _, _ in states] == [c, b, a]
    assert len({at for _, at, _ in states}) == 1


def test_a_conflict_in_the_third_array_change_rolls_back_the_whole_savepoint(files):
    a, b = key(files), key(files, b"B")
    write(files, name="third", blob=a)
    before = snapshot(files)
    with files.transaction():
        with pytest.raises(psycopg.Error) as raised, files.transaction():
            files.execute(
                """SELECT core._file_set(u.name, 'editor', %s, NULL)
                FROM pg_catalog.unnest(%s::text[]) WITH ORDINALITY AS u(name, ord)
                ORDER BY u.ord""",
                (b, ["first", "second", "third"]),
            ).fetchall()
        assert raised.value.sqlstate == "PDC01"
        assert snapshot(files) == before
        # The outer transaction remains usable after the failed savepoint.
        assert write(files, name="after", blob=b)


def test_file_wrappers_leave_all_writes_to_the_callers_rollback(files):
    blob = key(files)
    before = snapshot(files)
    with pytest.raises(RuntimeError), files.transaction():
        write(files, blob=blob)
        write(files, expect=blob)
        assert file_id(files, name="design/part") is not None
        assert len(file_versions(files, name="design/part")) == 2
        assert file_names(files) == []
        raise RuntimeError
    assert snapshot(files) == before


def test_two_first_writers_serialize_on_the_alias_lock_and_one_gets_the_conflict(files):
    blob = key(files)
    started = threading.Event()
    pids = []

    def competing_write():
        with psycopg.connect(address_of(files)) as connection:
            connection.execute("SET LOCAL statement_timeout = '5s'")
            pids.append(connection.info.backend_pid)
            started.set()
            try:
                with connection.transaction():
                    write(connection, blob=blob)
            except Conflict as error:
                return error.sqlstate, error.name, error.present
        return None

    with ThreadPoolExecutor(max_workers=1) as executor:
        with files.transaction():
            id = write(files, blob=blob)
            future = executor.submit(competing_write)
            assert started.wait(3)
            deadline = time.monotonic() + 3
            # Autocommit refreshes pg_stat_activity on each observation.
            with psycopg.connect(address_of(files), autocommit=True) as observer:
                while time.monotonic() < deadline:
                    waiting = observer.execute(
                        "SELECT wait_event FROM pg_catalog.pg_stat_activity WHERE pid = %s",
                        (pids[0],),
                    ).fetchone()
                    if waiting == ("advisory",):
                        break
                    threading.Event().wait(0.01)
                else:
                    pytest.fail(
                        "The competing file write did not wait for the alias lock"
                    )
        assert future.result(timeout=5) == ("PDC01", "design/part", blob)
    assert files.execute("SELECT id FROM core.record").fetchall() == [(id,)]
    assert files.execute("SELECT record FROM core.alias").fetchall() == [(id,)]


def test_a_file_under_a_thing_retires_with_it_and_still_answers_versions(files):
    root = new(files)
    a, b = key(files), key(files, b"B")
    id = write(files, root=root, blob=a)
    write(files, root=root, blob=b, expect=a)
    before = file_versions(files, name="design/part")
    assert retire(files, ids=[root], actor="writer") == [root, id]
    assert (
        row(files, "record", id)["retired_at"]
        == row(files, "record", root)["retired_at"]
    )
    assert file_versions(files, name="design/part") == before
    assert file_names(files) == ["design/part"]


def test_writing_a_retired_file_moves_it_before_restore_and_keeps_its_states(files):
    old_root, new_root = new(files), new(files)
    a, b, c = key(files), key(files, b"B"), key(files, b"C")
    id = write(files, root=old_root, blob=a)
    write(files, root=old_root, blob=b, expect=a)
    before = file_versions(files, name="design/part")
    retire(files, ids=[old_root], actor="writer")
    assert write(files, root=new_root, blob=c, expect=b, actor="editor") == id
    record = row(files, "record", id)
    assert record["root"] == new_root and record["retired_at"] is None
    assert row(files, "record", old_root)["retired_at"] is not None
    assert file_versions(files, name="design/part")[1:] == before


def test_a_file_can_move_between_roots_and_become_rootless(files):
    first, second = new(files), new(files)
    blob = key(files)
    id = write(files, root=first, blob=blob)
    assert write(files, root=second, blob=blob, expect=blob) == id
    assert row(files, "record", id)["root"] == second
    assert write(files, blob=blob, expect=blob) == id
    assert row(files, "record", id)["root"] is None
    assert len(file_versions(files, name="design/part")) == 1


def test_changing_a_files_root_clears_its_old_parent(files):
    first, second = new(files), new(files)
    parent = new(files, type="piece", root=first)
    blob = key(files)
    id = write(files, root=first, blob=blob)
    move(files, id=id, parent=parent, actor="writer")
    assert write(files, root=second, blob=blob, expect=blob) == id
    record = row(files, "record", id)
    assert record["root"] == second and record["parent"] is None


def test_a_retired_file_can_be_moved_to_no_root_and_restored(files):
    root = new(files)
    blob = key(files)
    id = write(files, root=root, blob=blob)
    retire(files, ids=[root], actor="writer")
    assert write(files, blob=blob, expect=blob) == id
    record = row(files, "record", id)
    assert record["root"] is None and record["retired_at"] is None
    assert len(file_versions(files, name="design/part")) == 1


def test_a_retired_file_can_be_restored_in_its_existing_live_root(files):
    root = new(files)
    blob = key(files)
    id = write(files, root=root, blob=blob)
    retire(files, ids=[id], actor="writer")
    assert write(files, root=root, blob=blob, expect=blob) == id
    assert row(files, "record", id)["retired_at"] is None


def test_a_conflict_does_not_move_or_restore_a_retired_file(files):
    first, second = new(files), new(files)
    blob = key(files)
    write(files, root=first, blob=blob)
    retire(files, ids=[first], actor="writer")
    before = snapshot(files)
    with pytest.raises(Conflict), files.transaction():
        write(files, root=second, blob=blob)
    assert snapshot(files) == before


def test_an_existing_file_alias_must_match_the_supplied_file_structure(files):
    id = new(files)
    alias_put(files, scheme="file", value="design/part", record=id, actor="writer")
    before = snapshot(files)
    with (
        pytest.raises(psycopg.Error, match="Point the file alias"),
        files.transaction(),
    ):
        write(files)
    assert snapshot(files) == before


@pytest.mark.parametrize(
    "field,value", [("title", "other"), ("text", "text"), ("data", {})]
)
def test_file_writes_refuse_records_changed_to_nonfile_content(files, field, value):
    id = write(files)
    edit(files, id=id, actor="writer", **{field: value})
    with pytest.raises(psycopg.Error, match="Point the file alias"):
        write(files)


def test_an_existing_file_cannot_silently_change_its_registered_type(files):
    write(files)
    with pytest.raises(psycopg.Error, match="supplied history type"):
        write(files, type="asset")


def test_versions_do_not_include_nonversion_replacement_predecessors(files):
    blob = key(files)
    id = write(files, blob=blob)
    predecessor = new(files)
    replace(files, olds=[predecessor], news=[id], actor="writer")
    assert len(file_versions(files, name="design/part")) == 1


def test_file_names_match_prefixes_literally_and_sort_by_bytes(files):
    names = ["a%/x", "abc/x", "a_/x", "a\\/x", "a%/A", "é", "Z", "z", "Ä"]
    blob = key(files)
    for name in names:
        write(files, name=name, blob=blob)
    write(files, name="a%/removed")
    other = new(files, blob=blob)
    alias_put(files, scheme="other", value="a%/other", record=other, actor="writer")
    assert file_names(files) == sorted(names, key=lambda value: value.encode("utf-8"))
    assert file_names(files, prefix="a%/") == ["a%/A", "a%/x"]
    assert file_names(files, prefix="a_/") == ["a_/x"]
    assert file_names(files, prefix="a\\/") == ["a\\/x"]
    assert file_names(files, prefix="absent") == []


def test_alias_values_use_c_collation_and_file_names_distinguish_case(files):
    assert (
        files.execute("""SELECT attcollation = 'pg_catalog."C"'::pg_catalog.regcollation
        FROM pg_catalog.pg_attribute
        WHERE attrelid = 'core.alias'::pg_catalog.regclass AND attname = 'value'""").fetchone()
        == (True,)
    )
    blob = key(files)
    upper = write(files, name="A", blob=blob)
    lower = write(files, name="a", blob=blob)
    assert upper != lower
    assert file_id(files, name="A") == upper and file_id(files, name="a") == lower
    assert file_names(files, prefix="A") == ["A"]


@pytest.mark.parametrize(
    "prefix", ["é", "\ud7ff", "\ue000", "\U0010ffff", "a\U0010ffff"]
)
def test_prefix_ranges_handle_unicode_boundaries(files, prefix):
    blob = key(files)
    for name in [prefix, prefix + "/child", "unrelated"]:
        write(files, name=name, blob=blob)
    assert file_names(files, prefix=prefix) == [prefix, prefix + "/child"]


def test_a_prefix_listing_plan_reads_a_range_of_the_alias_primary_key(files):
    blob = key(files)
    files.execute(
        """SELECT core._file_set('item/' || i::text, 'writer', %s)
        FROM pg_catalog.generate_series(1, 2000) AS g(i)""",
        (blob,),
    ).fetchall()
    write(files, name="needle/a", blob=blob)
    write(files, name="needle/b", blob=blob)
    files.execute("ANALYZE core.alias")
    files.execute("ANALYZE core.record")
    # SET search_path prevents SQL-function inlining. Explain the actual stored
    # statement so the alias access is visible, without disabling sequential scans.
    source = files.execute(
        "SELECT prosrc FROM pg_catalog.pg_proc WHERE oid = 'core._file_names(text)'::pg_catalog.regprocedure"
    ).fetchone()[0]
    files.execute(sql.SQL("PREPARE listing(text) AS ") + sql.SQL(source))
    plan = files.execute("EXPLAIN (FORMAT JSON) EXECUTE listing('needle/')").fetchone()[
        0
    ][0]["Plan"]

    def nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from nodes(child)

    scans = [node for node in nodes(plan) if node.get("Index Name") == "alias_pkey"]
    assert scans, plan
    assert any(
        "value >=" in node.get("Index Cond", "")
        and "value <" in node.get("Index Cond", "")
        for node in scans
    ), plan
    assert not any(
        node.get("Relation Name") == "alias" and node["Node Type"] == "Seq Scan"
        for node in nodes(plan)
    ), plan
    assert file_names(files, prefix="needle/") == ["needle/a", "needle/b"]


def test_file_writes_refuse_repeatable_read_snapshots(files):
    with files.transaction():
        files.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(psycopg.Error, match="READ COMMITTED"), files.transaction():
            write(files)


def test_file_functions_are_invokers_with_the_declared_volatility_and_safe_path(files):
    functions = {
        "_file_set": "v",
        "_file_id": "s",
        "_file_versions": "s",
        "_file_names": "s",
        "_file_prefix_end": "i",
    }
    definitions = files.execute(
        """SELECT proname, prosecdef, provolatile, proconfig, prosrc
        FROM pg_catalog.pg_proc WHERE pronamespace = 'core'::pg_catalog.regnamespace
        AND proname = ANY(%s)""",
        (list(functions),),
    ).fetchall()
    assert len(definitions) == len(functions)
    for name, definer, volatility, config, source in definitions:
        assert not definer and volatility == functions[name]
        assert config == ["search_path=pg_catalog"]
        assert "LOCK TABLE" not in source.upper()
    assert (
        files.execute("""SELECT count(*) FROM pg_catalog.pg_trigger AS t
        JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid
        WHERE c.relnamespace = 'core'::pg_catalog.regnamespace AND NOT t.tgisinternal""").fetchone()
        == (0,)
    )


def test_all_file_operations_work_with_only_pg_catalog_and_take_no_whole_table_lock(
    files,
):
    root = new(files)
    blob = key(files)
    with files.transaction():
        id = write(files, root=root, blob=blob)
        write(files, root=root, expect=blob)
        retire(files, ids=[root], actor="writer")
        write(files, blob=blob)
        assert file_id(files, name="design/part") == id
        assert len(file_versions(files, name="design/part")) == 3
        assert file_names(files, prefix="design/") == ["design/part"]
        assert files.execute("SHOW search_path").fetchone() == ("pg_catalog",)
        modes = files.execute("""SELECT DISTINCT l.mode FROM pg_catalog.pg_locks AS l
            JOIN pg_catalog.pg_class AS c ON c.oid = l.relation
            WHERE l.pid = pg_catalog.pg_backend_pid()
            AND c.relnamespace = 'core'::pg_catalog.regnamespace AND c.relkind IN ('r', 'p')""").fetchall()
        assert {mode for (mode,) in modes} <= {
            "AccessShareLock",
            "RowShareLock",
            "RowExclusiveLock",
        }


@pytest.mark.parametrize("detail,present", [("none", None), ("ab" * 32, b"\xab" * 32)])
def test_python_file_conflicts_expose_database_details_without_a_server(
    detail, present
):
    connection = Mock()
    error = psycopg.DatabaseError(info={ord("C"): b"PDC01", ord("D"): detail.encode()})
    error.sqlstate = "PDC01"
    connection.execute.side_effect = error
    with pytest.raises(Conflict) as raised:
        file_set(connection, name="a'b\nfile", actor="writer", blob=None)
    assert raised.value.name == "a'b\nfile"
    assert raised.value.present == present
    assert raised.value.__cause__ is error


def test_python_file_conflicts_do_not_invent_missing_database_details():
    connection = Mock()
    error = psycopg.DatabaseError()
    error.sqlstate = "PDC01"
    connection.execute.side_effect = error
    with pytest.raises(Conflict) as raised:
        file_set(connection, name="file", actor="writer", blob=None)
    assert raised.value.name is None and raised.value.present is None
