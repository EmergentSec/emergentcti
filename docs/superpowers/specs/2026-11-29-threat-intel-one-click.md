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

**Threat model.** The gate exists so that a marking written in an ordinary way, or
mangled by ordinary processing, is not missed: HTML and feed escaping (double
escaping included), percent-encoding, markup inside the label, copy-pasted spaces
and invisible characters, common look-alikes, truncation, a marking in another
field. It is not a defence against a feed author who hides their own marking on
purpose: they can always find a spelling no scanner knows, and leaving the marking
out would do the same. What such a feed may send is the administrator's `"tlp"`.

Each text is read in every form decoding can give it. Percent escapes and entities
are decoded in any order until nothing changes, and every step is a reading, as is
each without HTML tags and comments. Entities are decoded both as HTML does (where
`&LT` without a semicolon eats the `T` of a following `TLP`) and only where no letter
can be taken. So decoding can add a mention, never remove one. Text still changing
after 6 rounds, or with more than 64 forms, is Unspecified even without a mention.
In every reading compatibility forms, look-alike letters and combining marks are
folded and default-ignorable characters dropped.

**A mention** is a word that starts with `TLP`, whatever follows (so `TLPPINK`,
`TLP2` and also `tlpd`); a word that ends with it; `TLP` running into a marking;
"traffic light protocol"; or the letters standing alone with one to three other
characters between them (`T.L.P.`, `T. L. P.`, `T  L  P`), which also refuses a
person's initials in that form. A text without a mention changes nothing. With
one, there is a single **allowlist**:

> The **whole field**, apart from surrounding white space, is `TLP` + (`:` with an
> optional space on each side, one space, or `-`) + `CLEAR`, `WHITE` or `GREEN`;
> optionally inside one matching `[...]` or `(...)`; optionally followed by one
> `.` or `!`. Every reading that has a mention must be exactly that. And no other
> scanned field may have a mention outside the allowlist, or a standalone
> marking word (red, amber, strict, green, clear, white).

Anything else with a mention is Unspecified, and an AMBER or RED standing within
12 characters before or 80 after the mention counts as that marking. Nothing is
inferred from text beside a statement, in the same line or another: whatever
follows could be another marking ("PINK"), so a statement with company is refused.
There is no continuation grammar. Three had been bypassed. A property test
generates statements beside arbitrary text (`FEED_TEXT_SEEDS` sets the number).

This refuses much harmless text: "[TLP:CLEAR] Advisory", "TLP:CLEAR. Update now",
"**TLP:CLEAR**", `<p>TLP:CLEAR</p>`, a `TLP:CLEAR` line above an advisory, a link to
`/tlp/`, "for more on the Traffic Light Protocol, see cisa.gov/tlp", PCIe "TLP", and
"Red Hat" in an item that also has a `TLP:CLEAR` category. In practice an item that
discusses its own marking is not sendable.

**Residual limits**, not detected:

- a restriction that never mentions TLP ("RED only", "members only", "confidential");
- other languages, images, misspellings (`TPL:RED`), look-alikes not in the table;
- letters separated by more than three characters, or by other letters;
- a label glued to letters on **both** sides with no known marking (`fooTLPPINK`, and
  `&lTLPPINK`, where a partial entity supplies the letters);
- an unknown marking word in *another* field than the statement ("TLP:CLEAR" as a
  category, "PINK" as the title): ordinary text;
- deliberate disguises in general, such as an entity that eats a letter combined
  with other escapes that no single reading undoes.

"Near" is a fixed window, so a distant RED is Unspecified rather than RED: refused,
but not hidden from API keys. Near a mention an unrelated "Red" (Red Hat) is RED.

**At send time** the marking is the tightest of the stored one, the text's, and
the one the configuration gives the source now, so tightening a feed's `"tlp"`
covers items already stored. An item whose feed is no longer configured, or an
unreadable configuration, is Unspecified. A refetch may tighten a stored marking,
never loosen it, so loosening a feed's configuration affects new items only.
`is_shareable(..., EXTERNAL_AI)` then allows only CLEAR and GREEN, and web research (below) only
CLEAR, so in practice only CLEAR items become reports. API keys never
see RED items. The saved Report's TLP is left Unspecified.

To use a private or custom feed, an administrator adds `"tlp": "clear"` to its `rss_feeds` entry,
which states that its items may be searched for on the web.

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
id, the text, `truncated`, `incomplete` and the web tools' counts and sources). The key is random per process and never stored.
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

An approval also carries a random nonce, and the gateway accepts each one once: a second send with it, or with
a copy, is `sharing_not_approved` before admission. Two clicks on one item are two approvals. Spent nonces are
kept in memory for the life of the process that made the seal.

### Last check before dispatch

