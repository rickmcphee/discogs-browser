"""The FastAPI surface: each router module and the HTTP routes it declares.

Routes are read from `@router.<verb>("path")` decorators with ast; the
`/api` prefix comes from the `include_router(..., prefix=...)` calls in
backend/main.py, so an unmounted router shows no prefix.
"""

import ast
import re

from projections import request, result

VERBS = {"get", "post", "put", "patch", "delete"}
ROUTERS = "backend/routers/"


def parse(path):
    return ast.parse(open(f"{request.root}/{path}", encoding="utf-8").read())


if not request.subject_exists("backend/routers"):
    result(schema="architecture/v0")
    raise SystemExit

prefixes = {}
if "backend/main.py" in request.files():
    for node in ast.walk(parse("backend/main.py")):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "include_router" and node.args
                and isinstance(node.args[0], ast.Attribute)
                and isinstance(node.args[0].value, ast.Name)):
            prefix = next((k.value.value for k in node.keywords
                           if k.arg == "prefix" and isinstance(k.value, ast.Constant)), "")
            prefixes[node.args[0].value.id] = prefix

entities, relationships = {}, {}
for path in sorted(f for f in request.files() if f.startswith(ROUTERS) and f.endswith(".py")):
    module = path[len(ROUTERS):-3]
    if module == "__init__":
        continue
    prefix = prefixes.get(module, "")
    mid = f"router:{module}"
    routes = []
    for node in ast.walk(parse(path)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr in VERBS and dec.args
                    and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str)):
                routes.append((dec.func.attr.upper(), prefix + dec.args[0].value, node.name))
    if not routes:
        continue
    entities[mid] = {"kind": "module", "label": f"{module} router", "data": {"mountedAt": prefix or None},
                     "evidence": [{"kind": "file", "source": path}]}
    for verb, full, handler in routes:
        rid = f"route:{verb} {full}"
        entities[rid] = {"kind": "route", "label": f"{verb} {full}", "data": {"handler": handler},
                         "evidence": [{"kind": "file", "source": path}]}
        relationships[f"contains:{mid}>{rid}"] = {"kind": "contains", "from": mid, "to": rid}

result(schema="architecture/v0", entities=entities, relationships=relationships)
