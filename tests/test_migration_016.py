"""Migration 016: reports.ai_kev, up and down on PostgreSQL, and model parity."""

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
    module = load("016")
    assert (module.revision, module.down_revision) == ("016", "015")


@pytest.fixture
def connection() -> Iterator[sa.Connection]:
    url = os.getenv("CTI_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set CTI_TEST_POSTGRES_URL: earlier revisions are PostgreSQL only")
    engine = sa.create_engine(url.replace("psycopg_async", "psycopg"))
    schema = f"m016_{uuid.uuid4().hex}"
    with engine.connect() as conn:
        conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
        conn.execute(sa.text(f"SET search_path TO {schema}"))
        for path in sorted(VERSIONS.glob("0*.py")):
            if path.name < "016":
                run(conn, path.name[:3])
        yield conn
        conn.rollback()
    engine.dispose()


def insert(connection: sa.Connection, ai: bool, **values: object) -> None:
    columns = {"title": "t", "origin": "internal", "is_ai_generated": ai, **values}
    names = ", ".join(columns)
    params = ", ".join(
        f"CAST(:{c} AS json)" if c in ("ai_sources", "ai_kev") else f":{c}" for c in columns
    )
    connection.execute(sa.text(f"INSERT INTO reports ({names}) VALUES ({params})"), columns)


def refused(connection: sa.Connection, ai: bool, **values: object) -> None:
    with pytest.raises((IntegrityError, DataError)), connection.begin_nested():
        insert(connection, ai, **values)


def test_up_down_up_with_rows(connection: sa.Connection) -> None:
    insert(connection, True, ai_sources='["https://a.example/"]')
    insert(connection, True, ai_model="m")
    insert(connection, False)
    run(connection, "016")
    stored = connection.execute(
        sa.text("SELECT ai_kev, ai_sources FROM reports WHERE ai_sources IS NOT NULL")
    ).one()
    assert tuple(stored) == (None, ["https://a.example/"])
    insert(connection, True, ai_kev='{"status": "no_cve"}')
    refused(connection, False, ai_kev='{"status": "no_cve"}')
    refused(connection, False, ai_sources="[]")  # The older rules still hold.
    refused(connection, False, ai_model="m")

    run(connection, "016", "downgrade")
    assert "ai_kev" not in {c["name"] for c in sa.inspect(connection).get_columns("reports")}
    assert connection.scalar(sa.text("SELECT count(*) FROM reports")) == 4
    refused(connection, False, ai_sources="[]")

    run(connection, "016")
    insert(connection, True, ai_kev='{"status": "listed"}')
    refused(connection, False, ai_kev='{"status": "listed"}')


def test_model_matches(connection: sa.Connection) -> None:
    run(connection, "016")
    inspector = sa.inspect(connection)
    columns = {c["name"]: c for c in inspector.get_columns("reports")}
    table = Report.__table__
    assert isinstance(table, sa.Table)
    assert set(columns) == set(table.columns.keys())
    assert columns["ai_kev"]["nullable"] is True
    checks = {c["name"] for c in inspector.get_check_constraints("reports")}
    assert checks == {str(c.name) for c in table.constraints if isinstance(c, sa.CheckConstraint)}
