"""Exercise protocol v1 through real UTF-8 pipes, with a scripted model and TCP fake."""
import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from tests.fake_model import text_turn, tool_turn
from tests.fake_model import FAKE_KEY
from tests.test_command_line import writes
from tests.test_lean import BRIEF, PARAMS, run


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


async def initialize(peer, mode, profile="lean", name="Desk App"):
    hello = (await peer.request("initialize", clientInfo={"name": name, "version": "1"}))["result"]
    assert hello["protocolVersion"] == 1 and hello["serverInfo"]["name"] == "revit-harness"
    assert hello["approvals"] == mode and hello["profile"] == profile
    return (await peer.request("thread/start"))["result"]["threadId"]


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
