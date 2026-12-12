"""JSON-RPC 2.0 over newline-delimited UTF-8 on standard I/O."""
import asyncio
import json
import warnings
from contextlib import aclosing
from typing import Literal
from uuid import uuid4

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from revit_harness import __version__, cli
from revit_harness.cards import line_json
from revit_harness.config_file import ConfigError
from revit_harness.console import Output
from revit_harness.context import RawContext, context_error
from revit_harness.driver import raise_for_status
from revit_harness.errors import ApiError
from revit_harness.service import Approvals, Service
from revit_harness.trace import Redactor


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)


class ClientInfo(Params):
    name: str = Field(min_length=1)
    version: str


class Initialize(Params):
    client_info: ClientInfo = Field(alias="clientInfo")


class StartThread(Params):
    profile: str | None = None
    language: Literal["en", "zh"] | None = None
    entry: Literal["terminal", "mcp", "neutral"] | None = None


class Thread(Params):
    thread_id: str = Field(alias="threadId", min_length=1)


class StartTurn(Thread):
    text: str
    context: RawContext = Field(default_factory=list)
    answers: dict | None = None


class Answer(Thread):
    replies: list[str] = Field(validation_alias=AliasChoices("replies", "answers"))


class Respond(Thread):
    decision: Literal["approve", "decline"]
    expected: str | None = Field(None, alias="cardId")


class Call(Params):
    tool: str
    params: dict
    task: str | None = None
    dry_run: bool = Field(False, alias="dryRun")


METHODS = {"initialize": Initialize, "thread/start": StartThread, "turn/start": StartTurn,
           "turn/answer": Answer, "approval/respond": Respond, "call": Call, "thread/status": Thread,
           "turn/interrupt": Thread, "shutdown": Params}
STREAMS = {"turn/start": "turn_start", "turn/answer": "turn_answer", "approval/respond": "approval_respond",
           "call": "call"}


def invalid_number(value):
    raise ValueError("Invalid JSON number")


MAX_REQUEST_BYTES = 32 * 1024 * 1024


def read_request_line(reader):
    """Return None for an oversized frame, consuming through its newline or EOF."""
    raw = reader.readline(MAX_REQUEST_BYTES + 2)  # allow a CRLF after the payload
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    ending = 2 if data.endswith(b"\r\n") else int(data.endswith(b"\n"))
    if len(data) - ending <= MAX_REQUEST_BYTES:
        return data
    newline = "\n" if isinstance(raw, str) else b"\n"
    while raw and not raw.endswith(newline):
        raw = reader.readline(64 * 1024)
    return None