An item can be refetched, and its feed reconfigured, after its approval. The gateway therefore takes a
`recheck` (a generic hook: content is never sent without one) and awaits it last, after admission, the audit
write and the reservation check, in a session of its own and within the 20 s limit. `recheck_feed_approval`
repeats the approval's checks: still an active admin, the item exists, its marking with the current
configuration, CLEAR when web tools are on, and an unchanged fingerprint. If one fails, nothing is sent, the
reservation is released, `ai.request` ends `initiated`, then `failed`, and the response is what the approval
would have given (403 with the category, or 404).

**Remaining window.** The row is read without a lock. A change committed after that read is not seen: while the
configuration is read and the text scanned (up to 100,000 characters), the session is closed and the request
is being sent. What the provider already received cannot be recalled. The configuration file is read after
the row, so its window is shorter.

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
`report_write`; summaries add `item_id`, and for research `web_tools`, `searches` and `fetches`. A truncated or empty answer is recorded
as `failed` with `output_truncated` or `empty_output`. An answer is empty if no
letter or digit is left outside HTML tags and comments once the telemetry footer
and invisible characters are gone. Only a real footer is removed: the last three
non-blank lines, `MISTAKES:`, `FRICTION:`, `WISHES:` in that order, one line each.

The audit writes run in tasks that outlive the caller, so no cancellation
(repeated, or during either write) leaves `initiated` without a terminal event.
Only the death of the process can. A saved report records
`threat_intel.generate_report` with the overall `kev` status. Titles are model output and are not recorded.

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

Each failed attempt also records exactly one `threat_intel.generate_report`
`failed` event with a reason code and status:

| Refusal | Status | `generate_report` reason | `ai.request` of that stage |
|---|---|---|---|
| TLP, approval, GREEN for web research | 403 | category | one `failed` |
| the same, or item deleted, found by the last check | 403, or 404 `not_found` | category | `initiated`, then `failed` |
| unknown item | 404 | `not_found` | one `failed` |
| role not configured | 409 | `not_configured` | none (no provider chosen) |
| provider not configured, unpriced, no web search | 409 | category | one `failed` |
| budget | 402 | `budget_exceeded` | one `failed` |
| concurrency, rate | 429 | category | one `failed` |
| pre-dispatch timeout, audit hook never ran | 503 | `pre_dispatch_timeout` | one `failed` |
| pre-dispatch timeout, hook ran (or still runs) | 503 | `pre_dispatch_timeout` | `initiated`, then `failed` |
| `initiated` could not be written | 503 | `audit_unavailable` (tried once; logged if that fails too) | none |
| provider error, empty, truncated, not researched, paused, refused | 502 | code | `initiated`, then `failed` |
| anything unforeseen before or during a provider call | 500 | `internal_error` | `initiated` (if written), then `failed` |
| anything unforeseen after the writer answered (its Report cannot be saved or returned) | 500, or 502 `invalid_report` | `internal_error` or `invalid_report` | `initiated`, then `succeeded`: the call did succeed and was billed |

A cancelled request has no `generate_report` event; its `ai.request` still ends.

| Status | Body |
|---|---|
| 401 | `{detail}`: not signed in |
| 402 | `budget_exceeded` |
| 403 | `{detail}`: not an admin, or an API key |
| 403 | `sharing_forbidden` (TLP of the item or of the research) or `sharing_not_approved` (item changed, or no longer an active admin) or `web_research_restricted` (GREEN) |
| 404 | `{detail: "Feed item not found"}` |
| 409 | `not_configured`, `model_blocked_unpriced` or `web_research_unsupported` |
| 422 | validation |
| 429 | `concurrency_limit` or `local_rate_limited` |
| 500 | `{detail}`: unforeseen failure |
| 502 | provider category, `research_not_performed`, `research_incomplete`, `model_refused`, or `{detail}` for truncated, empty or unusable output |
| 503 | `{detail: "Audit log unavailable"}`, or another `{detail}` when the request could not be started in time (nothing was sent) |

A 502 for truncation names `max_output_tokens`. No error saves a Report. A failure
at the writer stage happens after the research call was sent and accounted.

## Web research

**Scope.** The research call gets the provider's own web tools; the writer never does. No fetcher of
ours. Docs read 2026-11-30: [WS] platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool,
[WF] …/web-fetch-tool, [ST] …/server-tools, [SR] …/build-with-claude/handling-stop-reasons, [EF]
…/build-with-claude/effort, [OA] developers.openai.com/api/docs/guides/tools-web-search and /pricing,
[OR] openrouter.ai/docs/guides/features/server-tools/web-search, [X] docs.x.ai/developers/tools/
(web-search, citations, tool-usage-details) and docs.x.ai/developers/pricing.

