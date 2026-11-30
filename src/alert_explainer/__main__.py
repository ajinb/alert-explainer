"""`python -m alert_explainer` and `alert-explainer` entry point.

    alert-explainer                 # run the service (same as `serve`)
    alert-explainer serve
    alert-explainer replay FILE     # re-deliver a dead-letter file; see replay.py
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import uvicorn


def serve() -> None:
    uvicorn.run(
        "alert_explainer.app:app",
        # Loopback unless told otherwise; the container image sets 0.0.0.0.
        host=os.environ.get("ALERT_EXPLAINER_HOST", "127.0.0.1"),
        port=int(os.environ.get("ALERT_EXPLAINER_PORT", "8080")),
        log_level=os.environ.get("ALERT_EXPLAINER_LOG_LEVEL", "info").lower(),
    )


def _replay(args: argparse.Namespace) -> int:
    from .replay import replay

    try:
        summary = asyncio.run(
            replay(
                args.file,
                only_sink=args.sink,
                out_path=args.out,
                in_place=args.in_place,
                dry_run=args.dry_run,
            )
        )
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(("dry run: " if args.dry_run else "") + summary.describe())
    return 0 if args.dry_run or summary.remaining == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="alert-explainer")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the webhook service (default)")
    rp = sub.add_parser("replay", help="re-deliver records from a dead-letter JSONL file")
    rp.add_argument("file", help="dead-letter file (DEAD_LETTER_PATH)")
    rp.add_argument("--sink", help="deliver every record to this sink instead of its original one")
    rp.add_argument("--out", help="where to write records that still fail (default FILE.remaining)")
    rp.add_argument("--in-place", action="store_true",
                    help="consume FILE: leftovers are appended back to it")
    rp.add_argument("--dry-run", action="store_true", help="count records per sink; send nothing")
    args = parser.parse_args(argv)

    if args.command == "replay":
        return _replay(args)
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
