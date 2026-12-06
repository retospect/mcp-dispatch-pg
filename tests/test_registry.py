"""Registry ownership, complete definitions and caller-owned transactions."""

from datetime import timedelta

import psycopg
import pytest

from mcp_dispatch_pg import Module, Runner
from mcp_dispatch_pg.registry import link_type_put, type_put


def test_type_registration_inserts_every_column_and_equal_rows_do_nothing(content):
    definition = dict(
        slug="paper",
        code="pp",
        module="shelf",
        history=True,
        purge=True,
        summary="card",
        retired_after=timedelta(days=30),
        fields={"source": "text"},
        derive=("summary", "vector@summary"),
        parents=("note",),
    )
    assert type_put(content, **definition)
    assert not type_put(content, **definition)
    assert content.execute(
        "SELECT * FROM core.type WHERE slug = 'paper'"
    ).fetchone() == (
        "paper",
        "pp",
        "shelf",
        True,
        True,
        "card",
        timedelta(days=30),
        {"source": "text"},
        ["summary", "vector@summary"],
        ["note"],
    )


def test_type_registration_updates_the_same_module_and_defaults_replace_old_values(
    content,
):
    assert type_put(
        content,
        slug="paper",
        code="pp",
        module="shelf",
        history=True,
        purge=True,
        summary="card",
        retired_after=timedelta(days=2),
        fields={"source": True},
        derive=["summary"],
        parents=["note"],
    )
    assert type_put(content, slug="paper", code="pa", module="shelf")
    assert not type_put(content, slug="paper", code="pa", module="shelf")
    assert content.execute(
        "SELECT * FROM core.type WHERE slug = 'paper'"
    ).fetchone() == ("paper", "pa", "shelf", False, False, None, None, None, [], None)


def test_type_registration_refuses_a_slug_owned_by_another_module(content):
    with pytest.raises(psycopg.Error, match="slug note belongs to module test"):
        type_put(content, slug="note", code="nt", module="shelf")
    assert content.execute(
        "SELECT module FROM core.type WHERE slug = 'note'"
    ).fetchone() == ("test",)


@pytest.mark.parametrize("slug,module", [("paper", "shelf"), ("cache", "test")])
def test_type_registration_names_the_code_owner_on_insert_and_update(
    content, slug, module
):
    with pytest.raises(
        psycopg.Error, match="code nt belongs to slug note in module test"
    ):
        type_put(content, slug=slug, code="nt", module=module)


@pytest.mark.parametrize("existing", [False, True])
def test_type_registration_preserves_the_tables_retention_check(content, existing):
    if existing:
        assert type_put(content, slug="paper", code="pp", module="shelf")
    with pytest.raises(psycopg.errors.CheckViolation):
        type_put(
            content,
            slug="paper",
            code="pp",
            module="shelf",
            retired_after=timedelta(days=1),
        )


def test_link_type_registration_inserts_every_column_and_is_idempotent(content):
    definition = dict(
        slug="related",
        inverse="typed",
        symmetrical=True,
        acyclic=True,
        single=True,
        src_types=("note", "piece"),
        dst_types=("cache",),
    )
    assert link_type_put(content, **definition)
    assert not link_type_put(content, **definition)
    assert content.execute(
        "SELECT * FROM core.link_type WHERE slug = 'related'"
    ).fetchone() == (
        "related",
        "typed",
        True,
        True,
        True,
        ["note", "piece"],
        ["cache"],
    )


def test_link_type_registration_updates_all_columns_for_the_same_endpoint_module(
    content,
):
    assert link_type_put(
        content,
        slug="related",
        inverse="typed",
        symmetrical=True,
        acyclic=True,
        single=True,
        src_types=["note"],
        dst_types=["cache"],
    )
    definition = dict(slug="related", src_types=["piece"], dst_types=["note"])
    assert link_type_put(content, **definition)
    assert not link_type_put(content, **definition)
    assert content.execute(
        "SELECT * FROM core.link_type WHERE slug = 'related'"
    ).fetchone() == ("related", None, False, False, False, ["piece"], ["note"])


