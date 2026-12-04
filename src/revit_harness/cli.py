"""Inspect the harness configuration without contacting a model or Revit."""
import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from revit_harness import __version__
from revit_harness.config_file import ConfigError, entry_label
from revit_harness.models import ModelsFile, load_models, resolve
from revit_harness.names import ALL_ROLES
from revit_harness.profiles import BASE_ROLES, BUILTINS, Harness, load_harness


def _profiles(harness: Harness, models: ModelsFile | None) -> list[dict]:
    profiles = []
    for profile in (*BUILTINS.values(), *harness.profiles.values()):
        escalate = {}
        for position, (role, name) in enumerate(profile.escalate.items(), 1):
            if models is None:
                escalate[role] = entry_label(name, position)
            elif name in models.entries:
                escalate[role] = models.entries[name].label
            else:
                raise ConfigError(f"profiles.{profile.name}.escalate.{role}: "
                                  f"entry {entry_label(name, position)} is not defined in {models.path}")
        profiles.append({**asdict(profile), "roles": [*BASE_ROLES[profile.base], *profile.roles],
                         "escalate": escalate})
    return profiles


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
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(prog="revit-harness", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="validate configuration and show model routing")
    check.add_argument("--models", type=Path, metavar="FILE")
    check.add_argument("--allow-http", action="store_true", help="allow plain HTTP to non-loopback model endpoints")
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
        models = None
        report = {}
        if args.command == "check":
            allow_http = args.allow_http or os.environ.get("LLM_ALLOW_HTTP") == "1"
            models = load_models(args.models or Path("models.yml"), explicit=args.models is not None,
                                 allow_http=allow_http)
            rows = {}
            for role in ALL_ROLES:
                target = resolve(role, models, allow_http=allow_http)
                rows[role] = {"entry": models.entry(role).label if models else target.entry, "model": target.model,
                              "key": "set" if target.api_key else "missing"}
            report["roles"] = rows
        report["profiles"] = _profiles(harness, models)
        report["default"] = harness.default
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
