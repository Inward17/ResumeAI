"""
Route modules are the HTTP layer only: services, utils, the worker and other route
modules must not import from app.routes (shared code lives in app.services or app.utils).
app.main mounts the routers and app.mcp_server is another front door, so they may.
"""
import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "backend" / "app"
ALLOWED = {"app.main", "app.mcp_server"}


def test_nothing_imports_route_modules():
    offenders = []
    for path in APP.rglob("*.py"):
        module = ".".join(("app",) + path.relative_to(APP).with_suffix("").parts)
        if module in ALLOWED:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            if any(n == "app.routes" or n.startswith("app.routes.") for n in names):
                offenders.append(f"{module}:{node.lineno}")
    assert not offenders, f"import from app.routes outside the HTTP layer: {offenders}"
