"""Crawler plugins in backend/crawlers, grouped by how they read their site.

Each plugin declares a `Crawler` class with class attributes (site_name,
crawler_type, failure_domain, ...). Those are read with ast, never imported,
so no plugin code runs. An f-string whose placeholders are module-level
string constants (eBay/CCmusic's seller) is resolved from them. A crawler without `crawler_type` is a release
crawler, the database default. Crawlers sharing a `failure_domain` are one
site to the circuit breaker, so they are tied to a shared domain node.
"""

import ast

from projections import request, result

DIR = "backend/crawlers/"
DEFAULT_TYPE = "release"

if not request.subject_exists("backend/crawlers"):
    result(schema="architecture/v0")
    raise SystemExit

entities, relationships = {}, {}


def module_constants(tree):
    consts = {}
    for stmt in tree.body:
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)):
            consts[stmt.targets[0].id] = stmt.value.value
    return consts


def resolve(value, consts):
    if isinstance(value, ast.Constant):
        return value.value
    if isinstance(value, ast.JoinedStr):
        out = []
        for part in value.values:
            if isinstance(part, ast.Constant):
                out.append(part.value)
            elif (isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name)
                  and part.value.id in consts):
                out.append(consts[part.value.id])
            else:
                return None
        return "".join(out)
    return None


def literal(cls, name, consts):
    for stmt in cls.body:
        target = value = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        if isinstance(target, ast.Name) and target.id == name:
            return resolve(value, consts)
    return None


for path in sorted(f for f in request.files() if f.startswith(DIR) and f.endswith(".py")):
    module = path[len(DIR):-3]
    if module == "__init__":
        continue
    tree = ast.parse(open(f"{request.root}/{path}", encoding="utf-8").read())
    cls = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Crawler"), None)
    if cls is None:
        continue
    consts = module_constants(tree)
    ctype = literal(cls, "crawler_type", consts) or DEFAULT_TYPE
    gid = f"type:{ctype}"
    entities.setdefault(gid, {"kind": "module", "label": f"{ctype} crawlers", "data": {"crawlerType": ctype}})
    cid = f"crawler:{module}"
    data = {"module": module, "baseUrl": literal(cls, "base_url", consts), "genre": literal(cls, "genre", consts)}
    if literal(cls, "empty_result_is_expected", consts) is True:
        data["emptyResultExpected"] = True
    entities[cid] = {"kind": "crawler", "label": literal(cls, "site_name", consts) or module,
                     "data": {k: v for k, v in data.items() if v is not None},
                     "evidence": [{"kind": "file", "source": path}]}
    relationships[f"contains:{gid}>{cid}"] = {"kind": "contains", "from": gid, "to": cid}
    domain = literal(cls, "failure_domain", consts)
    if domain:
        did = f"failure-domain:{domain}"
        entities.setdefault(did, {"kind": "failure-domain", "label": f"{domain} (shared circuit breaker)"})
        relationships[f"shares:{cid}>{did}"] = {"kind": "shares-failure-domain", "from": cid, "to": did}

result(schema="architecture/v0", entities=entities, relationships=relationships)
