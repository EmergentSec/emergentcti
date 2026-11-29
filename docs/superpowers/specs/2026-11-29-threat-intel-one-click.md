# One-click threat-intel reports (PR #44)

Authoritative for the threat-intel pipeline. It adds one narrow exception to the
preview-and-approve rule in `2026-11-02-ai-usage-guardrails.md`. Everything else
in that contract, and in `2026-11-02-audit-history.md`, still applies.

## The exception

An interactive admin's click on "generate report" authorizes sending **one
server-held feed item** to the configured research model, and **the resulting
research** to the configured writer model. There is no preview and no
client-held digest. API keys and non-admins are refused.

It covers server-fetched feed items only. Reports, observables and all other
instance data still need `build_preview` + `approve` with a digest. Neither
prompt may contain instance data. `approve`, `build_preview` and
`gateway.require_approval` are unchanged, and `POST /ai/outbound/preview`
accepts only `report` and `observable`.

## Feed items

`threat_intel_items` (migration 013; separate from 012 because an instance that
already ran 012 from the PR branch would never get the table). Only
`POST /threat-intel/fetch` writes it, from configured feeds. Clients name an item
by id; no endpoint accepts item content. Links are stored only if they are
absolute http(s) URLs.

The fetch runs in a worker thread and uses no database session there. One fetch
runs at a time; another gets 409. The guard is process-local (the image runs one
worker) and a cancelled request keeps it until its thread ends. Seen-state is
saved only after the items are committed, because an item marked seen is never
fetched again.

### TLP

| Source | Marking |
|---|---|
| NVD, Microsoft and Cisco (URLs fixed in code, public) | CLEAR |
| RSS feed with a valid `"tlp"` in its config entry | that marking |
| RSS feed whose **URL** is one shipped in `config.example.json` | CLEAR |
| Any other RSS feed, or an invalid `"tlp"` | Unspecified |

A marking found in the title, description or source name is combined with the
source marking using the observable rule: the most restrictive wins, and any
Unspecified input below AMBER makes the result Unspecified. A `TLP:` label
followed by anything unknown counts as Unspecified. Text can tighten a marking,
never loosen it. The result is stored at fetch time and recomputed before each
provider call; `is_shareable(..., EXTERNAL_AI)` then allows only CLEAR and GREEN.
API keys never see RED items. The saved Report's TLP is left Unspecified.

To use a private or custom feed, an administrator adds for example
`"tlp": "green"` to its `rss_feeds` entry.

## Approvals

Only `cti.services.ai.outbound` may construct `ApprovedOutbound` or
`FeedResearch`; `tests/test_approved_outbound_rule.py` enforces it.

- `approve_feed_research(db, auth, provider, model, item_id)`
- `feed_research(auth, approved, outcome) -> FeedResearch` accepts only a
  complete answer to a research approval held by the same actor.
- `approve_feed_writer(db, auth, provider, model, research, *, environment)`
  reloads the item and re-checks TLP. A changed item or another actor is
  `sharing_not_approved`.

Each builds the whole prompt itself. Packaged skill instructions and the date come
first, then the untrusted preface, then the data in nonce-delimited blocks. Source
text has invisible characters removed, delimiters neutralized, secrets redacted,
and is then truncated (title 1,000 characters, description 20,000, research
60,000). The digest binds provider, model, actor, content, item and stage;
`item_refs` names the feed item. Research is held in memory for the request only.

## Audit and accounting

Both calls pass `before_dispatch`, which writes `ai.request` `initiated` in an
independent transaction. If that write fails, nothing is sent, the reservation is
released and the response is 503. Operations are `threat_research` and
`report_write`; summaries add `item_id`. A truncated or empty answer is recorded
as `failed` with `output_truncated` or `empty_output`. A saved report records
`threat_intel.generate_report`. Titles are model output and are not recorded.

## API (admin, under `/api/v1/threat-intel`)

`Item = {id, source_name, item_type, cve_id|null, title, link|null, description,
severity|null, cvss_score|null, published|null, tlp|null, fetched_at}`.

- `GET /skills` → `[{id, title}]`; `GET /skills/{id}` → `{id, title, content}`.
- `GET /items?page=1&size=50` (size ≤ 200) → `{items: [Item], total, page, size}`.
- `POST /fetch` (no body) → `{timestamp, total_items, summary: {by_source,
  by_type, by_severity}, items: [Item]}`. 409 `{detail}` when a fetch is running;
  500 `{detail}` for configuration or I/O errors. No filesystem path is returned.
- `POST /generate-report` `{item_id, environment?: "homelab"}` → `{report_id,
  item_id, title}`. Any other field is 422.

`generate-report` errors are `{detail}` or, where a category is named,
`{category, message}`:

| Status | Body |
|---|---|
| 401 | `{detail}`: not signed in |
| 402 | `budget_exceeded` |
| 403 | `{detail}`: not an admin, or an API key |
| 403 | `sharing_forbidden` (TLP) or `sharing_not_approved` (item changed) |
| 404 | `{detail: "Feed item not found"}` |
| 409 | `not_configured` or `model_blocked_unpriced` |
| 422 | validation |
| 429 | `concurrency_limit` or `local_rate_limited` |
| 502 | provider category, or `{detail}` for truncated, empty or unusable output |
| 503 | `{detail: "Audit log unavailable"}` |

A 502 for truncation names `max_output_tokens`. No error saves a Report. A failure
at the writer stage happens after the research call was sent and accounted.

## Residual risk

The user does not see either prompt. Feed text written to manipulate a model could
influence the research output, which reaches the writer unreviewed, and so the
text of the saved Report. Delimiting lowers this risk; it does not remove it.
Mitigations: input is bounded and limited to configured feeds; both prompts
delimit, neutralize and redact; no instance data is present to exfiltrate, and
the pipeline gives the models no tools; output is saved only as an AI-generated,
Unspecified-TLP Report for human review.
