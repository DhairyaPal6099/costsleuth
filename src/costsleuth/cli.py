"""Command-line entry point. Subcommands (ingest, detect, sim, ...) are added in later tasks."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from pydantic import ValidationError

from costsleuth import __version__
from costsleuth.core.settings import get_settings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="costsleuth")
    parser.add_argument("--version", action="version", version=f"costsleuth {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check-config", help="validate settings and print the tenant allowlist")
    args = parser.parse_args(argv)

    if args.command == "check-config":
        try:
            settings = get_settings()
        except ValidationError as exc:
            sys.stderr.write(f"invalid configuration:\n{exc}\n")
            return 2
        tenants = ", ".join(sorted(str(t) for t in settings.allowed_tenant_ids))
        sys.stdout.write(f"ok: allowed tenants = {tenants}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
