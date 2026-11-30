"""Regression tests for the 2026-11 review: untrusted alert content reaching
Slack/Teams/PagerDuty/Opsgenie, lost alerts under queue pressure, and auth
header handling."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from alert_explainer import app as app_module
from alert_explainer import enrich as enrich_module
from alert_explainer import queue as queue_module
from alert_explainer import sink as sink_module
from alert_explainer.app import app
from alert_explainer.config import settings
from alert_explainer.enrich import EnrichmentSchemaError, _parse_enrichment
from alert_explainer.models import Alert, EnrichedAlert, Enrichment

HOSTILE = Enrichment(
    summary="<!channel> disk full, see <https://evil.example|the runbook>",
    likely_causes=["<@U0ADMIN> did it"],
    triage_checklist=["run `rm -rf` & <!here>"],
    false_positive_check="<!everyone>",
    confidence="low",
)


def _alert(**over) -> Alert:
    base = {
        "labels": {"alertname": "<!channel>", "severity": "critical"},
        "fingerprint": "fp-1",
        "generatorURL": "http://prom/graph",
    }
    base.update(over)
    return Alert(**base)


class Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(202)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


# --------------------------------------------------------------------------- Slack escaping


def test_slack_message_escapes_mentions_and_links_from_alert_and_model() -> None:
    text = sink_module._format_for_slack(EnrichedAlert(alert=_alert(), enrichment=HOSTILE))["text"]
    for raw in ("<!channel>", "<!here>", "<!everyone>", "<@U0ADMIN>", "<https://evil.example"):
        assert raw not in text
    assert "&lt;!channel&gt;" in text
    assert "&amp;" in text


def test_slack_passthrough_escapes_labels_and_error() -> None:
    enriched = EnrichedAlert(alert=_alert(), enrichment_error="<!here> boom")
    text = sink_module._format_for_slack(enriched)["text"]
    assert "<!here>" not in text and "<!channel>" not in text


# --------------------------------------------------------------------------- links


@pytest.mark.parametrize(
    "url, ok",
    [
        ("http://prom:9090/graph?g0.expr=up", True),
        ("https://prom.example/graph", True),
        ("javascript:alert(1)", False),
        ("data:text/html,<script>", False),
        ("/relative/path", False),
        ("", False),
    ],
)
def test_safe_link(url: str, ok: bool) -> None:
    assert (sink_module._safe_link(url) == url) is ok


async def test_teams_and_pagerduty_drop_non_http_generator_urls() -> None:
    enriched = EnrichedAlert(alert=_alert(generatorURL="javascript:alert(1)"), enrichment=HOSTILE)
    rec = Recorder()
    async with rec.client() as c:
        await sink_module.TeamsSink("teams", url="https://t.example").deliver(enriched, c)
        await sink_module.PagerDutySink("pagerduty", routing_key="R").deliver(enriched, c)
    card = json.loads(rec.requests[0].content)["attachments"][0]["content"]
    assert "actions" not in card
    assert "links" not in json.loads(rec.requests[1].content)


# --------------------------------------------------------------------------- Opsgenie path


async def test_opsgenie_close_percent_encodes_a_hostile_alias() -> None:
    rec = Recorder()
    og = sink_module.OpsgenieSink("opsgenie", api_key="K", url="https://api.opsgenie.com/v2/alerts")
    enriched = EnrichedAlert(alert=_alert(status="resolved", fingerprint="../../v1/x?y=1"))
    async with rec.client() as c:
        await og.deliver(enriched, c)
    req = rec.requests[0]
    assert req.url.path.startswith("/v2/alerts/")
    assert req.url.path.endswith("/close")
    assert "y" not in req.url.params
    assert "%2F" in str(req.url.raw_path, "ascii") or "%2f" in str(req.url.raw_path, "ascii")


# --------------------------------------------------------------------------- queue-full retry


@pytest.fixture
def full_queue_client(monkeypatch: pytest.MonkeyPatch):
    async def full(alert):
        return False

    monkeypatch.setattr(app_module.queue, "enqueue", full)
    with TestClient(app) as c:
        yield c


def _payload(fp: str = "abc") -> dict:
    return {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "A", "severity": "critical"},
                "startsAt": "2026-11-01T10:00:00Z",
                "fingerprint": fp,
            }
        ],
    }


def test_queue_full_returns_503_so_alertmanager_retries(full_queue_client) -> None:
    r = full_queue_client.post("/webhook", json=_payload())
    assert r.status_code == 503
    assert r.headers["retry-after"]
    assert r.json()["dropped"] == 1


def test_dropped_alert_is_not_suppressed_as_duplicate_on_retry(
    full_queue_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    full_queue_client.post("/webhook", json=_payload("fp-retry"))
    accepted = []

    async def ok(alert):
        accepted.append(alert)
        return True

    monkeypatch.setattr(app_module.queue, "enqueue", ok)
    r = full_queue_client.post("/webhook", json=_payload("fp-retry"))
    assert r.status_code == 202
    assert r.json() == {"accepted": 1, "dropped": 0, "duplicates": 0, "depth": 0}
    assert len(accepted) == 1


# --------------------------------------------------------------------------- auth header bytes


def test_non_ascii_bearer_is_a_401_not_a_500(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_enrich(alert):
        return HOSTILE

    monkeypatch.setattr(queue_module, "enrich_alert", fake_enrich)
    monkeypatch.setattr(settings, "webhook_bearer_token", "tok-abc")
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post(
            "/webhook",
            content=json.dumps(_payload()).encode(),
            headers=[(b"content-type", b"application/json"), (b"authorization", b"Bearer t\xe9k")],
        )
    assert r.status_code == 401


def test_non_ascii_signature_is_a_401_not_a_500(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "webhook_hmac_secret", "s")
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post(
            "/webhook",
            content=b"{}",
            headers=[
                (b"content-type", b"application/json"),
                (b"x-alert-explainer-signature", b"sha256=\xff\xfe"),
            ],
        )
    assert r.status_code == 401


# --------------------------------------------------------------------------- enrichment


def test_shared_client_is_reused() -> None:
    enrich_module._shared_client.cache_clear()
    a = enrich_module._shared_client("k")
    assert enrich_module._shared_client("k") is a
    enrich_module._shared_client.cache_clear()


def test_string_instead_of_array_is_a_schema_error() -> None:
    raw = json.dumps(
        {
            "summary": "s",
            "likely_causes": "bad deploy",
            "triage_checklist": ["x"],
            "false_positive_check": "f",
            "confidence": "high",
        }
    )
    with pytest.raises(EnrichmentSchemaError):
        _parse_enrichment(raw, 0.0, False, 0.0)


def test_system_prompt_marks_alert_content_untrusted() -> None:
    assert "untrusted" in enrich_module.SYSTEM_PROMPT
