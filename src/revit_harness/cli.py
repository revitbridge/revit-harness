"""Drive a Revit session or inspect model and profile configuration."""
import argparse
import asyncio
import json
import math
import os
import sys
from collections import Counter
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from revit_harness import __version__
from revit_harness.config_file import ConfigError, entry_label
from revit_harness.models import (
    CODER, LOOKER, MONITOR, MONITOR_SECONDS, ENV_ENTRY, ModelsFile, configured_keys, load_models, resolve, resolve_entry,
    short_key_notes,
)
from revit_harness.profiles import BUILTINS, Harness, load_harness


PLANNER_BUDGET_SECONDS = 60.0
DELEGATE_PLANNER_BUDGET_SECONDS = 300.0


class _UsageError(Exception):
    pass


class _DriverParser(argparse.ArgumentParser):
    def error(self, message):
        # Argparse quotes the supplied values, which may be credentials.
        self.print_usage(sys.stderr)
        if self.prog.endswith(" run") and message.endswith("required: message"):
            raise _UsageError("A default message is not available in this version. Supply a message or - for stdin.")
        if self.prog.endswith(" bench") and message.endswith("required: bench_command"):
            raise _UsageError("A default bench action is not available in this version. Choose bench run or bench compare.")
        raise _UsageError(f"Invalid command arguments. See {self.prog} --help.")


def _profiles(harness: Harness, models: ModelsFile | None, *, validate_models=True) -> list[dict]:
    profiles = []
    available = models.entries if models else {ENV_ENTRY}
    for profile in (BUILTINS | harness.profiles).values():
        if validate_models and profile.model and profile.model not in available:
            label = entry_label(profile.model, 1)
            source = models.path if models else "the environment"
            raise ConfigError(f"profiles.{profile.name}.model: entry {label} is not defined in {source}")
        row = asdict(profile)
        if profile.model:
            row["model"] = models.entries[profile.model].label if models else entry_label(profile.model, 1)
        profiles.append({**row, "roles": ["planner"]})
    return profiles


def _text(report: dict) -> str:
    lines = [
        f"{role}  entry={row['entry']}  model={row['model']}  key={row['key']}"
        for role, row in report.get("roles", {}).items()
    ]
    lines.append("Profiles")
    for profile in report["profiles"]:
        budget = ", ".join(f"{k}={v}" for k, v in profile["budget"].items() if v is not None) or "none"
        model = profile["model"] or "planner"
        lines.append(f"  {profile['name']}  base={profile['base']}  planner={model}  budget={budget}")
    if report["default"]:
        lines.append(f"Default profile: {report['default']}")
    return "\n".join(lines)


def routing(models, allow_http, model=None):
    target = (resolve_entry(model, models, allow_http=allow_http) if model
              else resolve("planner", models, allow_http=allow_http))
    if target is None:
        raise ConfigError("The profile's model entry is not configured.")
    entry = models.entries[target.entry].label if models else target.entry
    rows = {"planner": {"entry": entry, "model": target.model, "key": "set" if target.api_key else "missing"}}
    for role in (LOOKER, CODER, MONITOR):
        if models and role in models.roles:
            target = resolve(role, models, allow_http=allow_http)
            rows[role] = {"entry": models.entry(role).label, "model": target.model,
                          "key": "set" if target.api_key else "missing"}
    return rows


