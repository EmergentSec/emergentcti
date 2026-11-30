"""Migration 014: a higher default output limit, only for rows no admin changed."""

from __future__ import annotations

import importlib.util
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from cti.core.config import Settings
from cti.models.ai_usage import DEFAULT_MAX_OUTPUT_TOKENS

if TYPE_CHECKING:
    from collections.abc import Iterator

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def load(number: str) -> Any:
    [path] = VERSIONS.glob(f"{number}_*.py")
    spec = importlib.util.spec_from_file_location(f"cti_test_migration_{number}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(connection: sa.Connection, number: str, direction: str = "upgrade") -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(load(number), direction)()


def engines() -> list[str]:
    url = os.getenv("CTI_TEST_POSTGRES_URL")
    return ["sqlite://", *([url.replace("psycopg_async", "psycopg")] if url else [])]


@pytest.fixture(params=engines(), ids=lambda url: url.partition(":")[0])
def connection(request: pytest.FixtureRequest) -> Iterator[sa.Connection]:
    engine = sa.create_engine(request.param)
    schema = f"m014_{uuid.uuid4().hex}"
    with engine.connect() as conn:
        if engine.dialect.name == "postgresql":
            conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
            conn.execute(sa.text(f"SET search_path TO {schema}"))
            before = [p.name[:3] for p in sorted(VERSIONS.glob("0*.py")) if p.name < "014"]
        else:  # Some earlier revisions are PostgreSQL only.
            conn.exec_driver_sql("CREATE TABLE users (id CHAR(32) PRIMARY KEY)")
            before = ["010", "011"]
        for number in before:
            run(conn, number)
        yield conn
        conn.rollback()
    engine.dispose()


def set_row(connection: sa.Connection, *, limit: int = 1024, age_days: float = 0) -> None:
    table = sa.table(
        "ai_usage_policy",
        sa.column("max_output_tokens", sa.Integer),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    when = datetime.now(UTC) - timedelta(days=age_days)
    connection.execute(table.update().values(max_output_tokens=limit, updated_at=when))


def add_event(connection: sa.Connection, action: str) -> None:
    from cti.models.audit import AuditEvent

    connection.execute(
        sa.insert(AuditEvent.__table__).values(
            id=uuid.uuid4(),
            occurred_at=datetime.now(UTC),
            actor_type="user",
            action=action,
            resource_type="x",
            outcome="succeeded",
        )
    )


def limit(connection: sa.Connection) -> int:
    return int(connection.scalar(sa.text("SELECT max_output_tokens FROM ai_usage_policy")) or 0)


def test_revisions() -> None:
    module = load("014")
    assert (module.revision, module.down_revision) == ("014", "013")


def test_a_fresh_install_gets_the_application_default(connection: sa.Connection) -> None:
    run(connection, "014")
    assert limit(connection) == DEFAULT_MAX_OUTPUT_TOKENS == 16000


def test_other_audit_events_do_not_matter(connection: sa.Connection) -> None:
    add_event(connection, "ai_pricing.update")
    run(connection, "014")
    assert limit(connection) == 16000


def test_an_admin_who_set_the_old_default_keeps_it(connection: sa.Connection) -> None:
    add_event(connection, "ai_usage_policy.update")
    run(connection, "014")
    assert limit(connection) == 1024


@pytest.mark.parametrize("value", [11500, 1023, 1025])
def test_another_value_is_kept(connection: sa.Connection, value: int) -> None:
    set_row(connection, limit=value)
    run(connection, "014")
    assert limit(connection) == value


@pytest.mark.parametrize(("age", "expected"), [(28, 16000), (30, 1024), (400, 1024)])
def test_an_old_row_is_kept_because_its_event_may_be_gone(
    connection: sa.Connection, age: int, expected: int
) -> None:
    set_row(connection, age_days=age)
    run(connection, "014")
    assert limit(connection) == expected


def test_the_audit_log_is_kept_longer_than_the_rule_looks_back() -> None:
    field = Settings.model_fields["AUDIT_RETENTION_DAYS"]
    [minimum] = [m.ge for m in field.metadata if hasattr(m, "ge")]
    assert minimum > load("014").LOOK_BACK_DAYS


def test_down_and_up_again(connection: sa.Connection) -> None:
    run(connection, "014")
    run(connection, "014", "downgrade")
    assert limit(connection) == 16000  # Values stay; only the column default returns.
    connection.execute(sa.text("DELETE FROM ai_usage_policy"))
    connection.execute(sa.text("INSERT INTO ai_usage_policy (id) VALUES (1)"))
    assert limit(connection) == 1024
    run(connection, "014")
    connection.execute(sa.text("DELETE FROM ai_usage_policy"))
    connection.execute(sa.text("INSERT INTO ai_usage_policy (id) VALUES (1)"))
    assert limit(connection) == 16000
    with pytest.raises(sa.exc.IntegrityError), connection.begin_nested():
        connection.execute(sa.text("UPDATE ai_usage_policy SET max_output_tokens = 32001"))
