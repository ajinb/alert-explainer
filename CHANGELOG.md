# Changelog

All notable changes to alert-explainer are documented in this file. Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning follows [SemVer](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `alert-explainer replay FILE` re-delivers the dead-letter file once a sink is healthy again.
  Each record goes back to the sink it failed on, or to `--sink`. Nothing is dropped: records
  that fail again, name an unconfigured sink, or can't be parsed are written to
  `FILE.remaining`. `--in-place` moves the file aside atomically first, so a running service
  can keep dead-lettering while the replay runs. `--dry-run` counts records per sink. Running
  `alert-explainer` with no arguments still starts the service.

### Security
- Slack messages now escape `&`, `<` and `>` in alert labels, annotations and the model's
  reply. Anyone who could emit an alert could previously page a whole channel with
  `<!channel>` or render a disguised `<https://evil|Runbook>` link.
- The Opsgenie close request percent-encodes the alias. It is the webhook's `fingerprint`, so
  a crafted value containing `/`, `?` or `..` could re-route the call to another Opsgenie
  endpoint under the service's API key.
- `generatorURL` is only used as a Teams action or PagerDuty link when it is an absolute
  http(s) URL.
- The system prompt now marks the alert payload as untrusted data. Instructions inside
  labels or annotations are not followed, and no mentions or links are invented.

### Fixed
- A queue-full alert was recorded in the dedup window and answered with 202, so it was lost
  for good: Alertmanager doesn't retry a 2xx, and a retry would have been dropped as a
  duplicate anyway. Dropped alerts are now taken out of the window, and the response is 503
  with `Retry-After`. Alerts already accepted from that batch are deduplicated on the retry.
- A non-ASCII byte in `Authorization` or the signature header made `hmac.compare_digest`
  raise, which returned 500 instead of 401.
- One Anthropic client is shared per process instead of creating, and never closing, a new
  client and connection pool for every alert.
- A model reply with a string where an array belongs no longer becomes one triage step per
  character.
- `cloudandsre` is pinned to v0.2.1. Its half-open circuit breaker let every queued alert
  through at once after a Claude outage instead of one trial call, and
  `cost_for_message` raised on a response without `usage`.

## [0.2.0] — 2026-11

### Security
- `/webhook` buffered the whole request body before checking its size, so a chunked request
  with no `Content-Length` could exhaust memory. The body is now read incrementally and cut
  off at `MAX_BODY_BYTES`.
- 422 responses no longer echo the offending input back to the caller.
- The default bind address is `127.0.0.1`; the container image opts into `0.0.0.0`.
- `cloudandsre` is pinned to the `v0.2.0` tag instead of `@main`.

### Added
- **Sinks:** Microsoft Teams (Adaptive Card), PagerDuty Events API v2 (trigger/resolve on one
  `dedup_key`), Opsgenie (create/close by alias), raw JSON webhook; fan-out to several at once (#10).
- **Delivery retries** with exponential backoff and `Retry-After` support, plus a JSONL
  dead-letter file for anything still undelivered (#1).
- **Prometheus metrics** at `/metrics` (text format): received, dropped (by reason),
  enrichment outcomes, latency histogram, tokens, spend, deliveries, queue depth, breaker (#2).
- **Retry-storm dedup** on `(fingerprint, status, startsAt)` (#4) and an **enrichment cache**
  keyed by fingerprint so a re-fire costs nothing (#6).
- Stricter webhook validation (`status` enum, content type, non-object bodies) with negative-path
  tests (#3).
- **Helm chart** (`charts/alert-explainer`): non-root, read-only root FS, existing-Secret
  support, optional ServiceMonitor and PDB (#7).
- **Structured outputs**: the triage brief is schema-constrained by the API.
- **Refusal fallback** (`fallbacks: "default"`) on supported models; a surviving refusal is
  reported without a pointless retry and never trips the breaker.
- Optional **OpenTelemetry GenAI spans** (`pip install ".[otel]"`).
- `SYSTEM_CONTEXT_FILE`: team context inside the cached prompt prefix.
- Tests that drive the real Anthropic SDK through a mock transport.

### Changed
- Default model `claude-sonnet-4-6` → `claude-sonnet-5-5`, effort `low`, `MAX_TOKENS` 4096,
  `ENRICH_TIMEOUT_SECONDS` 20. `anthropic` pinned to `>=2.4,<3`.
- `/metrics` is Prometheus text; the old JSON snapshot moved to `/status`.
- Cost is attributed to the model that served the reply (relevant when a fallback ran).

### Fixed
- The prompt-caching claim: caching only engages above the model's minimum cacheable prefix,
  which the stock prompt does not reach on its own. The README and docstring now say so.

## [0.1.0] — 2026-04-28

Initial release.

- FastAPI app exposing `POST /webhook` for the standard Alertmanager v4 payload, plus `/healthz`, `/readyz`, `/metrics`.
- AI enrichment via Anthropic Claude with prompt caching on the system prompt (~90% input-cost cut on cache hits).
- WAF reliability patterns implemented out of the box:
  - **Circuit Breaker** wrapping every LLM call (in-process, lock-protected).
  - **Priority Queue** so `critical` drains before `warning` drains before `info`.
  - **Queue-Based Load Leveling** via `asyncio.PriorityQueue` with bounded `maxsize` so spikes shed gracefully (queue-full alerts fall through to the on-call engineer un-enriched rather than dropping).
  - **Health Endpoint Monitoring** via `/healthz` and `/readyz` (the latter goes 503 when saturated or breaker-open).
- Default sink: stdout in dev, Slack incoming-webhook formatting in prod (`ALERT_EXPLAINER_DOWNSTREAM_WEBHOOK_URL`).
- Dockerfile + docker-compose for local runs; CI matrix on Python 3.11 and 3.12.