def _driving_options(commands):
    run = commands.add_parser("run", help="send a message and finish one request")
    run.add_argument("message", help="designer message, or - to read stdin")
    confirm = run.add_mutually_exclusive_group()
    confirm.add_argument("--confirm", choices=("never", "ask", "yes"), default="never",
                         help="show the card (default), ask on a terminal, or report an unattended refusal")
    confirm.add_argument("--yes", dest="confirm", action="store_const", const="yes", help="alias for --confirm yes")
    chat = commands.add_parser("chat", help="drive an in-memory session from a terminal or JSON lines")
    chat.add_argument("--confirm", choices=("yes", "auto"), help="report lean_needs_person for model proposals")
    call = commands.add_parser("call", help="call an installed pack with exact parameters, without a model")
    call.add_argument("tool")
    call.add_argument("--param", action="append", default=[], metavar="NAME=VALUE")
    call.add_argument("--params-json", metavar="FILE|-", help="read a JSON object from a file or stdin")
    call.add_argument("--task", help="description to show on the card")
    call.add_argument("--dry-run", action="store_true", help="show a write card without executing")
    call.add_argument("--host", help="override the Revit add-in host")
    call.add_argument("--port", type=int, help="override the Revit add-in port")
    call.set_defaults(label=None, lang=None)
    app = commands.add_parser("app-server", help="serve JSON-RPC over UTF-8 stdio")
    app.add_argument("--models", type=Path, metavar="FILE")
    app.add_argument("--harness", type=Path, metavar="FILE")
    app.add_argument("--profile", metavar="NAME")
    app.add_argument("--approvals", choices=("none", "person"), default="none")
    app.add_argument("--client-name", metavar="NAME")
    app.set_defaults(json=False, debug=False)
    mcp = commands.add_parser("mcp", help="serve the harness as MCP tools over stdio")
    mcp.add_argument("--route", choices=("direct", "delegate"), default="direct",
                     help="choose who drives the task: the calling agent (direct) or the harness planner "
                          "(delegate). --route delegate is experimental, has not been run against real "
                          "calling agents, and relies on instructions alone to prevent unattended takeover "
                          "of a refused change, decline a replaced card or form, and mark derived values.")
    mcp.add_argument("--form-wait", type=float, metavar="SECONDS",
                     help="maximum time to wait for a client form (default: 120 seconds, 0 for no limit)")
    mcp.add_argument("--confirm", choices=("ask", "auto", "client", "never"), default="ask",
                     help="'ask' prompts the designer (default). 'auto' refuses model cards and runs structured "
                          "calls within the exclusions and budget. 'client' trusts a client prompt. "
                          "'never' disables write approvals.")
    mcp.add_argument("--no-chat-approval", action="store_true",
                     help="refuse writes when the client shows no approval form (direct ask mode only)")
    mcp.add_argument("--no-chat-grant", action="store_true",
                     help="limit chat approval to one execution per card (direct ask mode only)")
    mcp.add_argument("--unattended-client", action="append", default=[], metavar="NAME",
                     help="start this MCP client unattended without a prompt (repeatable, requires autonomy)")
    mcp.add_argument("--hide-tools", action="append", default=[], metavar="NAMES",
                     help="hide comma-separated installed tool names on this server (repeatable)")
    mcp.add_argument("--no-autonomy", action="store_true",
                     help="disable unattended execution (direct ask mode only)")
    mcp.add_argument("--no-code", action="store_true",
                     help="omit harness_code and disable planner code generation")
    mcp.add_argument("--no-generalize", action="store_true",
                     help="disable background rewrites, comparison of code runs and tool extraction")
    app.add_argument("--planner-code", action="store_true",
                     help="let the planner write code itself when no tool fits (off by default here: "
                          "the calling program writes it)")
    mcp.add_argument("--planner-code", action=argparse.BooleanOptionalAction, default=None,
                     help="let the planner write code when no tool fits (default: on for delegate, off for direct)")
    for served in (app, mcp):
        default_budget = "60 for direct, 300 for delegate" if served is mcp else "60"
        served.add_argument("--planner-budget", type=float, metavar="SECONDS",
                            help="seconds the planner's model calls of one turn may take together before the turn "
                                 f"is handed back to the calling program (default: {default_budget}; 0 for no budget)")
    mcp.add_argument("--print-instructions", action="store_true",
                     help="print the instructions this server gives the calling agent and exit, for a client "
                          "whose settings need them pasted once")
    mcp.add_argument("--monitor-budget", type=float, metavar="SECONDS", default=MONITOR_SECONDS,
                     help=f"base deadline per monitor attempt (default: {MONITOR_SECONDS} seconds)")
    mcp.add_argument("--review-first", action="store_true",
                     help="Wait for monitor review even for measured changes.")
    mcp.add_argument("--data-dir", action="append", default=[], metavar="PATH",
                     help="allow table sources under this directory (repeatable, no file access by default)")
    mcp.add_argument("--review-every-call", action="store_true",
                     help="Require review before execution even for built-in creating tools and approved templates.")
    mcp.add_argument("--monitor-parallel", type=int, choices=range(1, 9), default=4, metavar="N",
                     help="maximum concurrent monitor reviews per process (1-8, default: 4)")
    mcp.add_argument("--auto-budget", type=int, metavar="N",
                     help="unattended executions per server process (auto mode only, default: AUTO_RUN_MAX_STEPS)")
    mcp.set_defaults(json=False, debug=False)
    for cmd in (run, chat):
        cmd.add_argument("--image", action="append", type=Path, default=[], metavar="FILE")
        cmd.add_argument("--elements", metavar="1,2,3")
        cmd.add_argument("--context-json", metavar="FILE|-")
    for cmd in (run, chat, call):
        cmd.add_argument("--json", action="store_true", help="write UTF-8 JSON lines")
        cmd.add_argument("--debug", action="store_true", help="include a redacted traceback on exceptions")
    for cmd in (run, chat, mcp):
        _common_options(cmd)
        cmd.add_argument("--profile", metavar="NAME", help="profile (default: configured default or lean)")
        cmd.add_argument("--label", metavar="TEXT", help="run label for call traces")


