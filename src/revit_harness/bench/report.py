"""Render repeat statistics and apply the web bench comparison policy."""
import json
from pathlib import Path

from .metrics import TOKEN_FIELDS, compare_exit_code, compare_runs, stat
from .tasks import LABEL


def show(value: object) -> str:
    if value is None:
        return "?"
    if isinstance(value, float):
        return f"{value:.1f}" if not value.is_integer() else str(int(value))
    return str(value)


def show_stat(value: dict) -> str:
    """The median, and the range when the repeats differ."""
    if value["median"] is None:
        return "?"
    if value["min"] == value["max"]:
        return show(value["median"])
    return f"{show(value['median'])} ({show(value['min'])}-{show(value['max'])})"


def table(rows: list[list[str]]) -> str:
    widths = [max(len(row[index]) for row in rows if index < len(row)) for index in range(len(rows[0]))]
    return "\n".join("  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)).rstrip()
                     for row in rows)


METRIC_HEADERS = ["Calls", "Input", "Output", "Cache read", "Cache write", "Model ms"]
METRIC_FIELDS = ["calls", *TOKEN_FIELDS, "ms"]


def task_turns(profile):
    values = {}
    for run in profile.get("runs", []):
        for task in run["tasks"]:
            if not task.get("skipped"):
                values.setdefault(task["id"], []).append(None if task.get("error") else task["turns"])
    return {name: stat(turns) for name, turns in values.items()}


def correct_score(correct, scored, confirmations):
    score = f"{correct}/{scored}"
    return score if confirmations is None else f"{score} ({confirmations} need confirmation)"


def print_comparison(rows: list[dict], before: dict, after: dict) -> None:
    def side(value: dict | None, confirmations) -> str:
        if value is None:
            return "missing"
        if value["skipped"] or not value["runs"]:
            return "skipped"
        count = value.get("needs_confirmation")
        return correct_score(value["correct"], value["runs"], confirmations if count is None else count)

    def number(value: object, ran: bool) -> str:
        return show(value) if ran else "-"

    times = []
    confirmations = []
    for profile in (before, after):
        counts = {}
        for run in profile.get("runs", []):
            for task in run["tasks"]:
                if "needs_confirmation" in task and not task.get("skipped"):
                    counts.setdefault(task["id"], 0)
                    if task.get("correct") and task["needs_confirmation"]:
                        counts[task["id"]] += 1
        confirmations.append(counts)
        turns = task_turns(profile)
        times.append({t["id"]: {**t["metrics"], "turns": turns[t["id"]]} for t in profile["summary"]["tasks"]
                      if t["id"] in turns})
    timing = ["Turns", "Model ms", "Wall ms"] if any(times) else []
    lines = [["Task", "Correct", "Calls", "Input", "Output", "Cache read", "Cache write", *timing, "Status"]]
    for row in rows:
        old, new = (side(row[key], counts.get(row["id"]))
                    for key, counts in zip(("before", "after"), confirmations))
        ran = [old not in ("skipped", "missing"), new not in ("skipped", "missing")]
        cells = [f"{number(row['tokens'][field]['before'], ran[0])} -> {number(row['tokens'][field]['after'], ran[1])}"
                 for field in ("calls", *TOKEN_FIELDS)]
        status = row["status"] + (": " + "; ".join(row["reasons"]) if row["reasons"] else "")
        if timing:
            for field in ("turns", "ms", "elapsed_ms"):
                pair = []
                for present, measured in zip(ran, times):
                    stats = measured.get(row["id"], {}).get(field, {})
                    pair.append(number(stats.get("median"), present))
                cells.append(" -> ".join(pair))
        lines.append([row["id"], f"{old} -> {new}", *cells, status])
    print(table(lines))
    print("Medians over the repeats; ? = unknown, - = not run.")


def result_path(value: str, out: Path) -> Path:
    """A results file, or a label looked up as <out>/<label>.json."""
    path = Path(value)
    if path.is_file() or value.lower().endswith(".json") or not LABEL.fullmatch(value):
        return path
    return out / (value + ".json")


def feedback_policy(result: dict) -> str:
    """How a results file fed execution results back; one written before the bench recorded it
    reported once per task."""
    policy = result.get("feedback_policy")
    return policy if isinstance(policy, str) and policy else "one report per task"


def confirm_policy(result: dict) -> str:
    """How a results file answered a ready proposal; one written before the bench recorded it never did."""
    policy = result.get("confirm_policy")
    return policy if policy in ("never", "once") else "never"


def compare_profiles(before: dict, after: dict) -> int:
    rows = compare_runs(before, after)
    print_comparison(rows, before, after)
    code = compare_exit_code(rows)
    for field, label in (("revit_bridge_version", "revit_bridge version"), ("tool_count", "tool count")):
        old, new = (run.get("host", {}).get(field) for run in (before, after))
        if old != new:
            print(f"NOTE: {label} differs: before {old if old is not None else 'unknown'}, "
                  f"after {new if new is not None else 'unknown'}.")
    policies = feedback_policy(before), feedback_policy(after)
    if policies[0] != policies[1]:
        # A task whose report was sent back is measured over more reports in one of the two runs.
        print(f"NOTE: the runs fed execution results back differently: before {policies[0]}, after "
              f"{policies[1]}; a task the host sent back is not comparable on its report step.")
        code = code or 3
    confirms = confirm_policy(before), confirm_policy(after)
    if confirms[0] != confirms[1]:
        # A task that stopped at a ready proposal got one more turn in one of the two runs.
        print(f"NOTE: the runs confirmed ready proposals differently: before --confirm {confirms[0]}, after "
              f"--confirm {confirms[1]}; a task that stopped at a proposal is not comparable.")
        code = code or 3
    if "run" in before and "run" in after and before["run"] != after["run"]:
        print(f"NOTE: execution policy differs: before {before['run']}, after {after['run']}.")
        code = code or 3
    modes = before.get("chat_mode", "auto"), after.get("chat_mode", "auto")
    if modes[0] != modes[1]:
        print(f"NOTE: the runs asked for different chat modes: before {modes[0]}, after {modes[1]}.")
    ran = modes_seen(before), modes_seen(after)
    if ran[0] != ran[1]:
        # What the host actually ran: a cloud host runs its default whatever is asked.
        print(f"NOTE: the host ran different chat modes: before {', '.join(ran[0]) or 'not reported'}, after "
              f"{', '.join(ran[1]) or 'not reported'}.")
    return code


