"""Command-line entry points for in-process measurement and offline comparison."""
import asyncio
import hashlib
import json
import math
import os
import signal
import sys
import tempfile
import threading
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

import yaml

from revit_harness import __version__
from revit_harness.config_file import ConfigError
from revit_harness.errors import ApiError
from .report import compare_files, print_profiles
from .tasks import DEVICE_NAMES, REQUIRE, check_label, is_loopback_host, load_tasks

DEFAULT_OUT = Path("bench-results")


def task_file(value):
    bundled = {"default": "tasks.yml", "supervisor": "tasks-supervisor.yml"}
    return Path(__file__).with_name(bundled[value]) if value in bundled else Path(value)


def add_bench(commands, common_options):
    bench = commands.add_parser("bench", help="measure profiles against a fixed task set")
    sub = bench.add_subparsers(dest="bench_command", required=True)
    run = sub.add_parser("run", help="measure tasks with a new session per task")
    common_options(run)
    run.add_argument("--label", help="new result file name (required for measurement)")
    run.add_argument("--profile", dest="profiles", action="extend", nargs="+", metavar="NAME",
                     help="profiles to compare, in order (repeatable)")
    run.add_argument("--tasks", type=task_file, default="default", help="default, supervisor or a YAML path")
    run.add_argument("--list-tasks", action="store_true", help="show selected task ids, kinds and skip reasons")
    run.add_argument("--repeat", type=int, default=1, metavar="N")
    run.add_argument("--only", action="extend", nargs="+", metavar="ID")
    run.add_argument("--execution-fixture", type=Path, metavar="FILE", help="synthetic JSON execution result")
    run.add_argument("--entry", choices=("web", "terminal", "mcp", "neutral"), default="web",
                     help="measure this host adapter (default: web)")
    run.add_argument("--run", choices=("confirm", "auto"), default="confirm",
                     help="with --execute, confirm once or apply unattended evidence and step checks")
    run.add_argument("--confirm", choices=("never", "once"), default="never",
                     help="send one yes after a ready reconcile with no proposed card")
    run.add_argument("--execute", action="store_true", help="run the accepted card in the open model")
    run.add_argument("--i-understand-this-changes-the-model", action="store_true",
                     help="acknowledge real execution in a disposable test model")
    run.add_argument("--allow-remote", action="store_true", help="permit a non-loopback Revit host")
    run.add_argument("--skip-requires", action="append", metavar="NAME", help="repeatable or comma-separated")
    run.add_argument("--include-placeholder-ids", action="store_true")
    run.add_argument("--timeout", type=float, default=1260, metavar="S", help="deadline per task in seconds")
    run.add_argument("--out", type=Path, default=DEFAULT_OUT, metavar="DIR")
    run.add_argument("--keep-events", action="store_true", help="include redacted metric events in task results")
    run.add_argument("--json", action="store_true", help="one JSON line per task and a final status")
    compare = sub.add_parser("compare", help="compare result files or labels task by task")
    compare.add_argument("before")
    compare.add_argument("after")
    compare.add_argument("--out", type=Path, default=DEFAULT_OUT, metavar="DIR")
    bench.set_defaults(debug=False, json=False)


def validate(args):
    from revit_bridge.revit import RevitSettings

    if not 1 <= args.repeat <= 100:
        raise ValueError("--repeat must be between 1 and 100")
    check_label(args.label, args.repeat)
    if args.timeout <= 0 or not math.isfinite(args.timeout):
        raise ValueError("--timeout must be positive and finite")
    if any(part.split(".")[0].strip().lower() in DEVICE_NAMES for part in args.out.parts):
        raise ValueError("--out names a reserved device on Windows")
    if args.out.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Choose an --out directory outside the installed package")
    if not args.allow_remote and not is_loopback_host(args.host or RevitSettings.from_env().host):
        raise ValueError("A non-loopback Revit host requires --allow-remote")


def skip_requirements(values):
    skip = tuple(name.strip() for value in values or [] for name in value.split(","))
    if any(not REQUIRE.fullmatch(name) for name in skip):
        raise ValueError("--skip-requires names use a-z, 0-9 and -")
    return skip


