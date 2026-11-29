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
prompt may contain instance data. `approve` and `build_preview` are unchanged,
`gateway.require_approval` only became stricter (seals, below), and
`POST /ai/outbound/preview` accepts only `report` and `observable`.

## Feed items

`threat_intel_items` (migration 013; separate from 012 because an instance that
already ran 012 from the PR branch would never get the table). Only
`POST /threat-intel/fetch` writes it, from configured feeds. Clients name an item
by id; no endpoint accepts item content. Links are stored only if they are
absolute http(s) URLs, without userinfo and with sensitive parameter values
(`key`, `token`, `sig`, …) replaced by `REDACTED`. A credential in a URL *path* is
not recognised. Text too long for its column is redacted before it is cut.

The fetch runs in a worker thread and uses no database session there. One fetch
runs at a time; another gets 409. The guard is process-local (the image runs one
worker) and a cancelled request keeps it until its thread ends. Seen-state is
saved only after the items are committed, because an item marked seen is never
fetched again: `aggregate(save_state=False)`, commit, then `commit_state()`.

The configuration is checked before anything is fetched. A malformed file or
value is a 500 whose `{detail}` names the key (never its value or a path) and a
failed `threat_intel.fetch` event with `config_invalid`. Any unforeseen error is a
500 `{detail}` and a failed event with `internal_error`.

A feed whose host is, or may be, public cannot redirect to a host with any
private, loopback, link-local, multicast or otherwise non-global address
(IPv4-mapped, NAT64, 6to4 and Teredo forms included), nor to one that does not
resolve. A host counts as public if the connected peer or any resolved address is
global. A feed configured with an internal address still works and may redirect
internally. **Limits:** the target is resolved once for the check and again to
connect, so DNS rebinding between the two is not caught. Behind an HTTP proxy the
check uses the server's own resolver, not the proxy's, and a cross-host redirect
to a name the server cannot resolve is refused. Same-host redirects are not
checked.

### TLP

| Source | Marking |
|---|---|
| NVD, Microsoft and Cisco, served by their built-in host | CLEAR |
| RSS feed with a valid `"tlp"` in its config entry | that marking |
| RSS feed whose **URL** is shipped in `config.example.json`, served by that URL's host | CLEAR |
| Any other RSS feed, or an invalid `"tlp"` | Unspecified |
| A default CLEAR whose final response came from elsewhere, or from an unknown host | Unspecified |

"Served by" compares scheme, host and port of the **final** response, which the
aggregator records as `fetched_from`; an item without it is Unspecified. An
explicit `"tlp"` is the administrator's statement and does not depend on the host.
Feeds sharing a name take the tightest marking, whatever their order.

Markings order as CLEAR < GREEN < **Unspecified** < AMBER < AMBER+STRICT < RED, and
the tightest input wins (the observable rule). Text can only tighten.

Scanned at fetch: title, description, source name, item type, CVE id, link,
severity, published date (whole, before any cut) and RSS categories (scheme, term
and label; they are neither stored nor sent). Scanned again before each
provider call: every field that is sent, **including the research text** given to
the writer (the whole text, before its cut). A marked or ambiguous answer is
`sharing_forbidden`: the writer is not called and no Report is saved, the research
call stays accounted, and the writer's `ai.request` is recorded `failed`. The
researcher skill tells the model not to write or discuss sharing markings.

Before scanning, entities are decoded, HTML tags and comments removed,
compatibility forms, look-alike letters and combining marks folded, and
default-ignorable characters dropped. Percent-encoding is also tried decoded.
**A label** is the word `TLP` (also `TLPs`, `TLPv2`, `T.L.P.`) or "traffic light
protocol". A version or words such as "level" and "marking" may follow it.
Anything other than exactly one known marking after a label counts as
Unspecified: none, an unknown word, or several ("CLEAR/RED" counts as RED). AMBER
and RED are accepted through any short gap; CLEAR and GREEN need punctuation such
as `:` `-` `(` or a space on the same line. Tag attributes count when they hold a
known marking or `TLP:`/`TLP=`, but not for a bare "tlp" (links to definitions).

**After a CLEAR or GREEN marking**, anything that continues it makes it Unspecified
(a tighter known marking in the list still wins):

- a conjunction (`and`, `or`, `to`, …) or any separator outside ordinary prose
  punctuation (`/ | , ; & + =`, …), whatever follows, even another known marking;
- a word glued on with `-`, `_`, `:` or `=` (`CLEAR-RESTRICTED`);
- a known marking, or a word that qualifies it (`unknown`, `restricted`, `but`, …);
- a continuation of more than 12 words.

