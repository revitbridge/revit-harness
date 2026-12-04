import ast
import subprocess
import sys
from pathlib import Path

import revit_harness


def test_every_module_imports_without_the_web_stack_or_host():
    script = """
import importlib
import pkgutil
import sys
import revit_harness

for module in pkgutil.walk_packages(revit_harness.__path__, "revit_harness."):
    importlib.import_module(module.name)
for name in sys.modules:
    assert name.partition(".")[0] not in {"fastapi", "starlette", "uvicorn", "backend"}, name
"""
    subprocess.run([sys.executable, "-I", "-c", script], check=True)


def test_no_host_imports_even_in_conditional_code():
    for path in Path(revit_harness.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            assert all(name.partition(".")[0] != "backend" for name in names), (path.name, node.lineno)
