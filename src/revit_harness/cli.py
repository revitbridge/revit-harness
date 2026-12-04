"""Inspect the harness configuration without contacting a model or Revit."""
import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from revit_harness import __version__
from revit_harness.config_file import ConfigError
from revit_harness.models import load_models, resolve
from revit_harness.names import ALL_ROLES, ANALYST, PLANNER, SUPERVISOR
from revit_harness.profiles import BUILTINS, ROLES, ROLES_ANALYST, SINGLE, Harness, load_harness


def _profiles(harness: Harness) -> list[dict]:
    base_roles = {SINGLE: (), ROLES: (PLANNER, SUPERVISOR), ROLES_ANALYST: (ANALYST, PLANNER, SUPERVISOR)}
    return [
        {**asdict(profile), "roles": [*base_roles[profile.base], *profile.roles]}
        for profile in (*BUILTINS.values(), *harness.profiles.values())
    ]


def _text(report: dict) -> str:
    lines = [
        f"{role}  entry={row['entry']}  model={row['model']}  key={row['key']}"
        for role, row in report.get("roles", {}).items()
    ]
    lines.append("Profiles")
    for profile in report["profiles"]:
        roles = ", ".join(profile["roles"]) or "none (single loop)"
        escalate = ", ".join(f"{r}={e}" for r, e in profile["escalate"].items()) or "none"
        budget = ", ".join(f"{k}={v}" for k, v in profile["budget"].items() if v is not None) or "none"
        lines.append(f"  {profile['name']}  base={profile['base']}  roles={roles}  "
                     f"escalate={escalate}  budget={budget}")
    if report["default"]:
        lines.append(f"Default profile: {report['default']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="revit-harness", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="validate configuration and show model routing")
    check.add_argument("--models", type=Path, metavar="FILE")
    profiles = commands.add_parser("profiles", help="list built-in and configured profiles")
    for command in (check, profiles):
        command.add_argument("--harness", type=Path, metavar="FILE")
        command.add_argument("--json", action="store_true", help="print one JSON document")
    argv = sys.argv[1:] if argv is None else argv
    if argv and not argv[0].startswith("-") and argv[0] not in commands.choices:
        parser.error("subcommand not available in this version")
    args = parser.parse_args(argv)
    try:
        harness = load_harness(args.harness or Path("harness.yml"), explicit=args.harness is not None)
        report = {"profiles": _profiles(harness), "default": harness.default}
        if args.command == "check":
            models = load_models(args.models or Path("models.yml"), explicit=args.models is not None)
            rows = {}
            for role in ALL_ROLES:
                target = resolve(role, models)
                rows[role] = {"entry": target.entry, "model": target.model,
                              "key": "set" if target.api_key else "missing"}
            report["roles"] = rows
    except ConfigError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(exc, file=sys.stderr)
        return 2
    print(json.dumps(report) if args.json else _text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
