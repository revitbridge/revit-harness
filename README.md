# revit-harness

A standalone Python harness for multi-role Revit work. Version 0.1.0 lets you
inspect role routing, validate model settings and compare harness profiles from
the command line. It includes the role hand-offs and an HTTP client for
OpenAI-compatible Chat Completions and Responses APIs. The CLI commands run
offline. Python callers can also run a conversation and confirm a proposed
operation against a local Revit add-in.

## Install and inspect

From a checkout with Python 3.11 or later and uv installed, run:

```sh
uv sync
uv run revit-harness --version
uv run revit-harness check --models models.example.yml --harness harness.example.yml
uv run revit-harness profiles --harness harness.example.yml
```

Add `--json` to `check` or `profiles` for machine-readable output. Configuration
errors exit with status 2. A valid mapping with an unset key reports `missing`.

## Configuration

Copy `models.example.yml` to `models.yml` in the current directory to give roles
their own endpoints, model IDs and provider options. Only the planner mapping is
required. Analyst and supervisor default to its entry. Reviewer, looker and
optimizer inherit planner, and scout inherits analyst. With no file, set
`LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY` for one shared target.
Both `base_url` and `LLM_BASE_URL` require HTTPS unless the host is loopback
or you explicitly allow HTTP with `LLM_ALLOW_HTTP=1` or `check --allow-http`.

API keys come only from environment variables. Each file entry's `api_key_env`
holds the **name** of its variable. Resolution reads its value on each call.
The HTTP client's `stream_completion(..., title="my-app")` overrides the
default `X-Title` of `revit-harness` for either API.

Copy `harness.example.yml` to `harness.yml` to add named profiles to the three
built-ins. `single` uses one loop. `roles` enables planner and supervisor.
`roles_analyst` also enables analyst. A profile can enable additional roles,
select entries for escalation, and set call and time budgets. Use
`--harness FILE` or `--models FILE` to inspect a different configuration.

## Use from Python

Reuse one harness across turns. `session()` creates a conversation and
`session(existing_id)` retrieves it from that harness's in-memory store.

```python
import asyncio
from pathlib import Path
from revit_harness.engine import Harness
from revit_harness.local import LocalRevit
from revit_harness.models import load_models
from revit_harness.ports import FileModels, Ports

async def main():
    models = FileModels(load_models(Path("models.yml")))
    harness = Harness(Ports(revit=LocalRevit(), models=models))
    session = harness.session()
    async with harness.bound():
        async for event in harness.message(session, "Which levels are in this model?"):
            print(event.name, event.data)
asyncio.run(main())
```

`await harness.collect(harness.message, session, text)` binds the ports and
returns the events as a list. Pass `answers`, `language`, or `run_label` as
keywords. After the designer approves a ready card, call
`await harness.collect(harness.confirm, session)` to execute it and receive the
report. Confirmation accepts `confirmed_by` (default `"designer"`), `step_id`,
and `run_label`. Use `await harness.decline(session)` to dismiss the card.
A stop reply also clears the pending card. Before a turn starts, callers can
receive an `ApiError` for a busy session (409), invalid input (422), or an
unreachable Revit add-in on confirm (503), while a missing or failing model
produces an `error` event in the stream. When stopping a stream early, use
`contextlib.aclosing` to release the session immediately.

## Local tool handlers

Python callers can invoke a model-facing tool directly. For example, this
lists the local capability packs using the installed `revit_bridge` package.
Reuse the same `LocalRevit` across sessions that drive the same add-in.

```python
from revit_harness import ports, tools
from revit_harness.local import LocalRevit
from revit_harness.session import Session

async def list_local_tools(revit: LocalRevit):
    with ports.use(ports.Ports(revit=revit)):
        outcome = await tools.call_tool("list_tools", {}, Session("example"))
    return outcome.result
```