def _common_options(cmd):
    cmd.add_argument("--models", type=Path, metavar="FILE", help="model routing (default: models.yml or LLM_*)")
    cmd.add_argument("--harness", type=Path, metavar="FILE", help="profile definitions (default: harness.yml)")
    cmd.add_argument("--lang", choices=("en", "zh"), help="override language detected from the message")
    cmd.add_argument("--allow-http", action="store_true", help="allow non-loopback HTTP model endpoints")
    cmd.add_argument("--trace", type=Path, metavar="FILE", help="append model usage and MCP harness_call phase timings")
    cmd.add_argument("--trace-requests", type=Path, metavar="DIR", help="save numbered requests and replies")
    cmd.add_argument("--host", help="override the Revit add-in host")
    cmd.add_argument("--port", type=int, help="override the Revit add-in port")


@dataclass(frozen=True, kw_only=True)
class BuildOptions:
    models: Path | None = None
    harness: Path | None = None
    profile: str | None = None
    lang: str | None = None
    host: str | None = None
    port: int | None = None
    allow_http: bool = False
    trace: Path | None = None
    trace_requests: Path | None = None
    command: str | None = None
    entry: str = "neutral"
    unattended: bool = False
    route: str = "direct"
    chat_approval: bool = False
    chat_grant: bool = False
    planner_code: bool | None = None
    planner_budget: float | None = None
    monitor_budget: float = MONITOR_SECONDS

    @classmethod
    def from_cli(cls, args):
        values = {f.name: getattr(args, f.name, f.default) for f in fields(cls)}
        command = values["command"]
        if command == "bench" and getattr(args, "profiles", None):
            values["profile"] = args.profiles[0]
        if command in ("run", "chat"):
            values["entry"] = "terminal"
        elif command == "mcp":
            values["entry"] = "mcp"
            if getattr(args, "no_code", False):
                values["planner_code"] = False
            values["chat_approval"] = (getattr(args, "confirm", None) == "ask" and values["route"] == "direct"
                                       and not getattr(args, "no_chat_approval", False))
            values["chat_grant"] = values["chat_approval"] and not getattr(args, "no_chat_grant", False)
        values["unattended"] = getattr(args, "confirm", None) in ("yes", "auto")
        return cls(**values)


def _startup_notes(keys, messages, redactor, diagnostic):
    from revit_harness.trace import Redactor

    redactor = redactor or Redactor()
    redactor.add(*keys.values())
    for message in [*short_key_notes(keys), *messages]:
        if diagnostic is None:
            print(redactor.clean_text(message), file=sys.stderr, flush=True)
        else:
            diagnostic(message)


