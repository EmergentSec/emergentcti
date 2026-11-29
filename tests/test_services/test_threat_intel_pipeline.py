"""Unit tests for threat-intel skills and prompt builders."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cti.services.ai import outbound
from cti.services.threat_intel import pipeline
from cti.services.threat_intel.feed_aggregator import FeedAggregator, FeedAggregatorError


def test_list_skills_includes_core_package() -> None:
    ids = {skill["id"] for skill in pipeline.list_skills()}
    assert ids == {"feed_aggregator", "threat_researcher", "threat_report_writer"}


def test_skills_have_no_anna_branding() -> None:
    for skill in pipeline.list_skills():
        body = pipeline.load_skill(skill["id"]).casefold()
        assert "anna" not in body
        assert "ostra" not in body


def test_load_skill_rejects_path_escape() -> None:
    with pytest.raises(pipeline.ThreatIntelError) as exc:
        pipeline.load_skill("../secrets")
    assert exc.value.status_code == 404


def test_list_skills_does_not_expose_server_paths() -> None:
    for skill in pipeline.list_skills():
        assert set(skill) == {"id", "title"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://example.com/a", "https://example.com/a"),
        ("HTTP://example.com", "HTTP://example.com"),
        ("javascript:alert(1)", None),
        ("data:text/html,x", None),
        ("file:///etc/passwd", None),
        ("//example.com", None),
        ("https:///nohost", None),
        ("https://exa mple.com", None),
        ("https://example.com/\nx", None),
        ("https://[bad", None),
        ("https://example.com/" + "a" * 2048, None),
        (None, None),
        (5, None),
    ],
)
def test_safe_source_url(value: object, expected: str | None) -> None:
    assert pipeline.safe_source_url(value) == expected


def test_clean_item_bounds_and_types() -> None:
    cleaned = pipeline.clean_item(
        {
            "source": "s" * 900,
            "type": "cve",
            "title": "t\x00itle",
            "link": "javascript:alert(1)",
            "description": ["not", "text"],
            "severity": "HIGH",
            "cvss_score": "9.8",
            "published": None,
        },
        tlp="clear",
    )
    assert len(cleaned["source_name"]) == 255
    assert cleaned["title"] == "title"
    assert cleaned["link"] is None
    assert cleaned["description"] == ""
    assert cleaned["cvss_score"] is None
    assert cleaned["tlp"] == "clear"


def test_source_markings_fail_closed() -> None:
    markings = pipeline.source_markings(
        {
            "rss_feeds": [
                {"name": "SANS ISC", "url": "https://isc.sans.edu/rssfeed.xml"},  # shipped
                {"name": "Renamed", "url": "https://evil.example/rssfeed.xml"},
                {"name": "Krebs on Security", "url": "https://private.example/feed"},
                {"name": "Partner", "url": "https://p.example", "tlp": "green"},
                {"name": "Typo", "url": "https://t.example", "tlp": "grene"},
                {"name": "Dup", "url": "https://isc.sans.edu/rssfeed.xml"},
                {"name": "Dup", "url": "https://d.example", "tlp": "red"},
            ]
        }
    )
    assert markings == {
        "SANS ISC": "clear",
        "Renamed": None,
        "Krebs on Security": None,  # a familiar name does not make a URL public
        "Partner": "green",
        "Typo": None,
        "Dup": "red",
    }


def test_title_and_footer_helpers() -> None:
    body = "# CVE-2026-1 — Title\n\n## Executive Summary\n\nHello world.\n\n## Next\n\nx\n"
    assert pipeline._title_from_markdown(body, "fallback") == "CVE-2026-1 — Title"
    assert pipeline._summary_from_markdown(body) == "Hello world."
    with_footer = body + "\nMISTAKES: none\nFRICTION: none\nWISHES: none\n"
    cleaned = outbound.strip_telemetry_footer(with_footer)
    assert "MISTAKES" not in cleaned


def test_feed_aggregator_missing_config(tmp_path: Path) -> None:
    with pytest.raises(FeedAggregatorError):
        FeedAggregator(str(tmp_path / "missing.json"))


def test_feed_aggregator_loads_example_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    example = (
        Path(__file__).resolve().parents[2] / "src/cti/services/threat_intel/config.example.json"
    )
    config_path = tmp_path / "config.json"
    config_path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("NVD_API_KEY", "env-test-key")
    aggregator = FeedAggregator(str(config_path))
    assert aggregator.config["nvd"]["api_key"] == "env-test-key"
    assert "US-CERT CISA" in {feed["name"] for feed in aggregator.config["rss_feeds"]}


def test_fetch_feeds_with_empty_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = {
        "log_file": str(tmp_path / "feed.log"),
        "log_level": "ERROR",
        "state_file": str(tmp_path / "state.json"),
        "rss_feeds": [],
        "nvd": {"enabled": False},
        "vendors": [],
        "filters": {"keywords": [], "severity": [], "products": []},
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    result = pipeline.fetch_feeds(config_path=str(config_path), data_dir=str(tmp_path / "data"))
    assert result.total_items == 0
    assert result.items == []


def test_feed_aggregator_does_not_write_log_file_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The container runs as a non-root user in a root-owned workdir: no cwd writes."""
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"log_file": "feed.log", "log_level": "INFO", "rss_feeds": []}),
        encoding="utf-8",
    )
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    FeedAggregator(str(config_path))
    assert list(workdir.iterdir()) == []


def test_default_data_dir_comes_from_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cti.core.config import get_settings

    target = tmp_path / "ti-data"
    monkeypatch.setenv("THREAT_INTEL_DATA_DIR", str(target))
    get_settings.cache_clear()
    try:
        config, data = pipeline.resolve_paths()
    finally:
        get_settings.cache_clear()
    assert data == target
    assert config == target / "config.json"
    assert config.is_file()


def test_unwritable_data_dir_raises_threat_intel_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deny(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", "data")

    monkeypatch.setattr(Path, "mkdir", deny)
    with pytest.raises(pipeline.ThreatIntelError) as excinfo:
        pipeline.resolve_paths(data_dir=str(tmp_path / "nope"))
    assert excinfo.value.status_code == 500
    assert "THREAT_INTEL_DATA_DIR" in excinfo.value.message
    assert str(tmp_path) not in excinfo.value.message


def test_seen_state_is_saved_only_when_committed(tmp_path: Path) -> None:
    """Items marked seen before they are stored would be lost for good."""
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"state_file": "state.json", "rss_feeds": []}))
    data = tmp_path / "data"
    result = pipeline.fetch_feeds(config_path=str(config_path), data_dir=str(data))
    assert not (data / "state.json").exists()
    result.commit_state()
    assert (data / "state.json").exists()