def test_link_type_registration_refuses_a_different_endpoint_module(content):
    assert type_put(content, slug="paper", code="pp", module="shelf")
    with pytest.raises(psycopg.Error, match="slug typed belongs to module test"):
        link_type_put(content, slug="typed", src_types=["paper"], dst_types=["paper"])
    assert content.execute(
        "SELECT src_types, dst_types FROM core.link_type WHERE slug = 'typed'"
    ).fetchone() == (["note"], ["cache"])


@pytest.mark.parametrize(
    "src,dst",
    [
        (None, None),
        ([], []),
        (["note"], None),
        (["missing"], ["note"]),
        (["note"], ["paper"]),
    ],
)
def test_link_types_without_a_provable_owner_can_be_repeated_but_not_changed(
    content, src, dst
):
    assert type_put(content, slug="paper", code="pp", module="shelf")
    definition = dict(slug="unowned", src_types=src, dst_types=dst)
    assert link_type_put(content, **definition)
    assert not link_type_put(content, **definition)
    with pytest.raises(
        psycopg.Error, match="slug unowned belongs to module <undetermined>"
    ):
        link_type_put(content, **definition, single=True)


def test_a_link_type_update_cannot_drop_its_provable_owner(content):
    with pytest.raises(psycopg.Error, match="slug typed belongs to module test"):
        link_type_put(content, slug="typed")


@pytest.mark.parametrize("slug", ["related", "typed"])
def test_link_type_registration_keeps_the_inverse_foreign_key_check(content, slug):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        link_type_put(
            content,
            slug=slug,
            inverse="missing",
            src_types=["note"],
            dst_types=["cache"],
        )


def test_registry_wrappers_roll_back_with_the_callers_migration_transaction(content):
    with pytest.raises(RuntimeError), content.transaction():
        assert type_put(content, slug="paper", code="pp", module="shelf")
        assert not type_put(content, slug="paper", code="pp", module="shelf")
        assert link_type_put(
            content, slug="related", src_types=["paper"], dst_types=["paper"]
        )
        assert not link_type_put(
            content, slug="related", src_types=["paper"], dst_types=["paper"]
        )
        assert content.execute("SHOW search_path").fetchone() == ("pg_catalog",)
        raise RuntimeError("rollback")
    assert (
        content.execute("SELECT slug FROM core.type WHERE slug = 'paper'").fetchall()
        == []
    )
    assert (
        content.execute(
            "SELECT slug FROM core.link_type WHERE slug = 'related'"
        ).fetchall()
        == []
    )


def test_registry_functions_are_usable_in_a_module_migration(address, tmp_path):
    directory = tmp_path / "shelf"
    directory.mkdir()
    (directory / "0001_registry.sql").write_text(
        """
        CREATE SCHEMA shelf;
        DO $$ BEGIN
            IF NOT core.type_put(slug => 'paper', code => 'pp', module => 'shelf')
                OR core.type_put(slug => 'paper', code => 'pp', module => 'shelf') THEN
                RAISE EXCEPTION 'Registration must insert once';
            END IF;
            IF NOT core.link_type_put(slug => 'related', src_types => ARRAY['paper'], dst_types => ARRAY['paper'])
                OR core.link_type_put(slug => 'related', src_types => ARRAY['paper'], dst_types => ARRAY['paper']) THEN
                RAISE EXCEPTION 'Registration must insert once';
            END IF;
        END; $$;
        """,
        encoding="utf-8",
    )
    runner = Runner([Module("shelf", directory)])
    assert runner.migrate(address)[-1].module == "shelf"
    assert runner.migrate(address) == []
    with psycopg.connect(address) as connection:
        assert not type_put(connection, slug="paper", code="pp", module="shelf")
        assert not link_type_put(
            connection, slug="related", src_types=["paper"], dst_types=["paper"]
        )
