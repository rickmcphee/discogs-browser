"""Discogs API client (backend/discogs.py): which function calls which endpoint.

Endpoints are the `f"{DISCOGS_API}/..."` strings each function builds; the
path template keeps the f-string placeholders, so `{username}` stays literal.
"""

import ast

from projections import request, result

SOURCE = "backend/discogs.py"

if not request.subject_exists(SOURCE):
    result(schema="architecture/v0")
    raise SystemExit

tree = ast.parse(open(f"{request.root}/{SOURCE}", encoding="utf-8").read())
entities = {"api:discogs": {"kind": "module", "label": "api.discogs.com"}}
relationships = {}


def template(node):
    if not isinstance(node, ast.JoinedStr):
        return None
    out = []
    for part in node.values:
        if isinstance(part, ast.Constant):
            out.append(part.value)
        elif isinstance(part, ast.FormattedValue):
            v = part.value
            out.append("{}" if isinstance(v, ast.Name) and v.id == "DISCOGS_API" else "{" + ast.unparse(v) + "}")
    s = "".join(out)
    return s[2:] if s.startswith("{}") else None


for fn in tree.body:
    if not isinstance(fn, ast.FunctionDef) or fn.name.startswith("_"):
        continue
    paths = sorted({t for n in ast.walk(fn) if (t := template(n))})
    if not paths:
        continue
    fid = f"function:{fn.name}"
    entities[fid] = {"kind": "function", "label": f"discogs.{fn.name}()",
                     "evidence": [{"kind": "file", "source": SOURCE}]}
    for p in paths:
        eid = f"endpoint:{p}"
        entities[eid] = {"kind": "endpoint", "label": f"GET {p}"}
        relationships[f"calls:{fid}>{eid}"] = {"kind": "calls", "from": fid, "to": eid}
        relationships[f"hosted:{eid}"] = {"kind": "contains", "from": "api:discogs", "to": eid}

result(schema="architecture/v0", entities=entities, relationships=relationships)