| Provider | Endpoint, tool | Search price | This PR |
|---|---|---|---|
| Anthropic | `/v1/messages`; `web_search_20250305` (5 uses), `web_fetch_20250910` (3 uses, 8,000 tokens each) | $10/1k, errors free; fetch free; results billed as input [WS][WF] | yes |
| OpenAI | `/v1/responses`, `web_search`; `web_search_call` items, `url_citation`, `include: web_search_call.action.sources`; stores unless `store:false` | $10/1k + tokens [OA] | refuse |
| xAI | `/v1/responses`, `web_search`; `max_turns` does not cap calls [X] | $5/1k, failures free | refuse |
| OpenRouter | `openrouter:web_search` in `tools`; `server_tool_use_details`; default engine `auto` may be a third party (Exa, …) | $0.001–0.015, or passed through [OR] | refuse |

OpenAI and xAI need a second client (request, extractor, stop states, usage) per provider; the model
list for either is not on the pages read, nor is xAI's response schema. They, and OpenRouter, are
follow-ups. A research model outside the exact [WS]/[WF] model list (and any other
provider) is **409 `web_research_unsupported`** before admission: nothing sent, no offline fallback.
The message names a model to choose. `GET /settings/ai` returns `research_web_search` (null when no
research model is set), and the UI says so beside the model and disables Generate before any click.
A 400 saying the organisation disabled the tool maps to it too (502, after the call; its exact text
is not documented, so the match is by phrase and unverified). The basic versions avoid the code
execution that dynamic filtering runs [ST], so search and fetch are the only tools. `anthropic-version`
stays `2023-06-01` (not verified live with these tools).

**Complete only if** `stop_reason` is `end_turn` and at least one search or fetch result block holds a
result. Otherwise 502, nothing saved, call stays accounted: `max_tokens` → `output_truncated` as now;
`pause_turn` → `research_incomplete`; `refusal` → `model_refused`; any other → `provider_error`; no
search, only errors (a 200 whose `content` is an error object), or only empty lists →
`research_not_performed`. A fetch counts only with a usable URL and the documented document block holding
text or a PDF's data; otherwise it is logged as `no_content`. A search hit counts only with a usable URL and
non-empty `encrypted_content`, which is what the model reads; `title` and `page_age` are labels and may be
missing. Refusing beats marking: a report that says "researched" is what went wrong.
Some failed searches are fine if one succeeded. No continuation: one approval is one request, and 8
tool uses stay under the 10-iteration loop limit [SR] in the usual case. The writer gets the same
`stop_reason` check on Anthropic. A failed or refused call is logged with its category, HTTP status,
`stop_reason`, tool error codes (documented ones; anything else is "other") and counts: never queries,
URLs or text. The answer is the text after the last tool block, joined with no
separator (citations split sentences); narration between searches is dropped.

**Time.** Per call 180 → **300 s** (16,000 tokens at the observed 67/s is 239 s). Dispatch 305 s; stale
360 s (20 + 300 + 5 + 30 = 355); nginx 540 → **780 s** (two calls, 325 s each, plus overhead); browser
600 → **840 s**. Order kept: call < dispatch < stale, 2 × dispatch < nginx < browser. No streaming.
Search time is unmeasured until a live check.

**Cost.** The research reservation is prompt + 150,000 input tokens for tool results (each loop rebills
them) + `max_output_tokens` + 5 × $0.01. This is an **allowance, not a bound**: search result size has no
documented cap, and PDFs ignore `max_content_tokens` [WF]. Settled cost = reported tokens (cache reads
and writes counted as input, so possibly a little low) + `usage.server_tool_use.web_search_requests` ×
$0.01; if that count is missing, cost is unknown and the reservation stands. The fee is a dated constant,
beside the default prices (guardrails spec). The UI says it is an allowance. Unpriced models: blocked, or permitted with unknown cost, as now.

**Approval.** `ApprovedOutbound` gets `web_tools: bool`, in the digest and the seal, set only by
`approve_feed_research`. The gateway passes tools only for `threat_research` with a sealed `true`; it
refuses `threat_research` without it and any other action with it. The outcome and `FeedResearch` seals
also cover the sources and search count.

**Disclosure.** The item's text goes to Anthropic. Queries the model derives from it go to its search
backend, and sites it fetches see the request. So web tools need an effective marking of **CLEAR**; GREEN is
403 `web_research_restricted`. GREEN feeds can then no longer generate reports. The UI sentence says
all this; the writer stage is unchanged.

