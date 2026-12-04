import ast
import json
import subprocess
import sys
from pathlib import Path

import revit_harness


FORBIDDEN = {
    "backend", "fastapi", "starlette", "uvicorn", "sse_starlette", "win32api", "pywintypes",
    "mcp", "openai", "anthropic", "google.generativeai", "mistralai", "cohere",
}


def is_forbidden(name):
    return any(name == module or name.startswith(module + ".") for module in FORBIDDEN)


def test_every_module_imports_without_the_web_stack_or_host():
    script = """
import importlib
import json
import pkgutil
import sys
import revit_harness

for module in pkgutil.walk_packages(revit_harness.__path__, "revit_harness."):
    if module.name != "revit_harness.mcp_server":
        importlib.import_module(module.name)
print(json.dumps(list(sys.modules)))
"""
    result = subprocess.run([sys.executable, "-I", "-c", script], check=True, capture_output=True, text=True)
    assert not [name for name in json.loads(result.stdout) if is_forbidden(name)]


def forbidden_imports(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names = [f"{node.module}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            if is_forbidden(name):
                yield name, node.lineno


def test_walker_finds_lazy_imports():
    assert list(forbidden_imports("def lazy():\n    import fastapi\n")) == [("fastapi", 2)]


def test_no_host_imports_even_in_conditional_code():
    root = Path(revit_harness.__file__).parent
    for path in root.rglob("*.py"):
        if path != root / "mcp_server.py":
            assert not list(forbidden_imports(path.read_text(encoding="utf-8"))), path.name
