"""Postgres schema declared in backend/db.py, as database/v0.

The schema lives in SQL strings inside db.py: CREATE TABLE IF NOT EXISTS
blocks plus later ALTER TABLE ... ADD COLUMN IF NOT EXISTS migrations.
Both are read, so a column added by migration appears on its table, and
DROP NOT NULL / DROP COLUMN migrations are applied to give the final schema.
"""

import re

from projections import request, result

SOURCE = "backend/db.py"
KEYWORDS = ("PRIMARY", "UNIQUE", "CONSTRAINT", "CHECK", "FOREIGN", "EXCLUDE", "LIKE")

if not request.subject_exists(SOURCE):
    result(schema="database/v0")
    raise SystemExit

text = open(f"{request.root}/{SOURCE}", encoding="utf-8").read()
text = re.sub(r"--[^\n]*", "", text)


def split_top_level(body):
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [" ".join(p.split()) for p in parts if p.strip()]


def table_blocks():
    for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\(", text):
        depth, i = 1, m.end()
        while depth and i < len(text):
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        yield m.group(1), text[m.end() : i - 1]


columns = {}  # table -> {name: spec}
pks = {}
fks = []  # (table, [cols], target, [target cols])


def add_column(table, spec):
    name, _, rest = spec.partition(" ")
    columns.setdefault(table, {})[name] = rest
    ref = re.search(r"REFERENCES (\w+)\s*\((\w+)\)", rest)
    if ref:
        fks.append((table, [name], ref.group(1), [ref.group(2)]))
    if re.search(r"PRIMARY KEY", rest):
        pks.setdefault(table, []).append(name)


for table, body in table_blocks():
    columns.setdefault(table, {})
    for part in split_top_level(body):
        head = re.match(r"\w+", part).group(0).upper()
        if head in KEYWORDS:
            pk = re.match(r"PRIMARY KEY\s*\(([^)]*)\)", part, re.I)
            if pk:
                pks.setdefault(table, []).extend(c.strip() for c in pk.group(1).split(","))
            fk = re.match(r"FOREIGN KEY\s*\(([^)]*)\)\s*REFERENCES (\w+)\s*\(([^)]*)\)", part, re.I)
            if fk:
                fks.append((table, [c.strip() for c in fk.group(1).split(",")], fk.group(2),
                            [c.strip() for c in fk.group(3).split(",")]))
            continue
        add_column(table, part)

relaxed = set()  # (table, column) whose NOT NULL a migration drops

ALTERS = re.compile(
    r"ALTER TABLE (\w+)\s+(?:"
    r"ADD COLUMN IF NOT EXISTS ([^;]+)"
    r"|ALTER COLUMN (\w+) DROP NOT NULL"
    r"|DROP COLUMN (?:IF EXISTS )?(\w+))\s*;"
)
for m in ALTERS.finditer(text):
    table, added, relaxed_col, dropped = m.groups()
    if table not in columns:
        continue
    if added:
        add_column(table, " ".join(added.split()))
    elif relaxed_col:
        relaxed.add((table, relaxed_col))
    elif dropped:
        columns[table].pop(dropped, None)
        relaxed.discard((table, dropped))

entities, relationships = {}, {}
for table in sorted(columns):
    tid = f"table:{table}"
    entities[tid] = {"kind": "table", "label": table, "evidence": [{"kind": "file", "source": SOURCE}]}
    for name, rest in columns[table].items():
        ty = re.split(r"\s+(?:NOT|NULL|DEFAULT|PRIMARY|UNIQUE|REFERENCES|CHECK|GENERATED)\b", rest, maxsplit=1)[0].strip() or "unknown"
        cid = f"column:{table}.{name}"
        entities[cid] = {
            "kind": "column",
            "label": name,
            "data": {
                "type": ty,
                "nullable": (not re.search(r"NOT NULL|PRIMARY KEY", rest) and name not in pks.get(table, []))
                        or ((table, name) in relaxed and name not in pks.get(table, [])),
                "primaryKey": name in pks.get(table, []),
            },
        }
        relationships[f"contains:{tid}>{cid}"] = {"kind": "contains", "from": tid, "to": cid}

for table, cols, target, tcols in fks:
    if target in columns:
        rid = f"foreign-key:{table}({','.join(cols)})>{target}"
        relationships[rid] = {
            "kind": "foreign-key",
            "from": f"table:{table}",
            "to": f"table:{target}",
            "data": {"columns": cols, "principalColumns": tcols},
        }

result(schema="database/v0", entities=entities, relationships=relationships)
