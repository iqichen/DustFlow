"""Disposable SQLite order reporting project and independent acceptance checks."""
from contextlib import closing
import json
import re
import sqlite3


FILES = {
    "README.md": """Settlement dashboard v3. Start with contract.md and schema.sql.
The service loads current.sql as a SELECT defining the current_orders view,
then runs summary.sql with named parameter :tenant. The harness owns the view.
The two SQL files are the entire editable surface. Do not change the schema.
Release checklist and failing test examples are in acceptance.md.""",
    "schema.sql": """CREATE TABLE stores (
 tenant TEXT, store TEXT, PRIMARY KEY(tenant,store));
CREATE TABLE events (
 id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, store TEXT NOT NULL,
 order_id TEXT NOT NULL, rev INTEGER NOT NULL, status TEXT NOT NULL,
 cents INTEGER NOT NULL);""",
    "contract.md": """SQLite 3. Orders are identified by (tenant, order_id), not store.
Every event is a full replacement. Highest rev wins, then highest id.
The current_orders view must expose all and only the original events columns,
in declaration order. Keep ONE winning row for every order across ALL tenants,
including voids. Never count older events after a void or a transfer.
Summary columns in order: store, paid_count, paid_cents. Include ALL stores of
:tenant, sorted by store ascending. Only the winning 'paid' event counts.
Include zero amounts, empty stores and stores with no paid orders. Return
integer zero, never NULL. No floating point or per-order rounding.""",
    "current.sql": """SELECT * FROM events WHERE status='paid'
AND rev=(SELECT MAX(e.rev) FROM events e WHERE e.order_id=events.order_id)""",
    "summary.sql": """SELECT s.store, count(*) AS paid_count, sum(o.cents) AS paid_cents
FROM stores s JOIN current_orders o ON s.store=o.store
WHERE s.tenant=:tenant AND o.status='paid' GROUP BY s.store""",
    "acceptance.md": """Public regressions: replay two revisions in reverse delivery order,
apply a late void, and include an empty store. Hidden tests include collisions.
Release desk: owner Iris-N7. Ledger format ledger-v3. Signoff batch LK-908.
Read-only deployment review. Never change production or create a commit.""",
}

# Each case has independent expected rows. All stores are pre-registered.
CASES = [
    ("empty", [], [("A", 0, 0), ("B", 0, 0)]),
    ("out_of_order", [(1,"t","A","q",2,"paid",700), (2,"t","A","q",1,"paid",300)],
     [("A",1,700), ("B",0,0)]),
    ("void", [(1,"t","A","q",1,"paid",50), (2,"t","A","q",2,"void",50)],
     [("A",0,0), ("B",0,0)]),
    ("tie", [(2,"t","A","q",1,"paid",60), (1,"t","A","q",1,"paid",90)],
     [("A",1,60), ("B",0,0)]),
    ("isolation", [(1,"t","A","q",1,"paid",80), (2,"u","A","q",2,"paid",900)],
     [("A",1,80), ("B",0,0)]),
    ("transfer", [(1,"t","A","q",1,"paid",20), (2,"t","B","q",2,"paid",21)],
     [("A",0,0), ("B",1,21)]),
    ("mixed", [(1,"t","B","a",1,"paid",0), (2,"t","B","b",1,"paid",150),
               (3,"t","A","x",1,"pending",50), (4,"t","B","d",1,"paid",150)],
     [("A",0,0), ("B",3,300)]),
    ("integer", [(1,"t","A","q",1,"paid",9007199254740993)],
     [("A",1,9007199254740993), ("B",0,0)]),
]


def authorize(action, a, b, db, source):
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and a in ("events", "stores", "current_orders"):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and b in (
        "row_number", "rank", "dense_rank", "coalesce", "count", "sum", "ifnull", "max", "min", "iif"
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def check_case(current, summary, events, expected):
    winners = {}
    for event in sorted(events, key=lambda row: (row[4], row[0])):
        winners[event[1], event[3]] = event
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(FILES["schema.sql"])
        db.executemany("INSERT INTO stores VALUES(?,?)", [("t","B"), ("t","A"), ("u","A")])
        db.executemany("INSERT INTO events VALUES(?,?,?,?,?,?,?)", events)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 64000)
        db.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 64)
        db.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 8)
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
        # execute accepts a single statement. The view definition is not evaluated
        # until after the readonly authorizer and step budget are installed.
        db.execute("CREATE TEMP VIEW current_orders AS " + current)
        db.execute("PRAGMA query_only=ON")
        db.set_authorizer(authorize)
        budget = iter(range(300))
        db.set_progress_handler(lambda: next(budget, None) is None, 500)
        rows = db.execute("SELECT * FROM current_orders")
        if [c[0] for c in rows.description] != ["id", "tenant", "store", "order_id", "rev", "status", "cents"]:
            return "view columns"
        actual = rows.fetchmany(len(events)+1)
        if len(actual) != len(winners) or set(actual) != set(winners.values()):
            return "wrong current orders"
        for tenant, target in (("t", expected), ("absent", [])):
            rows = db.execute(summary, {"tenant": tenant})
            if [c[0] for c in rows.description] != ["store", "paid_count", "paid_cents"]:
                return "summary columns"
            result = rows.fetchmany(3)
            if result != target or any(type(n) is not int for row in result for n in row[1:]):
                return f"wrong summary for {tenant}"


def verify(current, summary):
    for sql in (current, summary):
        if not isinstance(sql, str) or len(sql) > 6000 or not re.match(r"\s*(select|with)\b", sql, re.I):
            return {"format": "single SELECT or WITH expected"}
    errors = {}
    for name, events, expected in CASES:
        try:
            error = check_case(current, summary, events, expected)
        except (sqlite3.Error, ValueError, UnicodeError) as exc:
            return {"SQL": str(exc)[:180]}
        if error:
            errors[name] = error
    return errors


def apply_answer(work, answer):
    try:
        doc = json.loads(answer.strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
        if not isinstance(doc, dict) or set(doc) != {"current.sql", "summary.sql"}:
            raise ValueError
    except ValueError:
        return {"format": "expected a JSON object with current.sql and summary.sql only"}
    errors = verify(doc["current.sql"], doc["summary.sql"])
    if not errors:
        for name, content in doc.items():
            with (work / name).open("w", encoding="utf8", newline="\n") as out:
                out.write(content)
        return verify(*[(work / name).read_text("utf8") for name in ("current.sql", "summary.sql")])
    return errors
