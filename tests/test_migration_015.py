"""Migration 015: reports.ai_sources, up and down on PostgreSQL, and model parity."""

from __future__ import annotations

import os
import uuid
from typing import TYPE_CHECKING

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DataError, IntegrityError

from cti.models.report import Report
from tests.test_migration_014 import VERSIONS, load, run

if TYPE_CHECKING:
    from collections.abc import Iterator


def test_revisions() -> None:
    module = load("015")
    assert (module.revision, module.down_revision) == ("015", "014")


@pytest.fixture
def connection() -> Iterator[sa.Connection]:
    url = os.getenv("CTI_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set CTI_TEST_POSTGRES_URL: earlier revisions are PostgreSQL only")
    engine = sa.create_engine(url.replace("psycopg_async", "psycopg"))
    schema = f"m015_{uuid.uuid4().hex}"
    with engine.connect() as conn:
        conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
        conn.execute(sa.text(f"SET search_path TO {schema}"))
        for path in sorted(VERSIONS.glob("0*.py")):
            if path.name < "015":
                run(conn, path.name[:3])
        yield conn
        conn.rollback()
    engine.dispose()


def insert(connection: sa.Connection, ai: bool, **values: object) -> None:
    columns = {"title": "t", "origin": "internal", "is_ai_generated": ai, **values}
    names = ", ".join(columns)
    params = ", ".join(f"CAST(:{c} AS json)" if c == "ai_sources" else f":{c}" for c in columns)
    connection.execute(sa.text(f"INSERT INTO reports ({names}) VALUES ({params})"), columns)


def refused(connection: sa.Connection, ai: bool, **values: object) -> None:
    with pytest.raises((IntegrityError, DataError)), connection.begin_nested():
        insert(connection, ai, **values)


def test_up_down_up(connection: sa.Connection) -> None:
    insert(connection, True, ai_model="before")
    insert(connection, False)
    run(connection, "015")
    existing = connection.execute(sa.text("SELECT ai_sources FROM reports")).scalars().all()
    assert existing == [None, None]

    insert(connection, True, ai_sources="[]")
    insert(connection, True, ai_sources='["https://a.example/"]')
    refused(connection, False, ai_sources="[]")
    refused(connection, False, ai_model="m")  # The old rule still holds.
    refused(connection, True, ai_sources="[" + ",".join(['"x"'] * 21) + "]")
    refused(connection, True, ai_sources='{"a": 1}')

    run(connection, "015", "downgrade")
    assert "ai_sources" not in {c["name"] for c in sa.inspect(connection).get_columns("reports")}
    insert(connection, True, ai_model="m")
    refused(connection, False, ai_model="m")

    run(connection, "015")
    insert(connection, True, ai_sources="[]")
    refused(connection, False, ai_sources="[]")


def test_model_matches(connection: sa.Connection) -> None:
    run(connection, "015")
    inspector = sa.inspect(connection)
    columns = {c["name"]: c for c in inspector.get_columns("reports")}
    table = Report.__table__
    assert isinstance(table, sa.Table)
    assert set(columns) == set(table.columns.keys())
    assert columns["ai_sources"]["nullable"] is True
    checks = {c["name"] for c in inspector.get_check_constraints("reports")}
    assert checks == {str(c.name) for c in table.constraints if isinstance(c, sa.CheckConstraint)}
