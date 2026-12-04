"""Drive a Revit session or inspect model and profile configuration."""
import argparse
import asyncio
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


class _UsageError(Exception):
    pass


class _DriverParser(argparse.ArgumentParser):
    def error(self, message):
        # Argparse quotes the supplied values, which may be credentials.
        self.print_usage(sys.stderr)
        if self.prog.endswith(" run") and message.endswith("required: message"):
            raise _UsageError("A default message is not available in this version. Supply a message or - for stdin.")
        raise _UsageError(f"Invalid command arguments. See {self.prog} --help.")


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


def _routing(models, allow_http):
    rows = {}
    for role in ALL_ROLES:
        target = resolve(role, models, allow_http=allow_http)
        rows[role] = {"entry": models.entry(role).label if models else target.entry, "model": target.model,
                      "key": "set" if target.api_key else "missing"}
    return rows


def _driving_options(commands):
    run = commands.add_parser("run", help="send a message and finish one request")
    run.add_argument("message", help="designer message, or - to read stdin")
    confirm = run.add_mutually_exclusive_group()
    confirm.add_argument("--confirm", choices=("never", "ask", "yes"), default="never",
                         help="show the card (default), ask on a terminal, or apply unattended checks")
    confirm.add_argument("--yes", dest="confirm", action="store_const", const="yes", help="alias for --confirm yes")
    chat = commands.add_parser("chat", help="drive an in-memory session from a terminal or JSON lines")
    for cmd in (run, chat):
        cmd.add_argument("--models", type=Path, metavar="FILE", help="model routing (default: models.yml or LLM_*)")
        cmd.add_argument("--harness", type=Path, metavar="FILE", help="profile definitions (default: harness.yml)")
        cmd.add_argument("--profile", metavar="NAME", help="profile (default: configured default or roles)")
        cmd.add_argument("--lang", choices=("en", "zh"), help="override language detected from the message")
        cmd.add_argument("--allow-http", action="store_true", help="allow non-loopback HTTP model endpoints")
        cmd.add_argument("--json", action="store_true", help="write UTF-8 JSON lines")
        cmd.add_argument("--trace", type=Path, metavar="FILE", help="append a usage row per model call")
        cmd.add_argument("--trace-requests", type=Path, metavar="DIR", help="save numbered requests and replies")
        cmd.add_argument("--label", metavar="TEXT", help="run label for call traces")
        cmd.add_argument("--host", help="override the Revit add-in host")
        cmd.add_argument("--port", type=int, help="override the Revit add-in port")
        cmd.add_argument("--debug", action="store_true", help="include a redacted traceback on exceptions")


async def _drive(args):
    from revit_bridge.revit import RevitClient, RevitSettings
    from revit_harness.auto import Policy
    from revit_harness.console import Console, Output
    from revit_harness.engine import Harness as Driver
    from revit_harness.local import LocalRevit
    from revit_harness.ports import Ports
    from revit_harness.trace import CallTrace, ObservedModels, Redactor

    redactor = Redactor(os.environ.get("LLM_API_KEY", "").strip(), os.environ.get("REVIT_BRIDGE_TOKEN", "").strip())
    out = Output(args, redactor)
    client = None
    console = None
    code = 2
    try:
        allow_http = args.allow_http or os.environ.get("LLM_ALLOW_HTTP") == "1"
        models = load_models(args.models or Path("models.yml"), explicit=args.models is not None, allow_http=allow_http)
        if models:
            redactor.add(*(entry.api_key() for entry in models.entries.values()))
        registry = load_harness(args.harness or Path("harness.yml"), explicit=args.harness is not None)
        _profiles(registry, models)
        try:
            profile = registry.profile(args.profile or registry.default or "roles")
        except KeyError:
            raise ConfigError("Unknown harness profile.") from None
        rows = _routing(models, allow_http)
        out.state("config", profile=profile.name, roles=rows)
        if rows["planner"]["key"] == "missing":
            raise ConfigError("Offline chat is not available in this version. Set the planner's API key in the environment.")
        settings = RevitSettings.from_env()
        port = settings.port if args.port is None else args.port
        if not 1 <= port <= 65535:
            raise ConfigError("Revit port must be between 1 and 65535.")
        client = RevitClient(settings=settings, host=args.host, port=port)
        revit = LocalRevit(client=client)
        if args.trace_requests:
            out.diagnostic("Request traces contain the conversation, including model requests and replies.")
        log = CallTrace(args.trace, args.trace_requests, redactor)
        policy = Policy.from_env(revit.store) if getattr(args, "confirm", None) == "yes" else None
        model_port = ObservedModels(models, allow_http=allow_http, trace=log)
        h = Driver(Ports(revit, model_port, log), harness=registry, profile=profile, language=args.lang)
        with out.logs():
            async with h.bound():
                console = Console(h, args, out, policy)
                await revit.client()
                code = await (console.run() if args.command == "run" else console.chat())
    except KeyboardInterrupt:
        code = 130
    except Exception as exc:
        code = out.failure(exc)
    finally:
        if client:
            await client.disconnect()
    outcome = console.outcome if console else "error"
    if args.command == "chat" and code == 0:
        outcome = "quit"
    elif code not in (0, 3, 6, 130):
        outcome = "error"
    out.state("final", outcome=outcome, exit_code=code)
    return code


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    argv = sys.argv[1:] if argv is None else argv
    driving = bool(argv and argv[0] in ("run", "chat"))
    parser_type = _DriverParser if driving else argparse.ArgumentParser
    parser = parser_type(prog="revit-harness", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="validate configuration and show model routing")
    check.add_argument("--models", type=Path, metavar="FILE")
    check.add_argument("--allow-http", action="store_true", help="allow plain HTTP to non-loopback model endpoints")
    profiles = commands.add_parser("profiles", help="list built-in and configured profiles")
    for command in (check, profiles):
        command.add_argument("--harness", type=Path, metavar="FILE")
        command.add_argument("--json", action="store_true", help="print one JSON document")
    _driving_options(commands)
    if argv and not argv[0].startswith("-") and argv[0] not in commands.choices:
        parser.error("subcommand not available in this version")
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        print(exc, file=sys.stderr)
        if "--json" in argv:
            from revit_harness.events import Event, to_json
            print(to_json(Event("cli", {"state": "final", "outcome": "error", "exit_code": 2})), flush=True)
        return 2
    if args.command in ("run", "chat"):
        if args.json:
            for stream in (sys.stdin, sys.stdout):
                if hasattr(stream, "reconfigure") and not stream.isatty():
                    stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        return asyncio.run(_drive(args))
    try:
        harness = load_harness(args.harness or Path("harness.yml"), explicit=args.harness is not None)
        models = None
        report = {}
        if args.command == "check":
            allow_http = args.allow_http or os.environ.get("LLM_ALLOW_HTTP") == "1"
            models = load_models(args.models or Path("models.yml"), explicit=args.models is not None,
                                 allow_http=allow_http)
            report["roles"] = _routing(models, allow_http)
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
