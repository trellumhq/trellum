"""Offline stdout-only preparation: python -m apps.runner.analysis_qualification."""
import argparse
import json
from pathlib import Path
from .profile import InvalidProfile, engine_proposal, load
from .report import inspect


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=("prepare", "inspect", "probe"), default="inspect")
    parser.add_argument("--profile", type=Path)
    args = parser.parse_args(argv)
    if args.command == "probe":
        parser.exit(2, "Real probes unavailable: storage/input/collection feasibility and reviewed transport/observer required. No action performed.\n")
    try:
        profile = load(args.profile) if args.profile else None
    except (InvalidProfile, OSError):
        parser.exit(2, "Invalid or unreadable operator profile. No action performed.\n")
    result = inspect(profile)
    if args.command == "prepare" and profile:
        result["engine_create_proposal_only"] = engine_proposal(profile)
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