def selected_tasks(args):
    raw = args.tasks.read_bytes()
    tasks = load_tasks(raw)
    if args.only:
        if set(args.only) - {t["id"] for t in tasks}:
            raise ValueError("--only contains an unknown task ID")
        tasks = [t for t in tasks if t["id"] in args.only]
    return raw, tasks


@contextmanager
def stop_after_task():
    stop = asyncio.Event()

    def on_interrupt(signum, frame):
        stop.set()

    main_thread = threading.current_thread() is threading.main_thread()
    if main_thread:
        previous = signal.signal(signal.SIGINT, on_interrupt)
    try:
        yield stop
    finally:
        if main_thread:
            signal.signal(signal.SIGINT, previous)


def line(event, **data):
    print(json.dumps({"event": event, **data}, ensure_ascii=False, allow_nan=False), flush=True)


def save(result, destination, output):
    # The name was reserved before the first task. Publish the complete JSON atomically.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=destination.parent, delete=False, encoding="utf-8") as stream:
            temporary = Path(stream.name)
            json.dump(result, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
        temporary.replace(destination)
        return destination
    except OSError:
        with tempfile.NamedTemporaryFile("w", prefix="revit-harness-bench-", suffix=".json",
                                         encoding="utf-8", delete=False) as stream:
            json.dump(result, stream, ensure_ascii=False, allow_nan=False)
            output.diagnostic("Could not save to --out. Saved results in the system temp directory.")
            return Path(stream.name)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def command_run(args, output):
    from revit_bridge.revit.probe import check_connection
    from revit_harness import cli
    from .runner import DEFAULT_EXECUTION, RunOptions, run_profile, skip_reason

    skip = skip_requirements(args.skip_requires)
    if args.list_tasks:
        _, tasks = selected_tasks(args)
        for task in tasks:
            reason = skip_reason(task, skip, args.include_placeholder_ids)
            if args.json:
                line("task", **output.redactor.clean({"id": task["id"], "kind": task["kind"], "skipped": reason}))
            else:
                print(output.redactor.clean(f"{task['id']}  {task['kind']}" + (f"  SKIPPED {reason}" if reason else "")))
        if args.json:
            line("final", exit_code=0)
        return 0
    if args.label is None:
        raise ValueError("--label is required for measurement")
    if args.execute and not args.i_understand_this_changes_the_model:
        raise ValueError("--execute requires --i-understand-this-changes-the-model")
    if args.execute and args.execution_fixture:
        raise ValueError("--execute and --execution-fixture cannot be combined")
    redactor = output.redactor
    # Build before diagnosing task data: configured model keys also redact parser errors.
    h, _, trace = cli.build(cli.BuildOptions.from_cli(args), redactor=redactor)
    validate(args)
    names = args.profiles or [h.profile.name]
    try:
        profiles = [h.registry.profile(name).name for name in names]
    except KeyError:
        raise ConfigError("Unknown harness profile.") from None
    if len(set(profiles)) != len(profiles):
        raise ValueError("Each --profile must be unique")
    prefixes = [f"{args.label}-{p}" if len(profiles) > 1 else args.label for p in profiles]
    for prefix in prefixes:
        check_label(prefix, args.repeat)
    raw, tasks = selected_tasks(args)
    fixture = DEFAULT_EXECUTION
    if args.execution_fixture:
        fixture = json.loads(args.execution_fixture.read_text(encoding="utf-8"))
        if not isinstance(fixture, dict):
            raise ValueError("Execution fixture must be a JSON object")
    policy = h.options.auto_policy if args.run == "auto" else None
    options = RunOptions(fixture=fixture, timeout=args.timeout, execute=args.execute, policy=policy,
                         skip_requires=skip, include_placeholder_ids=args.include_placeholder_ids,
                         keep_events=args.keep_events, confirm_once=args.confirm == "once")
    args.out.mkdir(parents=True, exist_ok=True)
    destination = args.out / (args.label + ".json")
    if destination.exists():
        raise ValueError(f"{destination} exists. Choose another label or directory.")
    if args.execute:
        output.diagnostic("WARNING: --execute can create, change or delete elements for each profile and repeat. "
                          "Use a throwaway copy of the model.")
    if args.trace_requests:
        output.diagnostic("Request traces contain the conversation, model requests and replies.")
    roles = {}
    role_names = {p: h.registry.profile(p).model_roles for p in profiles}
    for role in dict.fromkeys(role for names in role_names.values() for role in names):
        target = await h.ports.models.resolve(role)
        roles[role] = {"entry": target.entry, "model": target.model}
    result = {"version": 3, "package_version": __version__, "label": args.label, "profiles": profiles,
              "tasks_file": str(args.tasks), "tasks_sha256": hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest(),
              "repeat": args.repeat, "entry": args.entry,
              "mode": "execute" if args.execute else "synthetic", "skip_requires": list(skip),
              "include_placeholder_ids": args.include_placeholder_ids, "incomplete": True, "runs": []}

    exit_code = 0

    def finished(profile, label, task):
        nonlocal exit_code
        if task["skipped"] == "revit_unreachable":
            exit_code = 5
        elif task.get("auto_refusal") == "lean_needs_person" and exit_code != 5:
            exit_code = 6
            output.diagnostic(f"{label}  {task['id']}  lean_needs_person")
        if args.json:
            line("task", profile=redactor.clean(profile), label=redactor.clean(label), task=task)
        else:
            state = ("SKIPPED " + task["skipped"] if task["skipped"] else task["error"] or
                     ("right" if task["correct"] else "wrong"))
            print(redactor.clean(f"{label}  {task['id']}  {state}"), flush=True)

    try:
        async with h.bound():
            if any(not skip_reason(t, skip, args.include_placeholder_ids) for t in tasks):
                try:
                    async with asyncio.timeout(15):
                        health = await check_connection(client=await h.ports.revit.client())
                        if not health["reachable"]:
                            raise ApiError(503, "revit_unreachable", health.get("error") or "Revit did not answer")
                except TimeoutError:
                    raise ApiError(503, "revit_unreachable", "Revit connection timed out") from None
            host = {"revit_bridge_version": version("revit-bridge"), "tool_count": len(h.ports.revit.list_packs())}
            with destination.open("x", encoding="utf-8") as reserved:
                json.dump(redactor.clean(result), reserved)
            with stop_after_task() as stop:
                for profile, prefix in zip(profiles, prefixes):
                    if stop.is_set():
                        break
                    record = await run_profile(h, trace, profile, prefix, tasks, args.repeat, options,
                                               stop=stop, finished_task=finished)
                    result["runs"].append({**record, "roles": {r: roles[r] for r in role_names[profile]}, "host": host})
                result["incomplete"] = stop.is_set()
    finally:
        await h.ports.revit.disconnect()
    result = redactor.clean(result)
    path = redactor.clean(str(save(result, destination, output)))
    if args.json:
        line("final", exit_code=exit_code, path=path, incomplete=result["incomplete"],
             runs=[{"profile": p["profile"], "summary": p["summary"],
                    "cross_checks": [r["trace_usage"] for r in p["runs"]]} for p in result["runs"]])
    else:
        print_profiles(result["runs"])
        print(("Interrupted. Partial results saved to " if result["incomplete"] else "Saved to ") + path)
    return exit_code


def command_bench(args):
    from revit_harness.console import Output
    from revit_harness.trace import Redactor

    output = Output(args, Redactor(os.environ.get("LLM_API_KEY"), os.environ.get("REVIT_BRIDGE_TOKEN")))
    if args.json and hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        with output.logs("httpx", "httpcore"):
            if args.bench_command == "compare":
                return compare_files(args, output.redactor)
            return asyncio.run(command_run(args, output))
    except (OSError, ConfigError, ValueError, TypeError, KeyError, ApiError, yaml.YAMLError) as exc:
        code = 5 if isinstance(exc, ApiError) and exc.payload["error"] == "revit_unreachable" else 2
        output.diagnostic(str(exc))
        if args.json:
            line("final", exit_code=code, error=output.redactor.clean(str(exc)))
        return code
