"""Exercise protocol v1 through real UTF-8 pipes, with a scripted model and TCP fake."""
import asyncio
import json
import os
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import model_handler
from tests.fake_model import FAKE_KEY
from tests.test_command_line import writes
from tests.test_lean import ASK, BRIEF, PARAMS, run


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Peer:
    def __init__(self, process):
        self.p = process
        self.seq = 0
        self.events = []

    async def send(self, method, **params):
        self.seq += 1
        request = {"jsonrpc": "2.0", "id": self.seq, "method": method, "params": params}
        self.p.stdin.write(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
        self.p.stdin.flush()
        return self.seq

    async def read(self):
        line = await asyncio.wait_for(asyncio.to_thread(self.p.stdout.readline), 10)
        assert line and FAKE_KEY.encode() not in line
        text = line.decode("utf-8")
        assert len(text.splitlines()) == 1
        frame = json.loads(text)
        assert frame["jsonrpc"] == "2.0"
        return frame

    async def request(self, method, **params):
        return await self.response(await self.send(method, **params))

    async def response(self, ident):
        self.events = []
        while "method" in (frame := await self.read()):
            self.events.append(frame)
        assert frame["id"] == ident
        if self.events:
            *events, completed = self.events
            assert completed["method"] == "turn/completed"
            ids = completed["params"]
            for item in events:
                assert item["method"] == "event"
                assert set(item["params"]) == {"threadId", "turnId", "event", "data"}
                assert all(item["params"][k] == ids[k] for k in ("threadId", "turnId"))
            if "result" in frame:
                assert ids["outcome"] == frame["result"]
        return frame


@pytest.fixture
def pipe(tmp_path, revit):
    # The child imports the same model fake as in-process tests. The last request can be interrupted.
    (tmp_path / "sitecustomize.py").write_text(
        "import asyncio, httpx, json, os\n"
        "from itertools import count\n"
        "from pathlib import Path\n"
        "from tests.fake_model import FakeModel\n"
        "fake = FakeModel(json.loads(os.environ['FAKE_TURNS']))\n"
        "held = count(1)\n"
        "async def reply(req):\n"
        "    message = json.loads(req.content)['messages'][-1]['content']\n"
        "    if 'hold-for-interrupt' in message:\n"
        "        index = next(held)\n"
        "        Path(f'model-waiting-{index}').touch()\n"
        "        try:\n"
        "            await asyncio.Event().wait()\n"
        "        except asyncio.CancelledError:\n"
        "            if not os.environ['FAKE_SWALLOW_CANCEL']:\n"
        "                raise\n"
        "            Path(f'model-cancelled-{index}').touch()\n"
        "            await asyncio.Event().wait()\n"
        "    return fake.transport.handle_request(req)\n"
        "client = httpx.AsyncClient\n"
        "httpx.AsyncClient = lambda *a, **kw: client(*a, transport=httpx.MockTransport(reply), **kw)\n",
        encoding="utf-8")
    root = Path(__file__).resolve().parents[1]

    @asynccontextmanager
    async def start(turns, *options, profile="lean", swallow_cancel=False):
        env = {**os.environ, "LLM_API_KEY": FAKE_KEY, "LLM_MODEL": "fake", "LLM_BASE_URL": "https://fake.example/v1",
               "FAKE_TURNS": json.dumps(turns),
               "FAKE_SWALLOW_CANCEL": "1" if swallow_cancel else "",
               "PYTHONPATH": os.pathsep.join((str(tmp_path), str(root)))}
        cmd = Path(sys.executable).with_name("revit-harness" + (".exe" if os.name == "nt" else ""))
        proc = subprocess.Popen([str(cmd), "app-server", "--profile", profile, *options],
                                env=env, cwd=tmp_path, bufsize=0, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            peer = Peer(proc)
            yield peer
            if proc.poll() is None:
                assert (await peer.request("shutdown"))["result"] == {}
            out, err = proc.communicate(timeout=10)
            assert proc.returncode == 0 and not out and FAKE_KEY.encode() not in err
        finally:
            if proc.returncode is None:
                proc.kill()
                proc.communicate(timeout=10)
    return start


async def wait_for_model(tmp_path, count=1):
    async with asyncio.timeout(10):
        while not (tmp_path / f"model-waiting-{count}").exists():
            await asyncio.sleep(0.01)


async def initialize(peer, mode, profile="lean", name="Desk App"):
    hello = (await peer.request("initialize", clientInfo={"name": name, "version": "1"}))["result"]
    assert hello["protocolVersion"] == 1 and hello["serverInfo"]["name"] == "revit-harness"
    assert hello["approvals"] == mode and hello["profile"] == profile
    return (await peer.request("thread/start"))["result"]["threadId"]


@pytest.mark.anyio
@pytest.mark.parametrize("success", [True, False], ids=["executed", "revit-error"])
async def test_person_form_card_and_exactly_once_write(pipe, revit, success):
    original = revit.handler

    def fail_write(request):
        if "Wall.Create(document" in request.get("params", {}).get("code", ""):
            return revit.code_result(request["id"], None, success=False, error="Wall creation failed")
        return original(request)

    if not success:
        revit.handler = fail_write
    async with pipe([tool_turn(ASK), tool_turn(run())], "--approvals", "person") as peer:
        sid = await initialize(peer, "person")
        form = (await peer.request("turn/start", threadId=sid, text=BRIEF))["result"]
        assert form["state"] == "form"
        status = (await peer.request("thread/status", threadId=sid))["result"]
        assert status["form"] == form["form"]
        card = (await peer.request("turn/answer", threadId=sid, replies=["L1"]))["result"]
        assert card["state"] == "card" and not writes(revit)
        done = (await peer.request("approval/respond", threadId=sid, decision="approve"))["result"]
        assert done["state"] == "answered" and done["execution"]["success"] is success
        if not success:
            assert done["code"] == "execution_failed"
        receipt, = [e["params"]["data"] for e in peer.events if e["params"].get("event") == "execution"]
        assert receipt == done["execution"]
        assert "card" not in (await peer.request("thread/status", threadId=sid))["result"]
        repeat = await peer.request("approval/respond", threadId=sid, decision="approve")
        assert repeat["error"]["data"]["code"] == "not_ready"
        row, = Ledger().recent()
        assert row["confirmed_by"] == "designer:app:desk-app" and len(writes(revit)) == 1


@pytest.mark.anyio
async def test_decision_matches_displayed_card(pipe, revit):
    second = run({**PARAMS, "end_x": 7000})
    async with pipe([tool_turn(run()), tool_turn(second)], "--approvals", "person") as peer:
        sid = await initialize(peer, "person")
        ids = []
        for text in (BRIEF, "Make that wall 7000 mm long."):
            reply = await peer.request("turn/start", threadId=sid, text=text)
            card = reply["result"]["card"]
            shown, = [e["params"]["data"] for e in peer.events if e["params"].get("event") == "spec"]
            assert shown["card_id"] == card["card_id"]
            ids.append(shown["card_id"])
        first, latest = ids
        assert first != latest
        for decision in ("decline", "approve"):
            stale = await peer.request("approval/respond", threadId=sid, decision=decision, cardId=first)
            assert stale["error"]["data"]["code"] == "card_changed"
            assert peer.events[-1]["params"]["outcome"]["code"] == "card_changed"
            assert (await peer.request("thread/status", threadId=sid))["result"]["card"]["card_id"] == latest
            assert not writes(revit)
        ok = await peer.request("approval/respond", threadId=sid, decision="approve", cardId=latest)
        assert ok["result"]["execution"]["success"] and len(writes(revit)) == 1


@pytest.mark.anyio
async def test_initialize_once_preserves_redacted_approval_owner(pipe, revit):
    async with pipe([tool_turn(run())], "--approvals", "person") as peer:
        sid = await initialize(peer, "person", name="Desk " + FAKE_KEY)
        again = await peer.request("initialize", clientInfo={"name": "Replacement", "version": "2"})
        assert again["error"]["data"]["code"] == "already_initialized"
        card = (await peer.request("turn/start", threadId=sid, text=BRIEF))["result"]
        assert card["card"]["confirm"]["allowed"]
        done = await peer.request("approval/respond", threadId=sid, decision="approve")
        assert done["result"]["execution"]["success"] and len(writes(revit)) == 1
        row, = Ledger().recent()
        assert row["confirmed_by"] == "designer:app:desk--redacted-"


@pytest.mark.anyio
async def test_default_none_and_read_query(pipe, revit):
    reply = "L1 and L2 \u5899"
    async with pipe([tool_turn(run({}, "query_levels")), text_turn(reply), tool_turn(run())]) as peer:
        sid = await initialize(peer, "none")
        off = await peer.request("approval/respond", threadId=sid, decision="approve")
        assert off["error"]["data"]["code"] == "approvals_off"
        answer = await peer.request("turn/start", threadId=sid, text="Which levels?")
        assert answer["result"]["text"] == reply
        assert any(e["params"].get("event") == "tool" for e in peer.events)
        assert (await peer.request("turn/start", threadId=sid, text=BRIEF))["result"]["state"] == "card"
        for extra in ({"approvals": "person"}, {"confirmed_by": "designer:cli"}):
            forged = await peer.request("approval/respond", threadId=sid, decision="approve", **extra)
            assert forged["error"]["code"] == -32602
        refused = await peer.request("approval/respond", threadId=sid, decision="approve")
        assert refused["error"]["code"] == -32000 and refused["error"]["data"]["code"] == "approvals_off"
        assert (await peer.request("thread/status", threadId=sid))["result"]["state"] == "card"
        ledger_before_decline = Ledger().recent()
        declined = (await peer.request("approval/respond", threadId=sid, decision="decline"))["result"]
        assert declined["state"] == "answered" and "card" not in declined
        assert "card" not in (await peer.request("thread/status", threadId=sid))["result"]
        assert not writes(revit) and Ledger().recent() == ledger_before_decline


@pytest.mark.anyio
async def test_json_rpc_normalizes_negative_zero_in_events_and_replies(pipe, revit):
    payload = {"values": [-0.0], "text": '{"x": -0.0}'}
    revit.handler = model_handler(walls_after=1, result=payload)
    async with pipe([]) as peer:
        await initialize(peer, "none")
        reply = await peer.request("call", tool="count_by_level", params={"category": "OST_Walls"})
        receipt, = [e["params"]["data"] for e in peer.events if e["params"].get("event") == "execution"]
        completed = peer.events[-1]["params"]["outcome"]
        for execution in (receipt, completed["execution"], reply["result"]["execution"]):
            assert json.dumps(execution["result"]["values"]) == "[0.0]"
            assert execution["result"]["text"] == payload["text"]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["none", "person"])
async def test_structured_calls(pipe, revit, mode, monkeypatch):
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_wall")
    async with pipe([], "--approvals", mode, "--client-name", "OWNER_" + "X" * 40) as peer:
        await initialize(peer, mode)
        preview = await peer.request("call", tool="create_wall", params=PARAMS, dryRun=True)
        assert preview["result"]["state"] == "card" and not writes(revit)
        reply = await peer.request("call", tool="query_levels", params={})
        assert reply["result"]["execution"]["success"] and not writes(revit)
        reply = await peer.request("call", tool="create_wall", params=PARAMS)
        if mode == "none":
            assert reply["error"]["data"]["code"] == "approvals_off" and not writes(revit)
        else:
            assert reply["result"]["execution"]["success"] and len(writes(revit)) == 1
            assert Ledger().recent()[0]["confirmed_by"] == "designer:app:owner_" + "x" * 26


@pytest.mark.anyio
async def test_stream_redacts_split_tokens(pipe, monkeypatch):
    key = "fake-bridge-token"
    monkeypatch.setenv("REVIT_BRIDGE_TOKEN", key)
    async with pipe([text_turn("[" + key + "] fake-")]) as peer:
        sid = await initialize(peer, "none")
        reply = await peer.request("turn/start", threadId=sid, text="Which levels?")
        tokens = [e["params"]["data"] for e in peer.events if e["params"].get("event") == "token"]
        assert "".join(tokens) == reply["result"]["text"] == "[[redacted]] fake-"


@pytest.mark.anyio
async def test_thread_selects_owner_profile(pipe, tmp_path):
    config = tmp_path / "owner.yml"
    config.write_text("profiles: {brief: {base: lean}}", encoding="ascii")
    async with pipe([text_turn("Hello.")], "--harness", str(config)) as peer:
        await initialize(peer, "none")
        for profile in ("missing", {"base": "lean"}):
            assert (await peer.request("thread/start", profile=profile))["error"]["code"] == -32602
        sid = (await peer.request("thread/start", profile="brief"))["result"]["threadId"]
        reply = await peer.request("turn/start", threadId=sid, text="Hello")
        assert reply["result"]["text"] == "Hello."
        stages = [e["params"]["data"] for e in peer.events if e["params"].get("event") == "stage"]
        assert stages[0]["mode"] == "brief"


@pytest.mark.anyio
async def test_request_line_limit_and_recovery(pipe):
    async with pipe([]) as peer:
        sid = await initialize(peer, "none")
        status = json.dumps({"jsonrpc": "2.0", "method": "thread/status", "id": 30,
                             "params": {"threadId": sid}}).encode()
        limit = 32 * 1024 * 1024
        peer.p.stdin.write(status.ljust(limit) + b"\r\n")
        assert (await peer.response(30))["result"]["state"] == "answered"
        for excess in (1, 100_000):
            peer.p.stdin.write(status.ljust(limit + excess) + b"\n")
            error = await peer.read()
            assert error["id"] is None and error["error"]["code"] == -32600
            assert "32 MiB" in error["error"]["message"]
            assert (await peer.request("thread/status", threadId=sid))["result"]["state"] == "answered"


@pytest.mark.anyio
async def test_invalid_lines_and_live_interrupt(pipe):
    async with pipe([text_turn("Recovered.")]) as peer:
        peer.p.stdin.write(b"{garbage}\n")
        assert (await peer.read())["error"]["code"] == -32700
        assert (await peer.request("typo"))["error"]["code"] == -32601
        sid = await initialize(peer, "none")
        for params in ({"endpoint": "https://fake.example"}, {"api_key": FAKE_KEY}, {"threadId": 5}):
            assert (await peer.request("thread/status", **params))["error"]["code"] == -32602
        turn = await peer.send("turn/start", threadId=sid, text="hold-for-interrupt")
        while (await peer.read()).get("params", {}).get("event") != "stage":
            pass
        interrupt = await peer.send("turn/interrupt", threadId=sid)
        responses, completed = {}, []
        while len(responses) < 2:
            frame = await peer.read()
            if "id" in frame:
                responses[frame["id"]] = frame
            elif frame["method"] == "turn/completed":
                completed.append(frame["params"]["outcome"])
        assert responses[interrupt]["result"] == {"interrupted": True}
        assert completed == [responses[turn]["result"]] and completed[0]["code"] == "turn_interrupted"
        assert (await peer.request("turn/interrupt", threadId=sid))["result"] == {"interrupted": False}
        assert (await peer.request("thread/status", threadId=sid))["result"]["state"] == "answered"
        assert (await peer.request("turn/start", threadId=sid, text="Again?"))["result"]["text"] == "Recovered."


@pytest.mark.anyio
@pytest.mark.parametrize("swallow_once", [False, True], ids=["after-stage", "lost-cancel"])
async def test_shutdown_interrupts_running_turns(pipe, tmp_path, swallow_once):
    async with pipe([], swallow_cancel=swallow_once) as peer:
        first = await initialize(peer, "none")
        second = (await peer.request("thread/start"))["result"]["threadId"]
        turns = {}
        for sid in (first, second):
            ident = await peer.send("turn/start", threadId=sid, text="hold-for-interrupt")
            turns[ident] = sid
            while (await peer.read()).get("params", {}).get("event") != "stage":
                pass
        if swallow_once:
            await wait_for_model(tmp_path, 2)

        shutdown = await peer.send("shutdown")
        completed, responses = {}, {}
        while (frame := await peer.read()).get("id") != shutdown:
            if frame.get("method") == "turn/completed":
                params = frame["params"]
                assert params["threadId"] not in completed
                completed[params["threadId"]] = params["outcome"]
            elif "id" in frame:
                sid = turns[frame["id"]]
                assert frame["result"] == completed[sid] and sid not in responses
                responses[sid] = frame["result"]["code"]
        assert frame["result"] == {}
        assert responses == {first: "turn_interrupted", second: "turn_interrupted"}
        if swallow_once:
            assert all((tmp_path / f"model-cancelled-{i}").exists() for i in (1, 2))
        assert await asyncio.to_thread(peer.p.wait, 10) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("passed", [True, False], ids=["validated", "validation-failed"])
async def test_interrupt_and_shutdown_during_write(pipe, revit, tmp_path, monkeypatch, passed):
    received, release = threading.Event(), threading.Event()
    handler = model_handler(walls_after=2 if passed else 1)

    def hold_write(request):
        if "Wall.Create(document" in request.get("params", {}).get("code", ""):
            received.set()
            assert release.wait(15)
        return handler(request)

    revit.handler = hold_write
    monkeypatch.setenv("REVIT_BRIDGE_TIMEOUT", "20")
    async with pipe([tool_turn(run())], "--approvals", "person") as peer:
        sid = await initialize(peer, "person")
        card = await peer.request("turn/start", threadId=sid, text=BRIEF)
        assert card["result"]["state"] == "card"
        second = (await peer.request("thread/start"))["result"]["threadId"]
        blocked = await peer.send("turn/start", threadId=second, text="hold-for-interrupt")
        assert (await peer.read())["params"]["event"] == "stage"
        await wait_for_model(tmp_path)

        approval = await peer.send("approval/respond", threadId=sid, decision="approve")
        try:
            assert await asyncio.to_thread(received.wait, 10)
            assert (await peer.request("turn/interrupt", threadId=sid))["result"] == {"interrupted": False}
            shutdown = await peer.send("shutdown")
            assert (await peer.response(blocked))["result"]["code"] == "turn_interrupted"
        finally:
            release.set()

        outcome = (await peer.response(approval))["result"]
        receipt, = [e["params"]["data"] for e in peer.events if e["params"].get("event") == "execution"]
        assert receipt["success"] is passed and receipt["validation"]["passed"] is passed
        assert outcome["execution"] == receipt
        report = "".join(e["params"]["data"] for e in peer.events if e["params"].get("event") == "token")
        summary = "create_wall: passed" if passed else "create_wall: failed"
        assert outcome["text"] == report and summary in report
        assert (await peer.response(shutdown))["result"] == {}
        assert await asyncio.to_thread(peer.p.wait, 10) == 0
        row, = Ledger().recent()
        assert len(writes(revit)) == 1 and row["id"] == receipt["evidence_id"]