class AppServer:
    def __init__(self, harness, approvals, client_name, redactor, write, diagnostic):
        self.harness = harness
        self.mode = approvals
        self.client_name = client_name
        self.redactor = redactor
        self.write = write
        self.diagnostic = diagnostic
        self.service = None
        self.running = set()

    def send(self, **message):
        self.write(line_json({"jsonrpc": "2.0", **message}, allow_nan=False, normalize_zeros=True))

    def error(self, request_id, code, message, data=None):
        error = {"code": code, "message": self.redactor.clean(message)}
        if data is not None:
            error["data"] = self.redactor.clean(data)
        self.send(id=request_id, error=error)

    async def turn(self, stream):
        turn_id = uuid4().hex
        tokens = []

        def notify(name, data):
            self.send(method="event", params={**ids, "event": name, "data": data})

        async with aclosing(stream):
            async for frame in stream:
                ids = {"threadId": frame["thread_id"], "turnId": turn_id}
                name, data = frame["event"], frame["data"]
                if name == "token":
                    tokens.append(data)
                for part in self.redactor.flush_tokens(tokens, final=name != "token"):
                    notify("token", part)
                if name == "token":
                    continue
                data = self.redactor.clean(data)
                if name == "turn_completed":
                    self.send(method="turn/completed", params={**ids, "outcome": data})
                    raise_for_status(data)
                    if reason := data.get("refusal"):
                        raise ApiError(403, reason, f"Confirmation refused ({reason}).")
                    return data
                notify(name, data)

    async def dispatch(self, method, args):
        if method == "initialize":
            if self.service is not None:
                raise ApiError(409, "already_initialized")
            approvals = Approvals.app(self.mode, self.redactor.clean(self.client_name or args.client_info.name))
            self.service = Service(self.harness, approvals)
            return {"serverInfo": {"name": "revit-harness", "version": __version__},
                    "protocolVersion": 1, "profile": self.harness.profile.name, "approvals": self.mode}
        if self.service is None:
            raise ApiError(409, "not_initialized")
        params = args.model_dump()
        if method == "thread/start":
            thread = await self.service.thread_start(**params)
            return {"threadId": thread["thread_id"]}
        if method == "thread/status":
            return self.redactor.clean(await self.service.thread_status(**params))
        if method == "turn/interrupt":
            return await self.service.turn_interrupt(**params)
        if method == "shutdown":
            if self.running:
                self.service.cancel_all_turns()
                # Join the request handlers so their receipts and replies precede the shutdown reply.
                await asyncio.gather(*self.running)
            return {}
        stream = getattr(self.service, STREAMS[method])(**params)
        return await self.turn(stream)

    async def handle(self, request_id, method, args, notification):
        try:
            result = await self.dispatch(method, args)
            if not notification:
                self.send(id=request_id, result=result)
            return method == "shutdown"
        except ApiError as exc:
            code = exc.payload["error"]
            invalid = code in ("invalid_args", "invalid_message", "invalid_answers", "invalid_arguments", "unknown_profile")
            if not notification:
                self.error(request_id, -32602 if invalid else -32000, str(exc), {"code": code})
        except Exception as exc:
            self.diagnostic(f"{type(exc).__name__}: {exc}")
            if not notification:
                self.error(request_id, -32603, "Internal error")
        return False

    async def line(self, raw):
        try:
            request = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw, parse_constant=invalid_number)
        except (ValueError, RecursionError):
            self.error(None, -32700, "Parse error")
            return False
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or type(request.get("id")) not in (int, str, type(None))):
            self.error(None, -32600, "Invalid request")
            return False
        method, request_id = request["method"], request.get("id")
        notification = "id" not in request
        if method not in METHODS:
            if not notification:
                self.error(request_id, -32601, "Method not found")
            return False
        try:
            args = METHODS[method].model_validate(request.get("params", {}))
        except ValidationError as exc:
            if not notification:
                detail = context_error(exc, "Invalid params") if method == "turn/start" else "Invalid params"
                self.error(request_id, -32602, detail)
            return False
        action = self.handle(request_id, method, args, notification)
        if method in STREAMS:
            task = asyncio.create_task(action)
            self.running.add(task)
            task.add_done_callback(self.running.discard)
            # Register the turn before accepting a pipelined interrupt or second turn.
            await asyncio.sleep(0)
            return False
        return await action


async def serve(options, reader):
    out = Output(options, Redactor()).background()
    try:
        return await _serve(options, reader, out)
    finally:
        out.flush()


async def _serve(options, reader, out):
    harness = None
    try:
        with warnings.catch_warnings(), out.logs(""):
            def warning(message, category, filename, lineno, file=None, line=None):
                out.diagnostic(f"{category.__name__}: {message}")
            warnings.showwarning = warning
            harness, redactor, _ = cli.build(cli.BuildOptions.from_cli(options), output=out)
            server = AppServer(harness, options.approvals, options.client_name, redactor,
                               lambda line: print(line, flush=True), out.diagnostic)
            while True:
                raw = await asyncio.to_thread(read_request_line, reader)
                if raw is None:
                    server.error(None, -32600, "Request line exceeds 32 MiB.")
                elif not raw or await server.line(raw):
                    break
            if server.running:
                await asyncio.gather(*server.running)
    except (ConfigError, OSError, ValueError) as exc:
        out.diagnostic(str(exc))
        return 2
    finally:
        if harness is not None:
            await harness.ports.revit.disconnect()
    return 0
