"""``python -m agobackup`` / ``agobackup`` console entry point."""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agobackup", description=__doc__)
    subcommands = parser.add_subparsers(dest="command")

    serve = subcommands.add_parser("serve", help="Run the web application")
    serve.add_argument("--host", default="0.0.0.0")  # noqa: S104
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true")

    run = subcommands.add_parser("run", help="Run one backup plan and exit")
    run.add_argument("plan_id", type=int)

    verify = subcommands.add_parser("verify", help="Verify a snapshot")
    verify.add_argument("snapshot_id", type=int)
    verify.add_argument("--fraction", type=float, default=1.0)

    args = parser.parse_args(argv)

    if args.command == "run":
        from .backup.runner import run_plan
        from .db import init_db

        init_db()
        snapshot_id = run_plan(args.plan_id, trigger="cli")
        print(f"snapshot {snapshot_id}")
        return 0

    if args.command == "verify":
        from .backup.verify import verify_snapshot

        report = verify_snapshot(args.snapshot_id, fraction=args.fraction)
        print(report.summary())
        return 0 if report.passed else 1

    import uvicorn

    uvicorn.run(
        "agobackup.main:app",
        host=getattr(args, "host", "0.0.0.0"),  # noqa: S104
        port=getattr(args, "port", 8000),
        reload=getattr(args, "reload", False),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