def modes_seen(result: dict) -> list[str]:
    """The chat modes a results file's host said its turns ran in; none for a file without them."""
    chat = result.get("chat") if isinstance(result.get("chat"), dict) else {}
    seen = chat.get("modes_seen")
    return [m for m in seen if isinstance(m, str)] if isinstance(seen, list) else []


def print_profiles(profiles):
    rows = [["Profile", "Right/scored", "Turns", "Role", *METRIC_HEADERS, "Wall ms"]]
    for profile in profiles:
        summary = profile["summary"]
        turns_by_task = task_turns(profile)
        details = [["Task", "Correct", "Turns", "Role", *METRIC_HEADERS, "Wall ms"]]
        for task in summary["tasks"]:
            if task["skipped"]:
                details.append([task["id"], "skipped"])
                continue
            metrics = task["metrics"]
            details.append([task["id"], f"{task['correct']}/{task['runs']}", show_stat(turns_by_task[task["id"]]),
                            "all", *[show_stat(metrics[f]) for f in METRIC_FIELDS], show_stat(metrics["elapsed_ms"])])
            for role, counts in task["by_role"].items():
                details.append(["", "", "", role, *[show_stat(counts[f]) for f in METRIC_FIELDS], ""])
        print(profile["profile"])
        print(table(details))
        tasks = [[t for t in run["tasks"] if not t.get("skipped")] for run in profile["runs"]]
        turns = stat([sum(t["turns"] for t in batch) for batch in tasks])
        elapsed = stat([sum(t["elapsed_ms"] for t in batch) for batch in tasks])
        score = correct_score(show_stat(summary["correct"]), show_stat(summary["scored"]),
                              show_stat(summary["needs_confirmation"]))
        rows.append([profile["profile"], score,
                     show_stat(turns), "all", *[show_stat(summary["totals"][f]) for f in METRIC_FIELDS],
                     show_stat(elapsed)])
        for role, counts in summary["by_role"].items():
            rows.append(["", "", "", role, *[show_stat(counts[f]) for f in METRIC_FIELDS], ""])
    print(table(rows))
    for profile in profiles:
        for run in profile["runs"]:
            check = run["trace_usage"]
            state = "matches" if check["match"] else "DIFFERS in " + ", ".join(check["mismatches"])
            print(f"{run['label']} CallTrace {state}")
    for other in profiles[1:]:
        print(f"{profiles[0]['profile']} -> {other['profile']}")
        print_comparison(compare_runs(profiles[0], other), profiles[0], other)


def load_result(path, redactor):
    data = redactor.clean(json.loads(path.read_text(encoding="utf-8")))
    if isinstance(data, dict):
        if data.get("version") == 2 and "summary" in data:
            return data
        if data.get("version") == 3 and isinstance(data.get("runs"), list) and (data["runs"] or data.get("incomplete")):
            return data
    raise ValueError(f"{path}: expected a version 3 result or a host version 2 result")


def compare(before: dict, after: dict) -> int:
    code = 0
    for field, name in (("tasks_sha256", "task-file hash"), ("package_version", "package version"),
                        ("version", "result-file version"), ("mode", "execution mode")):
        if before.get(field) != after.get(field):
            print(f"NOTE: {name} differs: before {before.get(field, 'unknown')}, after {after.get(field, 'unknown')}.")
            code = 3
    old_entry, new_entry = before.get("entry", "web"), after.get("entry", "web")
    if old_entry != new_entry:
        print(f"NOTE: entry differs: before {old_entry}, after {new_entry}.")
        code = 3
    incomplete = [side for side, data in (("before", before), ("after", after)) if data.get("incomplete")]
    if incomplete:
        print(f"NOTE: incomplete results in {' and '.join(incomplete)}.")
        code = 3
    old = before["runs"] if before.get("version") == 3 else [before]
    new = after["runs"] if after.get("version") == 3 else [after]
    if len(old) == len(new) == 1:
        return compare_profiles(old[0], new[0]) or code
    left, right = ({p.get("profile", p.get("chat_mode", "auto")): p for p in profiles}
                   for profiles in (old, new))
    empty = {"summary": {"tasks": []}}
    codes = [code]
    for name in dict.fromkeys([*left, *right]):
        print(f"Profile {name}")
        codes.append(compare_profiles(left.get(name, empty), right.get(name, empty)))
    return 1 if 1 in codes else max(codes)


def compare_files(args, redactor):
    before = load_result(result_path(args.before, args.out), redactor)
    after = load_result(result_path(args.after, args.out), redactor)
    return compare(before, after)