def startup_models(path, allow_http, *, redactor=None, diagnostic=None):
    """Register credentials and report short placeholders before other configuration output."""
    messages = []
    models = None
    try:
        models = load_models(path or Path("models.yml"), explicit=path is not None, allow_http=allow_http,
                             diagnostic=messages.append)
        return models
    finally:
        _startup_notes(configured_keys(models), messages, redactor, diagnostic)


def build(options: BuildOptions, *, output=None, redactor=None, without_model=False):
    """Build the driving ports without opening a connection. The CLI observes setup diagnostics."""
    from revit_bridge.revit import RevitClient, RevitSettings
    from revit_harness.engine import Harness as Driver
    from revit_harness.local import LocalRevit
    from revit_harness.ports import Entry, Ports, TurnOptions
    from revit_harness.trace import CallTrace, ObservedModels, Redactor

    redactor = output.redactor if output is not None else redactor or Redactor()
    allow_http = options.allow_http or os.environ.get("LLM_ALLOW_HTTP") == "1"
    command = getattr(options, "command", None)
    diagnostic = output.diagnostic if output is not None else None
    if command == "call" or without_model:
        keys = configured_keys()
        if command == "call":
            _startup_notes(keys, (), redactor, diagnostic)
        else:
            redactor.add(*keys.values())
        models, registry, rows = None, Harness(), {}
        profile = registry.profile("lean")
    else:
        models = startup_models(options.models, allow_http, redactor=redactor, diagnostic=diagnostic)
        registry = load_harness(options.harness or Path("harness.yml"), explicit=options.harness is not None)
        _profiles(registry, models)
        try:
            profile = registry.profile(options.profile or registry.default or "lean")
        except KeyError:
            raise ConfigError("Unknown harness profile.") from None
        rows = routing(models, allow_http, profile.model)
    if output is not None:
        output.state("config", profile=profile.name, roles=rows)
    if rows and rows["planner"]["key"] == "missing" and command not in ("mcp", "app-server"):
        raise ConfigError("Offline chat is not available in this version. Set the planner's API key in the environment.")
    settings = RevitSettings.from_env()
    port = settings.port if options.port is None else options.port
    if not 1 <= port <= 65535:
        raise ConfigError("Revit port must be between 1 and 65535.")
    revit = LocalRevit(client=RevitClient(settings=settings, host=options.host, port=port))
    if options.trace_requests and output is not None:
        output.diagnostic("Request traces contain the conversation, including model requests and replies.")
    route = getattr(options, "route", "direct") if command == "mcp" else None
    trace = CallTrace(options.trace, options.trace_requests, redactor, route=route)
    if output is not None:
        trace.on_error = lambda message: output.diagnostic(message)
    model_port = ObservedModels(models, allow_http=allow_http, trace=trace)
    ports = Ports(revit, model_port, trace, secrets=lambda: frozenset(redactor.keys))
    entries = {"terminal": Entry.terminal, "neutral": Entry.neutral,
               "mcp": lambda: Entry.mcp(chat_approval=getattr(options, "chat_approval", False))}
    unattended = getattr(options, "unattended", False)
    entry = entries[getattr(options, "entry", "neutral")]()
    delegate = route == "delegate"
    planner_code = getattr(options, "planner_code", None)
    if planner_code is None:
        planner_code = delegate
    entry = replace(entry, planner_code=command not in ("mcp", "app-server") or planner_code)
    budget = None
    if command in ("mcp", "app-server") and not without_model:
        budget = getattr(options, "planner_budget", None)
        if budget is None:
            budget = DELEGATE_PLANNER_BUDGET_SECONDS if delegate else PLANNER_BUDGET_SECONDS
        if budget < 0 or budget != budget:
            raise ConfigError("--planner-budget must be 0 (no budget) or a positive number of seconds.")
        budget = budget or None
    turn = TurnOptions(entry=entry, unattended=unattended, planner_budget=budget, delegate=delegate,
                       monitor_budget=getattr(options, "monitor_budget", MONITOR_SECONDS))
    harness = Driver(ports, harness=registry, profile=profile, language=options.lang, options=turn)
    return harness, redactor, trace


