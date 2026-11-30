"""Re-deliver the dead-letter file once the sink is healthy again.

    alert-explainer replay /var/lib/alert-explainer/dead-letter.jsonl
    alert-explainer replay dead-letter.jsonl --sink webhook      # reroute: Slack is still down
    alert-explainer replay dead-letter.jsonl --dry-run           # what is in there?
    alert-explainer replay dead-letter.jsonl --in-place          # consume the file

Each record goes back to the sink it failed on (or to ``--sink``) with the
normal retry policy. Nothing is ever dropped: records that fail again, name a
sink that is not configured, or cannot be parsed are written back out.

By default the input file is left untouched and leftovers go to
``<file>.remaining``. ``--in-place`` first moves the file aside atomically, so a
running service can keep appending new failures to a fresh file while the
replay runs, then appends the leftovers back to the original path.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from pydantic import ValidationError

from .config import Settings, settings
from .models import EnrichedAlert
from .sink import Sink, build_sinks, deliver_with_retry


@dataclass
class ReplaySummary:
    delivered: int = 0
    failed: int = 0
    unconfigured: int = 0
    unreadable: int = 0
    by_sink: Counter = field(default_factory=Counter)
    remaining_path: Path | None = None

    @property
    def remaining(self) -> int:
        return self.failed + self.unconfigured + self.unreadable

    def describe(self) -> str:
        sinks = ", ".join(f"{n} {s}" for s, n in sorted(self.by_sink.items())) or "none"
        text = (
            f"delivered {self.delivered}, failed again {self.failed}, "
            f"sink not configured {self.unconfigured}, unreadable {self.unreadable} "
            f"(records by sink: {sinks})"
        )
        if self.remaining_path is not None:
            text += f"; {self.remaining} record(s) kept in {self.remaining_path}"
        return text


def _write_lines(path: Path, lines: list[str], mode: str) -> None:
    with path.open(mode, encoding="utf-8") as f:
        for line in lines:
            f.write(line.rstrip("\n") + "\n")


async def replay(
    path: str | Path,
    *,
    only_sink: str | None = None,
    out_path: str | Path | None = None,
    in_place: bool = False,
    dry_run: bool = False,
    cfg: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> ReplaySummary:
    cfg = cfg if cfg is not None else settings
    source = Path(path)
    if not source.exists():
        raise FileNotFoundError(f"no dead-letter file at {source}")

    work = source
    if in_place and not dry_run:
        # Move aside first: new failures from a running service land in a fresh
        # file at `source` instead of being overwritten by our rewrite.
        work = source.with_name(source.name + ".replaying")
        if work.exists():
            raise FileExistsError(f"{work} exists; another replay may be running")
        os.replace(source, work)

    sinks: dict[str, Sink] = {s.name: s for s in build_sinks(cfg)}
    if only_sink is not None and only_sink not in sinks:
        raise ValueError(f"--sink {only_sink!r} is not configured (have: {sorted(sinks)})")

    summary = ReplaySummary()
    leftovers: list[str] = []
    own_client = client is None
    http = client or httpx.AsyncClient(timeout=cfg.delivery_timeout_seconds)
    try:
        for raw in work.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            try:
                record = json.loads(raw)
                enriched = EnrichedAlert.model_validate(record["enriched"])
                target = only_sink or record["sink"]
            except (json.JSONDecodeError, KeyError, TypeError, ValidationError):
                summary.unreadable += 1
                leftovers.append(raw)
                continue
            summary.by_sink[target] += 1
            sink = sinks.get(target)
            if sink is None:
                summary.unconfigured += 1
                leftovers.append(raw)
                continue
            if dry_run:
                continue
            ok = await deliver_with_retry(
                sink,
                enriched,
                http,
                max_attempts=cfg.delivery_max_attempts,
                dead_letter_path="",  # we keep leftovers ourselves
            )
            if ok:
                summary.delivered += 1
            else:
                summary.failed += 1
                leftovers.append(raw)
    finally:
        if own_client:
            await http.aclose()

    if dry_run:
        return summary
    if in_place:
        if leftovers:
            _write_lines(source, leftovers, "a")
            summary.remaining_path = source
        work.unlink()
    elif leftovers:
        target_path = Path(out_path) if out_path else source.with_name(source.name + ".remaining")
        _write_lines(target_path, leftovers, "w")
        summary.remaining_path = target_path
    return summary