**Injection.** Fetched pages are hostile. The model holds one feed item and two web tools: no instance
data, so nothing here to exfiltrate. Anthropic fetches only URLs already in the conversation [WF]. The item's
own link is one; a planted URL in its text is another (residual). No domain list: vendor advisories are the
point, and any list would miss some. Research text stays delimited, redacted and cut as before. CISA pages
carry TLP banners: the skill says never quote banners, headers or footers, and not to open pages on
sharing markings. A trip is still `sharing_forbidden`, with `reason: "research_marking"` in the body, shown as "The research text mentions a sharing
marking, so no report was made. Generating again may work."

**KEV.** The app checks CISA's Known Exploited Vulnerabilities catalog itself
(`cti/services/threat_intel/kev.py`). CISA sees one catalog download and no item data.

- Source: the fixed JSON URL on www.cisa.gov, through the feed fetcher's bounds (8 MiB; 1.9 MB on 2026-11-30; identity
  encoding, redirect and address checks), 5 s, and only if www.cisa.gov over https answered last. Parsed off the event
  loop. Accepted only whole: every entry has a valid id and dates, `count` matches, and there are at least 1,000
  entries (1,808 on 2026-11-30), so a cut catalog cannot say "not listed". Only the id, two dates, the ransomware
  flag, version and release time are kept; names and notes are not.
- Cache: memory and `kev_catalog.json` in the data directory (existing volume, public data that can be fetched again,
  so not a table). Refreshed when 4 h old at generation time; a failure is not retried for 60 s. Usable for **48 h**
  after its download; after that the answer is "not checked". A failed download never blocks a report.
- Ids: the item's CVE field, then title, then description; at most 10, the rest counted as `omitted`. No CVE: no
  lookup, and the card says "No CVE in this item".
- Result per id: `listed` (date added, due date, ransomware use), `not_listed` or `not_checked`, with catalog version,
  release and download time. The download happens before the approval; `approve_feed_research` computes the
  result itself, so no caller supplies it, and puts it before the untrusted data in a block whose marker is
  neutralized in all untrusted text. It is part of the sealed content; `feed_research` reads it back from
  there, so the writer and the report get the same result. The skills say to use exactly it for KEV.
- Report: `ai_kev` (migration 016), with the write boundaries of `ai_sources`. The card shows it and is
  authoritative; the text is the model's. Audit: `threat_intel.generate_report` adds the overall status only.

**Audit.** `ai.request` adds `web_tools: true` (initiated and terminal), `searches` and `fetches` (terminal,
counted from result blocks). Never queries, URLs or text.

**Sources.** Taken from result blocks (fetched pages, and cited search results), http(s) only, redacted,
printable, deduplicated, at most 20, part of the TLP scan. A URL with `<` or `>` is dropped. They go to the writer as data. The report keeps them in `ai_sources`
(migration 015; a JSON list of at most 20 strings, `[]` when nothing was opened or cited, NULL for every other
report), so nothing the model writes can imitate or hide them. Only the pipeline writes it: no request schema has
the field, so create and update ignore it like any unknown field, and an edit of the content leaves it alone. A
report that has it cannot be marked as not AI-generated (422; the check constraint says the same). It is
returned in `ReportDetail` only, under the report's own visibility (API keys do not see RED reports), and shown in
the "AI provenance" card. URLs in the body remain model-written and are not verified. Reports saved before 015
keep the section in their text, and it has no special meaning.

**Summary.** The first paragraph of the Executive Summary on one line, Markdown kept, at most 2,000
characters, cut at a word with an ellipsis and never inside an unclosed `**` or backtick.

**Effort.** `output_config.effort: "medium"` for both stages, only for the exact models listed in [EF]
(Fable, Mythos, Opus 4.5 to 5.5, Sonnet 4.6 to 5.5, Haiku 5.5); anything else, and other providers, get
nothing. Not `low`: lower effort makes fewer tool calls, and [EF] warns Haiku 5.5 skips searches there.

**Limit.** Default 1,024 → **16,000** (model, gateway and migration 014's server default). Above about
20,000 the call can time out first; the settings text says so. An inference test sends and reserves
`min(limit, 1024)`. Existing rows: 014 changes a row only if it still has 1,024, its
`updated_at` is under 29 days old, and no `ai_usage_policy.update` event exists. Every policy PUT writes
that event in the same transaction and audit retention is at least 30 days, so such a row was never
changed. Older rows are left alone. A fresh install qualifies. Downgrade restores the default only.

## Residual risk

The user does not see either prompt. Feed text written to manipulate a model could
influence the research output, which reaches the writer unreviewed, and so the
text of the saved Report. Delimiting lowers this risk; it does not remove it.
Mitigations: input is bounded and limited to configured feeds; both prompts
delimit, neutralize and redact; no instance data is present to exfiltrate; the
research model has only the provider's web search and fetch, and the writer no
tools; output is saved only as an AI-generated,
Unspecified-TLP Report for human review.
