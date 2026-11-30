"""Unit tests for threat-intel skills and prompt builders."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cti.services.ai import feed_text
from cti.services.threat_intel import feed_config, pipeline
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
    markings = feed_config.source_markings(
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


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ({"tlp": "clear"}, {"tlp": "red"}, "red"),
        ({"tlp": "green"}, {}, None),
        ({}, {"tlp": "amber"}, "amber"),
        ({"tlp": "clear"}, {"tlp": "green"}, "green"),
    ],
)
def test_feeds_sharing_a_name_take_the_tightest_marking(first, second, expected, reverse) -> None:
    feeds = [{"name": "Dup", "url": "https://d.example", **extra} for extra in (first, second)]
    if reverse:
        feeds.reverse()
    assert feed_config.source_markings({"rss_feeds": feeds}) == {"Dup": expected}


ISC = "https://isc.sans.edu/rssfeed.xml"


@pytest.mark.parametrize(
    ("feed", "fetched_from", "expected"),
    [
        ({"url": ISC}, "https://isc.sans.edu", "clear"),
        ({"url": ISC}, "https://ISC.sans.edu.:443/x", "clear"),
        ({"url": ISC}, "https://intranet.example", None),
        ({"url": ISC}, "http://isc.sans.edu", None),
        ({"url": ISC}, "https://isc.sans.edu:8443", None),
        ({"url": ISC}, "https://isc.sans.edu.evil.example", None),
        ({"url": ISC}, "https://isc.sans.edu@evil.example", None),
        ({"url": ISC}, None, None),
        ({"url": ISC}, 5, None),
        ({"url": ISC, "tlp": "green"}, None, "green"),  # declared, not a default
        ({"url": "https://p.example"}, "https://p.example", None),
    ],
)
def test_default_clear_needs_the_configured_host(feed, fetched_from, expected) -> None:
    raw = {"source": "SANS", "type": "feed", "fetched_from": fetched_from}
    markings = feed_config.FetchedMarkings({"rss_feeds": [{"name": "SANS", **feed}]})
    assert markings.of(raw) == expected


def test_a_redirected_twin_of_a_restricted_feed_stays_restricted() -> None:
    feeds = [{"name": "Dup", "url": ISC}, {"name": "Dup", "url": "https://d.example", "tlp": "red"}]
    markings = feed_config.FetchedMarkings({"rss_feeds": feeds})
    assert markings.of({"source": "Dup", "type": "feed", "fetched_from": None}) == "red"


@pytest.mark.parametrize(
    ("source", "kind", "fetched_from", "expected"),
    [
        ("NVD", "cve", "https://services.nvd.nist.gov", "clear"),
        ("NVD", "cve", "https://evil.example", None),
        ("NVD", "cve", None, None),
        ("Microsoft", "advisory", "https://api.msrc.microsoft.com", "clear"),
        ("Microsoft", "advisory", "https://services.nvd.nist.gov", None),
        ("Cisco", "advisory", "https://sec.cloudapps.cisco.com", "clear"),
        ("Cisco", "advisory", None, None),
        ("Other", "advisory", "https://services.nvd.nist.gov", None),
        ("NVD", "feed", "https://services.nvd.nist.gov", None),
    ],
)
def test_builtin_clear_needs_the_builtin_host(source, kind, fetched_from, expected) -> None:
    raw = {"source": source, "type": kind, "fetched_from": fetched_from}
    assert feed_config.FetchedMarkings({}).of(raw) == expected


def test_builtin_origins_match_the_aggregator() -> None:
    code = Path(feed_config.__file__).with_name("feed_aggregator.py").read_text()
    for name, origin in feed_config.BUILTIN_ORIGINS.items():
        assert f'"{name}"' in code and f'"{origin}/' in code


@pytest.mark.parametrize(
    "tag",
    [
        {"term": "TLP:RED"},
        {"term": "RED", "scheme": "TLP"},
        {"term": "x", "label": "TLP:RED"},
        {"term": "red", "scheme": "https://x.example/tlp"},
    ],
)
def test_category_markings_are_scanned(tag) -> None:
    raw = {"source": "S", "title": "t", "raw": {"tags": [{"term": "news"}, tag]}}
    assert pipeline.clean_item(raw, tlp="clear")["tlp"] == "red"


def test_a_permissive_category_passes() -> None:
    for tag in ({"term": "TLP:CLEAR"}, {"term": "CLEAR", "scheme": "TLP"}):
        raw = {"source": "S", "title": "t", "raw": {"tags": [{"term": "news"}, tag]}}
        assert pipeline.clean_item(raw, tlp="clear")["tlp"] == "clear"


@pytest.mark.parametrize("raw", [None, [], "x", {"tags": None}, {"tags": [None, 5, {}]}])
def test_unusable_categories_are_ignored(raw) -> None:
    assert pipeline.clean_item({"source": "S", "raw": raw}, tlp="clear")["tlp"] == "clear"


@pytest.mark.parametrize(
    "field", ["title", "description", "source", "published", "severity", "cve_id", "link", "type"]
)
def test_every_fetched_field_is_scanned(field) -> None:
    value = "https://x.example/tlp:red" if field == "link" else "TLP:RED"
    assert pipeline.clean_item({field: value}, tlp="clear")["tlp"] == "red"


@pytest.mark.parametrize("score", [10**400, -(10**400), float("nan"), float("inf"), True, "9"])
def test_unusable_scores_are_dropped(score) -> None:
    assert pipeline.clean_item({"cvss_score": score}, tlp="clear")["cvss_score"] is None


SECRET = "sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA"


@pytest.mark.parametrize(
    ("field", "column", "limit"),
    [
        ("title", "title", 1000),
        ("description", "description", 100_000),
        ("source", "source_name", 255),
        ("published", "published", 128),
        ("severity", "severity", 32),
        ("cve_id", "cve_id", 64),
    ],
)
def test_storage_cut_never_splits_a_secret(field, column, limit) -> None:
    text = "x" * (limit - 11) + " " + SECRET
    stored = pipeline.clean_item({field: text}, tlp="clear")[column]
    assert len(stored) <= limit
    assert "sk-ant" not in stored
    assert stored.endswith("x [REDACTED]")


def test_stored_link_holds_no_credentials() -> None:
    raw = {"link": "https://u:S3CRET@h.example/a?id=1&token=S3CRET"}
    assert pipeline.clean_item(raw, tlp="clear")["link"] == (
        "https://h.example/a?id=1&token=REDACTED"
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("# Real\n", "Real"),
        ("#\n# Second\n", "Second"),
        ("# \u200b\n\nx", "fallback"),
        ("# a\u202eb\tc\x00\n", "ab c"),
        ("# " + "t" * 900, "t" * 500),
        ("no heading", "fallback"),
    ],
)
def test_title_is_one_visible_line(body, expected) -> None:
    assert pipeline._title_from_markdown(body, "fallback") == expected


def test_title_has_a_last_resort() -> None:
    assert pipeline._title_from_markdown("x", "\u3164") == "Threat intel report"


CONFIG_ERRORS = [
    ("[]", "top level"),
    ("null", "top level"),
    ("{nope", "valid JSON"),
    ("[" * 100_000, "valid JSON"),
    ('{"rss_feeds": null}', "rss_feeds"),
    ('{"rss_feeds": {}}', "rss_feeds"),
    ('{"rss_feeds": [{}]}', "url"),
    ('{"rss_feeds": ["x"]}', "entry 1"),
    ('{"rss_feeds": [null]}', "entry 1"),
    ('{"rss_feeds": [{"url": 5}]}', "url"),
    ('{"rss_feeds": [{"url": "https://h", "name": 5}]}', "name"),
    ('{"rss_feeds": [{"url": "https://h", "name": " "}]}', "name"),
    ('{"nvd": []}', "nvd"),
    ('{"nvd": {"days_back": "S3CRET"}}', "days_back"),
    ('{"nvd": {"days_back": 1e999}}', "days_back"),
    ('{"nvd": {"days_back": NaN}}', "days_back"),
    ('{"nvd": {"api_key": 5}}', "api_key"),
    ('{"vendors": {}}', "vendors"),
    ('{"vendors": ["x"]}', "vendors"),
    ('{"vendors": [{"name": 5}]}', "vendors"),
    ('{"filters": []}', "filters"),
    ('{"filters": {"keywords": "x"}}', "keywords"),
    ('{"filters": {"severity": [5]}}', "severity"),
    ('{"state_file": ""}', "state_file"),
    ('{"state_file": 5}', "state_file"),
]


@pytest.mark.parametrize(("text", "named"), CONFIG_ERRORS)
def test_malformed_configuration_is_named(tmp_path: Path, text: str, named: str) -> None:
    path = tmp_path / "config.json"
    path.write_text(text)
    with pytest.raises(pipeline.ThreatIntelError) as excinfo:
        pipeline.fetch_feeds(config_path=str(path), data_dir=str(tmp_path))
    assert (excinfo.value.status_code, excinfo.value.reason) == (500, "config_invalid")
    assert named in excinfo.value.message
    assert "S3CRET" not in excinfo.value.message
    assert str(tmp_path) not in excinfo.value.message


def test_shipped_configuration_is_valid() -> None:
    feed_config.load_config(feed_config.PACKAGE_DIR / "config.example.json")


def test_saved_json_report_holds_no_link_credentials(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "config.json"
    path.write_text('{"state_file": "state.json"}')
    item = {"title": "t", "link": "https://u:S3CRET@h.example/", "raw": {"S3CRET": 1}}
    monkeypatch.setattr(FeedAggregator, "fetch_rss_feeds", lambda self: [item])
    pipeline.fetch_feeds(config_path=str(path), data_dir=str(tmp_path))
    [saved] = tmp_path.glob("feed_report_*.json")
    assert "S3CRET" not in saved.read_text()


def test_title_and_footer_helpers() -> None:
    body = "# CVE-2026-1 — Title\n\n## Executive Summary\n\nHello world.\n\n## Next\n\nx\n"
    assert pipeline._title_from_markdown(body, "fallback") == "CVE-2026-1 — Title"
    assert pipeline._summary_from_markdown(body) == "Hello world."
    with_footer = body + "\nMISTAKES: none\nFRICTION: none\nWISHES: none\n"
    cleaned = feed_text.strip_telemetry_footer(with_footer)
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
