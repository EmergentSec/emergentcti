"""Migration 013 (threat-intel feed items) on SQLite: up, down, up; model parity."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError

from cti.models.threat_intel import ThreatIntelItem

MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "013_add_threat_intel_items.py"
)


def load_migration():  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location("cti_test_migration_013", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(migration, connection: sa.Connection, direction: str) -> None:  # type: ignore[no-untyped-def]
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration, direction)()


def _insert(connection: sa.Connection, **overrides: object) -> None:
    row: dict[str, object] = {
        "id": uuid.uuid4().hex,
        "dedupe_key": uuid.uuid4().hex,
        "source_name": "NVD",
        "item_type": "cve",
        "title": "t",
        "description": "d",
        "tlp": "clear",
        **overrides,
    }
    columns = ", ".join(row)
    params = ", ".join(f":{name}" for name in row)
    connection.execute(
        sa.text(f"INSERT INTO threat_intel_items ({columns}) VALUES ({params})"), row
    )


def test_up_down_up_on_sqlite() -> None:
    migration = load_migration()
    assert (migration.revision, migration.down_revision) == ("013", "012")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        _run(migration, connection, "upgrade")
        _insert(connection, dedupe_key="same")
        _insert(connection, tlp=None)
        for bad in ({"dedupe_key": "same"}, {"tlp": "purple"}, {"title": None}):
            with pytest.raises(IntegrityError), connection.begin_nested():
                _insert(connection, **bad)
        _run(migration, connection, "downgrade")
        assert "threat_intel_items" not in sa.inspect(connection).get_table_names()
        _run(migration, connection, "upgrade")
        count = connection.exec_driver_sql("SELECT count(*) FROM threat_intel_items").scalar()
        assert count == 0


def test_model_matches_migration() -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        _run(load_migration(), connection, "upgrade")
        migrated = sa.MetaData()
        migrated.reflect(connection)
    table = ThreatIntelItem.__table__
    assert isinstance(table, sa.Table)
    reflected = migrated.tables[table.name]
    assert set(table.columns.keys()) == set(reflected.columns.keys())
    for name, column in table.columns.items():
        assert column.nullable == reflected.columns[name].nullable, name
        assert column.primary_key == reflected.columns[name].primary_key, name
    assert {i.name: [c.name for c in i.columns] for i in table.indexes} == {
        i.name: [c.name for c in i.columns] for i in reflected.indexes
    }
