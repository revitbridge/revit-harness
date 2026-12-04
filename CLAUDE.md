# revit-harness

## Build and test

```sh
uv sync
uv run pytest -q
uv build
uv run revit-harness --version
uv run revit-harness check --models models.example.yml --harness harness.example.yml
```

## Layout

- Keep model-facing handlers in `tools.py` and `direct_reads.py`. Bind their
  dependencies with `ports.use(Ports(...))`. `local.py` supplies the TCP
  adapter and `packs.py` adapts package lookups and result shapes.
- `session.py` owns conversation state. `selection.py` tracks selection
  provenance for a Revit device. Handler tests use the TCP fake in `tests/fake_revit.py`.

## Hard constraints

- Keep FastAPI and Starlette out of core modules. Keep the CLI usable without a web host.
- Use httpx for OpenAI-compatible HTTP. Do not use a vendor LLM SDK.
- Access Revit only through the published `revit_bridge` package.
- Read API keys only from the environment. Never put a key in a file, log, event or trace.
- Use ASCII typographic symbols in code. Preserve functional Chinese literals.
- The only Markdown files are README.md, CHANGELOG.md and CLAUDE.md.
