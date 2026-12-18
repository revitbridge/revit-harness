"""Check counts before commit and summarize the rows returned by TryEach."""
from collections import Counter

from revit_harness.read_client import StampedClient


CONFIRM_AFTER_COMMIT = False


def is_loop(value):
    if not isinstance(value, dict):
        return False
    ids, failed = value.get("created"), value.get("failed")
    if not isinstance(ids, list) or not isinstance(failed, list):
        return False
    size = len(ids) + len(failed)
    return (all(type(i) is int and 0 < i < 2**63 for i in ids)
            and all(isinstance(f, dict) and type(f.get("index")) is int and 0 <= f["index"] < size
                    and isinstance(f.get("row"), str) and isinstance(f.get("error"), str)
                    and f.get("check") in ("exception", "not_created") for f in failed)
            and len({f["index"] for f in failed}) == len(failed))


def guarded_loop(code, queries, configs, before):
    """Only the harness supplies the validator queries and integer bounds.

    The bridge owns the outer transaction. A nested scope lets us return the actual
    deltas on rollback without rerunning the caller or trying to undo a committed edit.
    """
    lines = ["object HarnessMakeRows() {", code, "}"]
    for i, query in enumerate(queries):
        lines.extend([f"int HarnessLoopCount{i}() {{", query, "}"])
    counts = ", ".join(f"HarnessLoopCount{i}()" for i in range(len(queries)))
    expected = ", ".join(str(c["expected"]) for c in configs)
    baseline = ", ".join(str(int(b["count"])) for b in before)
    lines += [f"var harnessExpected = new int[] {{ {expected} }};",
              f"var harnessBefore = new int[] {{ {baseline} }};",
              """using (var harnessLoop = new SubTransaction(document))
{
    if (harnessLoop.Start() != TransactionStatus.Started)
        throw new InvalidOperationException("Cannot start the loop.");
    var harnessValue = HarnessMakeRows();
    if (harnessValue is Dictionary<string, object> harnessResult &&
        harnessResult.TryGetValue("created", out var harnessIds) && harnessIds is List<long> &&
        harnessResult.TryGetValue("failed", out var harnessFailed) &&
        harnessFailed is List<Dictionary<string, object>> harnessRows)
    {""",
              f"        var harnessCounts = new int[] {{ {counts} }};",
              """        bool undo = false;
        for (int i = 0; i < harnessExpected.Length; i++)
        {
            long gap = (long)harnessExpected[i] - (harnessCounts[i] - harnessBefore[i]);
            if (gap < 0 || gap > harnessRows.Count) undo = true;
        }
        if (undo ? harnessLoop.RollBack() != TransactionStatus.RolledBack
                 : harnessLoop.Commit() != TransactionStatus.Committed)
            throw new InvalidOperationException("Cannot finish the loop.");
        return new { HarnessLoopCounts = harnessCounts, RolledBack = undo, Value = harnessValue };
    }
    if (harnessLoop.Commit() != TransactionStatus.Committed)
        throw new InvalidOperationException("Cannot commit the write.");
    // Caller data, including any identically named properties, stays inside Value.
    return new { HarnessLoopCounts = (int[])null, RolledBack = false, Value = harnessValue };
}"""]
    return "\n".join(lines)


async def surviving_hosts(client, document, ids):
    if not ids:
        return {}
    code = "var harnessCreated = new long[] { " + ", ".join(map(str, ids)) + """ };
return harnessCreated.Select(id => document.GetElement(new ElementId(id)))
    .Where(e => e != null)
    .Select(e => new { id = e.Id.Value, host = (e as FamilyInstance)?.Host?.Id.Value }).ToList();"""
    reader = client if isinstance(client, StampedClient) else StampedClient(client, expected=document)
    try:
        reply = await reader.send_code(code)
    except Exception:
        return None  # The write has committed. An unavailable observation proves no losses.
    if not reply.success or not isinstance(reply.result, list):
        return None
    live, wanted = {}, set(ids)
    for row in reply.result:
        if (not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] not in wanted
                or row["id"] in live or row.get("host") is not None and type(row["host"]) is not int):
            return None
        live[row["id"]] = row.get("host")
    return live


def _hosted(value):
    hosted = value.get("hosted")
    for item in hosted if isinstance(hosted, list) else ():
        if (isinstance(item, dict) and type(item.get("id")) is int and type(item.get("host")) is int
                and isinstance(item.get("hosting"), str)):
            yield item


async def confirm_loop(client, document, value):
    ids, failed = value["created"], value["failed"]
    size = len(ids) + len(failed)
    fields = dict(rows=size, failed=failed)
    if CONFIRM_AFTER_COMMIT:
        await _confirm_created(client, document, value, fields)
    else:
        fields["hosted"] = dict(Counter(item["hosting"] for item in _hosted(value)))
    if failed:
        fields["partial"] = True
    return fields


async def _confirm_created(client, document, value, fields):
    ids, failed, size = value["created"], fields["failed"], fields["rows"]
    live = await surviving_hosts(client, document, ids)
    if live is None:
        fields["created_unverified"] = True
    else:
        skipped = {f["index"] for f in failed}
        positions = dict(zip(ids, (i for i in range(size) if i not in skipped)))
        value["created"] = [i for i in ids if i in live]
        for index, ident in enumerate(ids):
            if ident not in live:
                failed.append(dict(index=index, row="", error=f"Element {ident} disappeared at commit.",
                                   check="gone_after_commit"))
        confirmed = Counter()
        for item in _hosted(value):
            if item["id"] not in live:
                continue
            ident = item["id"]
            if live[ident] == item["host"]:
                confirmed[item["hosting"]] += 1
            else:
                error = f"Element {ident} expected host {item['host']}, found {live[ident]}."
                fields.setdefault("host_changed", []).append(dict(index=positions[ident], row="", error=error,
                                                                  check="host_changed", element_id=ident))
        fields["hosted"] = dict(confirmed)
