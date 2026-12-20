"""One read-only report of what is installed and what is missing.

For a person or another program that has to decide whether this install can be
used. It always prints the whole report: a missing model, key or Revit is an
item in it, not a reason to stop. It reports key availability by variable name.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from pathlib import Path

from revit_harness import __version__
from revit_harness.config_file import ConfigError
from revit_harness.models import configured_keys, short_key_notes

VERIFY = ("To verify this install, read this report (revit-harness doctor --json, or the MCP tool "
          "harness_status). Do not read the source, import revit_harness or connect to Revit yourself.")


def model_report(models_file, allow_http, harness_file=None, *, keys=None):
    """Report routing or configuration errors. Collect configured keys for cleaning the full report."""
    from revit_harness import cli
    from revit_harness.profiles import load_harness

    try:
        models = cli.startup_models(models_file, allow_http)
        if keys is not None and models:
            keys.update(configured_keys(models))
        registry = load_harness(harness_file or Path("harness.yml"), explicit=harness_file is not None)
        cli._profiles(registry, models)  # the same validation the server runs at startup
        profile = registry.profile(registry.default or "lean")
        roles = cli.routing(models, allow_http, profile.model)
    except (ConfigError, KeyError) as exc:
        return {"ok": False, "source": str(models_file) if models_file else "environment",
                "error": str(exc) or "Unknown harness profile."}
    report = {"ok": roles["planner"]["key"] == "set", "source": str(models.path) if models else "environment",
              "roles": roles}
    if not report["ok"]:
        report["error"] = "The planner's API key is not set in the environment."
    elif roles.get("coder", {}).get("key") == "missing":
        report.update(ok=False, error="The coder's API key is not set in the environment.")
    elif roles.get("monitor", {}).get("key") == "missing":
        report.update(ok=False, error="The monitor's API key is not set in the environment.")
    return report


async def revit_report(host=None, port=None, *, keys=None):
    """Whether the add-in answers, and what it reports about itself. One capability read; no document read."""
    from revit_bridge.revit import RevitClient, RevitSettings
    from revit_bridge.revit.capabilities import discover
    from revit_harness.read_client import BridgeWait, ObservedClient

    endpoint, client = "unknown", None
    try:
        settings = RevitSettings.from_env()
        port = settings.port if port is None else port
        endpoint = f"{host or settings.host}:{port}"
        if not 1 <= port <= 65535:
            raise ValueError("Revit port must be between 1 and 65535.")
        client = RevitClient(settings=settings, host=host, port=port)
        with BridgeWait(lambda: (keys or configured_keys()).values()).bound() as wait:
            caps = await discover(ObservedClient(client))
    except Exception as exc:  # noqa: BLE001 - every failure is one line of the report
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        return {"reachable": False, "endpoint": endpoint, "error": detail, "settings_error": isinstance(exc, ValueError)}
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
    if not caps.supported:
        if caps.error_kind == "auth":
            return {"reachable": True, "endpoint": endpoint, "refused": True,
                    "error": "the add-in answered but refused the token"}
        reachable = caps.state == "unsupported"
        return wait.attach({"reachable": reachable, "endpoint": endpoint,
                            "error": caps.reason or ("add-in too old to report its version" if reachable else "no answer")})
    info = caps.info
    return {"reachable": True, "endpoint": endpoint, "addin_version": info.get("addin_version"),
            "revit": info.get("revit"), "open_view_by_id": bool(caps.can_activate_view_by_id)}


def next_steps(models, revit):
    steps = []
    if not models["ok"] and models.get("roles", {}).get("planner", {}).get("key") != "set":
        if "roles" in models:
            steps.append("Set the planner's API key in the environment of the program that starts revit-harness "
                         "(variable name: LLM_API_KEY, or the api_key_env named in the models file). "
                         "Never write the key into a file.")
        else:
            steps.append("Configure a model: set LLM_BASE_URL, LLM_MODEL and LLM_API_KEY in the environment, "
                         "or pass --models with the absolute path of a models file. "
                         f"Reported problem: {models['error']}")
        steps.append("Until a model is configured, requests in words are unavailable; structured calls "
                     "(revit-harness call, MCP harness_call) still work.")
    if models.get("roles", {}).get("coder", {}).get("key") == "missing":
        steps.append("Set the environment variable named by the coder entry's api_key_env to enable code handoffs.")
    if models.get("roles", {}).get("monitor", {}).get("key") == "missing":
        steps.append("Set the environment variable named by the monitor entry's api_key_env to enable the monitor.")
    if revit.get("settings_error"):
        steps.append(f"Fix the Revit connection settings (REVIT_BRIDGE_HOST, REVIT_BRIDGE_PORT, "
                     f"REVIT_BRIDGE_TIMEOUT or --port): {revit['error']}")
    elif revit.get("refused"):
        steps.append("Set REVIT_BRIDGE_TOKEN to the add-in's token in the environment of the program that "
                     "starts revit-harness.")
    elif (revit.get("revit_dialog") or {}).get("dialog_digest"):
        steps.append("Check the blocking dialog in Revit before trying the bridge again.")
    elif not revit["reachable"]:
        steps.append(f"Start Revit, open a model and switch the bridge on (Add-Ins tab > Revit Bridge). "
                     f"Expected at {revit['endpoint']}.")
    elif not revit.get("open_view_by_id"):
        steps.append("Optional: update the Revit add-in to 0.7.0 or later to open a view that shares its name.")
    return steps


async def report(models_file=None, harness_file=None, allow_http=False, host=None, port=None):
    from revit_harness.trace import Redactor

    allow_http = allow_http or os.environ.get("LLM_ALLOW_HTTP") == "1"
    keys = configured_keys()
    models = model_report(models_file, allow_http, harness_file, keys=keys)
    revit = await revit_report(host, port, keys=keys)
    usable = revit["reachable"] and not revit.get("refused")
    data = {
        "revit_harness": __version__,
        "executable": str(Path(sys.argv[0]).resolve()) if sys.argv and sys.argv[0] else sys.executable,
        "python": sys.executable,
        "mcp_server": "available" if importlib.util.find_spec("mcp") else "install revit-harness[mcp]",
        "models": models,
        "revit": revit,
        "ready": {"requests_in_words": models.get("roles", {}).get("planner", {}).get("key") == "set" and usable,
                  "structured_calls": usable},
        "next": next_steps(models, revit),
        "how_to_verify": VERIFY,
    }
    if notes := short_key_notes(keys):
        data["notes"] = notes
    return _clean_values(data, Redactor(*keys.values()))


def text(data):
    models, revit = data["models"], data["revit"]
    lines = [f"revit-harness {data['revit_harness']}  ({data['executable']})",
             f"MCP server: {data['mcp_server']}"]
    if "roles" in models:
        for role, row in models["roles"].items():
            lines.append(f"Model {role}: {row['entry']} / {row['model']}, key {row['key']}")
    else:
        lines.append(f"Model: not configured ({models['error']})")
    if revit.get("refused"):
        lines.append(f"Revit: answered at {revit['endpoint']} but refused the token")
    elif revit["reachable"]:
        by_id = "yes" if revit.get("open_view_by_id") else "no"
        lines.append(f"Revit: connected at {revit['endpoint']}, add-in {revit.get('addin_version') or 'unknown'}, "
                     f"open view by id: {by_id}")
    else:
        lines.append(f"Revit: not reachable at {revit['endpoint']} ({revit.get('error')})")
    ready = data["ready"]
    lines.append(f"Ready: requests in words {'yes' if ready['requests_in_words'] else 'no'}, "
                 f"structured calls {'yes' if ready['structured_calls'] else 'no'}")
    lines.extend(f"Note: {note}" for note in data.get("notes", []))
    lines.extend(f"Next: {step}" for step in data["next"])
    return "\n".join(lines)


def command(args):
    import json

    data = asyncio.run(report(args.models, args.harness, args.allow_http, args.host, args.port))
    code = 0 if data["models"]["ok"] and data["ready"]["requests_in_words"] else 1
    print(json.dumps(data, ensure_ascii=False) if args.json else text(data))
    return code


def _clean_values(value, redactor):
    """Redact text values only. Field names are fixed words; rewriting them breaks the report."""
    if isinstance(value, dict):
        return {key: _clean_values(item, redactor) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean_values(item, redactor) for item in value]
    return redactor.clean_text(value) if isinstance(value, str) else value