async def _drive(args, reader):
    from revit_harness.console import Console, Output
    from revit_harness.trace import Redactor

    out = Output(args, Redactor())
    h = None
    console = None
    code = 2
    try:
        h, _, _ = build(BuildOptions.from_cli(args), output=out)
        with out.logs():
            console = Console(h, args, out, reader)
            if args.command == "call":
                code = await console.call()
            else:
                await h.ports.revit.client()
                code = await (console.run() if args.command == "run" else console.chat())
    except KeyboardInterrupt:
        code = 130
    except Exception as exc:
        code = out.failure(exc)
    finally:
        if h:
            await h.ports.revit.disconnect()
    outcome = console.outcome if console else "error"
    if args.command == "chat" and code == 0:
        outcome = "quit"
    elif code not in (0, 3, 6, 130):
        outcome = "error"
    out.state("final", outcome=outcome, exit_code=code)
    return code


def main(argv: list[str] | None = None, *, reader=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    argv = sys.argv[1:] if argv is None else argv
    from revit_harness.bench.commands import add_bench, command_bench

    driving = bool(argv and argv[0] in ("run", "chat", "call", "mcp", "bench", "app-server"))
    parser_type = _DriverParser if driving else argparse.ArgumentParser
    parser = parser_type(prog="revit-harness", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("experience", help="show measured creating calls, winners and repeated refusals")
    grants = commands.add_parser("grants", help="list or revoke the designer's stored project grants")
    grants.add_argument("--revoke", metavar="PREFIX|all", help="remove one matching grant, or all project grants")
    tools = commands.add_parser("tools", help="list or change trust in installed user tool templates")
    actions = tools.add_mutually_exclusive_group(required=True)
    actions.add_argument("--trust", metavar="NAME", help="trust the current template of a user tool")
    actions.add_argument("--untrust", metavar="NAME", help="remove trust in a user tool")
    actions.add_argument("--list", action="store_true", help="list recorded names and template digests")
    check = commands.add_parser("check", help="validate configuration and show model routing")
    check.add_argument("--models", type=Path, metavar="FILE")
    check.add_argument("--allow-http", action="store_true", help="allow plain HTTP to non-loopback model endpoints")
    profiles = commands.add_parser("profiles", help="list built-in and configured profiles")
    doctor = commands.add_parser("doctor", help="report what is installed, connected and missing; changes nothing")
    doctor.add_argument("--models", type=Path, metavar="FILE")
    doctor.add_argument("--harness", type=Path, metavar="FILE")
    doctor.add_argument("--allow-http", action="store_true")
    doctor.add_argument("--host", help="override the Revit add-in host")
    doctor.add_argument("--port", type=int, help="override the Revit add-in port")
    doctor.add_argument("--json", action="store_true", help="print one JSON document")
    for command in (check, profiles):
        command.add_argument("--harness", type=Path, metavar="FILE")
        command.add_argument("--json", action="store_true", help="print one JSON document")
    _driving_options(commands)
    add_bench(commands, _common_options)
    if argv and not argv[0].startswith("-") and argv[0] not in commands.choices:
        parser.error("subcommand not available in this version")
    try:
        args = parser.parse_args(argv)
        if args.command == "mcp" and (not math.isfinite(args.monitor_budget) or args.monitor_budget <= 0):
            raise _UsageError("--monitor-budget must be a positive finite number of seconds.")
        if args.command == "mcp" and args.form_wait is not None:
            if not math.isfinite(args.form_wait) or args.form_wait < 0:
                raise _UsageError("--form-wait must be 0 (no limit) or a positive finite number of seconds.")
        if args.command == "mcp" and args.auto_budget is not None:
            if args.confirm != "auto":
                raise _UsageError("--auto-budget requires --confirm auto.")
            if args.auto_budget < 0:
                raise _UsageError("--auto-budget must be a nonnegative integer.")
    except _UsageError as exc:
        print(exc, file=sys.stderr)
        if "--json" in argv and argv[0] not in ("mcp", "app-server"):
            if argv[0] == "bench":
                print(json.dumps({"event": "final", "error": str(exc), "exit_code": 2}), flush=True)
            else:
                from revit_harness.events import Event, to_json
                print(to_json(Event("cli", {"state": "final", "outcome": "error", "exit_code": 2})), flush=True)
        return 2
    if args.command == "experience":
        from revit_harness import experience
        from revit_harness.local import LocalRevit

        print("\n".join(experience.display(LocalRevit())))
        return 0
    if args.command == "tools":
        from revit_harness.packs import LocalToolStore
        from revit_harness.new_tools import NewTools

        registry = NewTools()
        try:
            if args.list:
                kept = registry.kept()
                if not kept:
                    print("No kept tools.")
                for name, digest in sorted(kept.items()):
                    print(f"{name}  {digest}")
            elif args.trust:
                registry.trust(LocalToolStore(), args.trust)
                print(f"Trusted the current template of {args.trust}.")
            else:
                if registry.untrust(args.untrust):
                    print(f"Removed trust for {args.untrust}.")
                else:
                    print(f"No trust to remove for {args.untrust}.")
        except (ValueError, OSError, RuntimeError) as exc:
            print(str(exc) if isinstance(exc, ValueError) else "Could not access the kept tool record.", file=sys.stderr)
            return 2
        return 0
    if args.command == "grants":
        from revit_harness.project_grants import GrantUpdateIncomplete, ProjectGrants, expires_at
        store = ProjectGrants()
        if args.revoke is None:
            rows = store.entries()
            if not rows:
                print("No stored project grants.")
            prefixes = Counter(key[:12] for key in rows)
            for digest, row in sorted(rows.items()):
                prefix = digest[:12] if prefixes[digest[:12]] == 1 else digest
                print(f"{prefix}  {row['label']}  {row['client']}  created {row['created']}  expires {expires_at(row).isoformat()}")
        else:
            try:
                count = store.revoke(args.revoke)
            except GrantUpdateIncomplete as exc:
                print(f"The requested grants were revoked, but {exc}", file=sys.stderr)
                return 2
            except (ValueError, OSError, RuntimeError) as exc:
                print(str(exc) if isinstance(exc, ValueError) else "Could not update the project grant file.",
                      file=sys.stderr)
                return 2
            print(f"Revoked {count} project grant(s).")
        return 0
    if args.command == "bench":
        return command_bench(args)
    if args.command == "doctor":
        from revit_harness.doctor import command as command_doctor
        return command_doctor(args)
    if args.command == "app-server":
        from revit_harness.app_server import serve
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
        # As under mcp: the client reads stderr as UTF-8, never in the locale's encoding.
        if hasattr(sys.stderr, "reconfigure") and not sys.stderr.isatty():
            sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
        return asyncio.run(serve(args, reader if reader is not None else sys.stdin.buffer))
    if args.command == "mcp":
        try:
            from revit_harness.mcp_server import serve
        except ImportError:
            print("The MCP Python SDK is required. Install revit-harness[mcp].", file=sys.stderr)
            return 2
        if args.print_instructions:
            from revit_harness.mcp_server import instructions_for
            print(instructions_for(args.route, BuildOptions.from_cli(args).chat_approval))
            return 0
        # The client reads this server's stderr as UTF-8 and stops reading at the first byte
        # that is not: a locale encoding (cp936 on a Chinese Windows) must never reach it.
        if hasattr(sys.stderr, "reconfigure") and not sys.stderr.isatty():
            sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
        return asyncio.run(serve(args))
    if args.command in ("run", "chat", "call"):
        if reader is None:
            reader = sys.stdin
        if args.json:
            for stream in (reader, sys.stdout):
                if hasattr(stream, "reconfigure") and not stream.isatty():
                    stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        return asyncio.run(_drive(args, reader))
    try:
        models = None
        report = {}
        if args.command == "check":
            allow_http = args.allow_http or os.environ.get("LLM_ALLOW_HTTP") == "1"
            models = startup_models(args.models, allow_http)
        harness = load_harness(args.harness or Path("harness.yml"), explicit=args.harness is not None)
        report["profiles"] = _profiles(harness, models, validate_models=args.command == "check")
        if args.command == "check":
            report["roles"] = routing(models, allow_http, harness.profile(harness.default or "lean").model)
        report["default"] = harness.default or "lean"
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