It is complete, and what follows is prose, after a new line, the end of a
sentence, the closing bracket around the whole statement ("(TLP:CLEAR), v2"), or
a space, spaced dash, colon or bracket before an ordinary word ("TLP:CLEAR -
Advisory"). A new `TLP` label is judged by itself. So "TLP:CLEAR. Update now" is
CLEAR, but "TLP:CLEAR and patch your systems" and "TLP:CLEAR, published Monday"
are refused: no word list can tell "and patch" from "and embargoed".

This refuses some harmless items: text that mentions TLP without stating one
marking, including "for more on the Traffic Light Protocol, see cisa.gov/tlp".
Not recognised: other languages' names for TLP, a marking only in an image, and
"TLP" inside another word without a restrictive `:` marking.

**At send time** the marking is the tightest of the stored one, the text's, and
the one the configuration gives the source now, so tightening a feed's `"tlp"`
covers items already stored. An item whose feed is no longer configured, or an
unreadable configuration, is Unspecified. A refetch may tighten a stored marking,
never loosen it, so loosening a feed's configuration affects new items only.
`is_shareable(..., EXTERNAL_AI)` then allows only CLEAR and GREEN. API keys never
see RED items. The saved Report's TLP is left Unspecified.

To use a private or custom feed, an administrator adds for example
`"tlp": "green"` to its `rss_feeds` entry.

## Approvals

Only `cti.services.ai.outbound` may make `ApprovedOutbound` or `FeedResearch`.

- `approve_feed_research(db, auth, provider, model, item_id)`
- `feed_research(auth, approved, outcome) -> FeedResearch` accepts only the
  gateway's own complete answer to a research approval held by the same actor.
- `approve_feed_writer(db, auth, provider, model, research, *, environment)`
  reloads the item and re-checks TLP. A changed item or another actor is
  `sharing_not_approved`.

Both `approve_feed_*` functions read the user from the database again: an inactive,
deleted or demoted admin is `sharing_not_approved`.

### Seals

`ApprovedOutbound`, `FeedResearch` and the gateway's `InferenceOutcome` carry an
HMAC over their fields (an outcome's covers the approval's seal, the usage record
id, the text and `truncated`). The key is random per process and never stored.
`require_approval` verifies the seal in constant time before admission, in addition
to comparing provider, model and content; `feed_research` and
`approve_feed_writer` verify theirs. A value built, copied with changes or altered
in place is refused.

A seal cannot stop code that asks `outbound` to sign, so
`tests/test_approved_outbound_rule.py` forbids private `outbound` names,
`seal_outcome` outside the gateway, `dataclasses.replace`, `object.__setattr__` and
similar in `src`, `scripts` and `alembic`. **Limit:** Python has no private state;
together these stop mistakes and shortcuts, not a module written to defeat them.
Tests mint through `tests/approval_helpers.py` only.

Each builds the whole prompt itself. Packaged skill instructions and the date come
first, then the untrusted preface, then the data in nonce-delimited blocks. Source
text has control, format and default-ignorable characters removed (variation
selectors and fillers included), delimiters neutralized, secrets and URL
credentials redacted, and is then truncated (title 1,000 characters, description 20,000, research
60,000). The digest binds provider, model, actor, content, item and stage;
`item_refs` names the feed item. Research is held in memory for the request only.

## Audit and accounting

Both calls pass `before_dispatch`, which writes `ai.request` `initiated` in an
independent transaction. If that write fails, nothing is sent, the reservation is
released and the response is 503. Operations are `threat_research` and
`report_write`; summaries add `item_id`. A truncated or empty answer is recorded
as `failed` with `output_truncated` or `empty_output`. An answer is empty if no
letter or digit is left outside HTML tags and comments once the telemetry footer
and invisible characters are gone. Only a real footer is removed: the last three
non-blank lines, `MISTAKES:`, `FRICTION:`, `WISHES:` in that order, one line each.

The audit writes run in tasks that outlive the caller, so no cancellation
(repeated, or during either write) leaves `initiated` without a terminal event.
Only the death of the process can. A saved report records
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
  item_id, title}`, built before the Report is committed. `title` is one non-empty
  printable line of at most 500 characters. Any other field is 422.

`generate-report` errors are `{detail}` or, where a category is named,
`{category, message}`:

| Status | Body |
|---|---|
| 401 | `{detail}`: not signed in |
| 402 | `budget_exceeded` |
| 403 | `{detail}`: not an admin, or an API key |
| 403 | `sharing_forbidden` (TLP of the item or of the research) or `sharing_not_approved` (item changed, or no longer an active admin) |
| 404 | `{detail: "Feed item not found"}` |
| 409 | `not_configured` or `model_blocked_unpriced` |
| 422 | validation |
| 429 | `concurrency_limit` or `local_rate_limited` |
| 500 | `{detail}`: unforeseen failure |
| 502 | provider category, or `{detail}` for truncated, empty or unusable output |
| 503 | `{detail: "Audit log unavailable"}`, or another `{detail}` when the request could not be started in time (nothing was sent) |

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
