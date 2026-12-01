"""Dead-letter replay: re-deliver, reroute, never drop a record."""

from __future__ import annotations

import json

import httpx
import pytest

from alert_explainer import __main__ as cli
from alert_explainer import replay as replay_mod
from alert_explainer.config import Settings
from alert_explainer.models import Alert, EnrichedAlert
from alert_explainer.replay import replay
from alert_explainer.sink import _dead_letter

CFG = Settings(
    sinks="slack,webhook",
    slack_webhook_url="https://hooks.example/slack",
    downstream_webhook_url="https://example.internal/hook",
    delivery_max_attempts=1,
)


def _enriched(name: str) -> EnrichedAlert:
    return EnrichedAlert(
        alert=Alert(labels={"alertname": name, "severity": "critical"}),
        enrichment_error="llm_circuit_open",
    )


def _dead_file(tmp_path, *records):
    path = tmp_path / "dead.jsonl"
    for sink, name in records:
        _dead_letter(_enriched(name), sink, "HTTP 503", str(path))
    return path


def _client(status_for=lambda req: 200):
    seen: list[httpx.Request] = []

    def handler(req):
        seen.append(req)
        return httpx.Response(status_for(req))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


async def test_records_go_back_to_their_own_sink(tmp_path):
    path = _dead_file(tmp_path, ("slack", "A"), ("webhook", "B"))
    client, seen = _client()
    summary = await replay(path, cfg=CFG, client=client)
    assert summary.delivered == 2 and summary.remaining == 0
    assert [r.url.host for r in seen] == ["hooks.example", "example.internal"]
    assert summary.remaining_path is None
    assert path.exists()  # input untouched by default


async def test_failures_are_kept_not_dropped(tmp_path):
    path = _dead_file(tmp_path, ("slack", "A"), ("webhook", "B"))
    original = path.read_text()
    client, _ = _client(lambda req: 503 if req.url.host == "hooks.example" else 200)
    summary = await replay(path, cfg=CFG, client=client)
    assert summary.delivered == 1 and summary.failed == 1
    kept = summary.remaining_path.read_text().splitlines()
    assert len(kept) == 1 and json.loads(kept[0])["sink"] == "slack"
    assert path.read_text() == original


async def test_sink_override_reroutes(tmp_path):
    path = _dead_file(tmp_path, ("slack", "A"), ("slack", "B"))
    client, seen = _client()
    summary = await replay(path, only_sink="webhook", cfg=CFG, client=client)
    assert summary.delivered == 2
    assert {r.url.host for r in seen} == {"example.internal"}


async def test_unconfigured_sink_and_garbage_lines_are_kept(tmp_path):
    path = _dead_file(tmp_path, ("pagerduty", "A"))
    with path.open("a") as f:
        f.write("{not json\n")
    client, seen = _client()
    summary = await replay(path, cfg=CFG, client=client)
    assert summary.unconfigured == 1 and summary.unreadable == 1 and seen == []
    assert len(summary.remaining_path.read_text().splitlines()) == 2


async def test_in_place_consumes_the_file_and_keeps_new_appends(tmp_path, monkeypatch):
    path = _dead_file(tmp_path, ("slack", "A"), ("webhook", "B"))
    real = replay_mod.deliver_with_retry

    async def deliver_and_simulate_service(sink, enriched, client, **kw):
        # A running service dead-letters a new alert mid-replay.
        if enriched.alert.alertname == "A":
            _dead_letter(_enriched("NEW"), "slack", "HTTP 503", str(path))
        return await real(sink, enriched, client, **kw)

    monkeypatch.setattr(replay_mod, "deliver_with_retry", deliver_and_simulate_service)
    client, _ = _client(lambda req: 503 if req.url.host == "example.internal" else 200)
    summary = await replay(path, in_place=True, cfg=CFG, client=client)
    names = [
        json.loads(line)["enriched"]["alert"]["labels"]["alertname"]
        for line in path.read_text().splitlines()
    ]
    assert sorted(names) == ["B", "NEW"]  # failed B kept, concurrent NEW not lost
    assert summary.remaining_path == path
    assert not (tmp_path / "dead.jsonl.replaying").exists()


async def test_dry_run_sends_nothing(tmp_path):
    path = _dead_file(tmp_path, ("slack", "A"), ("webhook", "B"), ("slack", "C"))
    client, seen = _client()
    summary = await replay(path, dry_run=True, cfg=CFG, client=client)
    assert seen == [] and summary.by_sink == {"slack": 2, "webhook": 1}


async def test_unknown_override_sink_is_an_error(tmp_path):
    path = _dead_file(tmp_path, ("slack", "A"))
    with pytest.raises(ValueError, match="not configured"):
        await replay(path, only_sink="opsgenie", cfg=CFG)


def test_cli_replay_dry_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(replay_mod, "settings", CFG)
    path = _dead_file(tmp_path, ("slack", "A"))
    assert cli.main(["replay", str(path), "--dry-run"]) == 0
    assert "slack" in capsys.readouterr().out


def test_cli_missing_file_is_exit_2(tmp_path, capsys):
    assert cli.main(["replay", str(tmp_path / "nope.jsonl")]) == 2
    assert "no dead-letter file" in capsys.readouterr().err
