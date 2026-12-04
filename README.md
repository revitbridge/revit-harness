# revit-harness

A standalone Python harness for multi-role Revit work. Version 0.1.0 lets you
inspect role routing, validate model settings and compare harness profiles from
the command line. It includes the role hand-offs and an HTTP client for
OpenAI-compatible Chat Completions and Responses APIs. The CLI commands run
offline. Task execution and the MCP server are planned for later releases.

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
