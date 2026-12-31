"""Build the demo page from real runs.

Every result on the page is recorded here: the checks are run, then each rule is
taken out in a scratch copy and the same check is run again. If a check fails,
or taking a rule out does not break its check, nothing is published.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "_site"

LOOKUP_FIRST = '''        seen = conn.execute("SELECT 1 FROM webhook_events WHERE id = ?", (event_id,)).fetchone()
        claimed = not seen
        if claimed:
            apply(conn, event)
            conn.execute("INSERT OR IGNORE INTO webhook_events VALUES (?, ?)", (event_id, now))
'''

# file, the rule, what replaces it, the check that must then fail
RULES = {
    "webhook": (
        "idempotent_webhook/processor.py",
        re.compile(r'        conn\.execute\("BEGIN IMMEDIATE"\)\n.*?        conn\.execute\("COMMIT"\)[^\n]*\n', re.S),
        LOOKUP_FIRST,
        "idempotent_webhook.test_processor.WebhookTest.test_ten_deliveries_at_once_charge_once",
    ),
    "trace": (
        "mcp_trace/client.py",
        re.compile(r'    return "tool_error" if result\.get\("isError"\) else None\n'),
        "    return None\n",
        "mcp_trace.test_client.McpTraceTest.test_a_failed_tool_inside_http_200_is_an_error",
    ),
    "bids": (
        "sealed_bids/schema.sql",
        re.compile(r"          AND p\.reveal_at <= now\(\)\n"),
        "",
        "an early status change does not open the bids",
    ),
}

WEBHOOK_PROBE = '''
import json
from idempotent_webhook.test_processor import WebhookTest
t = WebhookTest(); t.setUp()
print(json.dumps({"applied": t.ten_at_once(), "ledger": t.ledger()}))
t.doCleanups()
'''

TRACE_PROBE = '''
import json
from mcp_trace.test_client import *
replies = {
    "refused": answer(200, result=tool_result("scope denied", True)),
    "answered": answer(200, result=tool_result("42 rows", False)),
    "unknown": answer(200, error={"code": -32602, "message": "Unknown tool"}),
    "down": answer(503),
}
out = {}
for name, send in replies.items():
    exporter.clear()
    body = call_tool(send, "query_ledger", {})
    said = body["result"]["content"][0]["text"] if "result" in body else body.get("error", {}).get("message", "")
    (span,) = exporter.get_finished_spans()
    out[name] = {"http": span.attributes["http.response.status_code"], "status": span.status.status_code.name,
                 "error": span.attributes.get("error.type"), "said": said}
print(json.dumps(out))
'''

BIDS_PROBE = """
\\set ON_ERROR_STOP on
\\pset tuples_only on
\\pset format unaligned
SET ROLE app_owner;
INSERT INTO projects VALUES ('10000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-00000000000a', 'open', now() + interval '1 day');
SET ROLE app_user;
BEGIN; SELECT set_config('app.current_user_id', '00000000-0000-0000-0000-00000000000b', true) \\g /dev/null
INSERT INTO bids (project_id, bidder_id, amount_cents) VALUES ('10000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-00000000000b', 1250000); COMMIT;
BEGIN; SELECT set_config('app.current_user_id', '00000000-0000-0000-0000-00000000000c', true) \\g /dev/null
INSERT INTO bids (project_id, bidder_id, amount_cents) VALUES ('10000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-00000000000c', 1190000); COMMIT;
"""
MOMENTS = {
    "open": "status = 'open', reveal_at = now() + interval '1 day'",
    "early": "status = 'revealed', reveal_at = now() + interval '1 day'",
    "cancelled": "status = 'cancelled', reveal_at = now() - interval '1 minute'",
    "revealed": "status = 'revealed', reveal_at = now() - interval '1 minute'",
}
VIEWERS = {"ann": ("app_user", "b"), "bob": ("app_user", "c"), "owner": ("app_user", "a"), "table": ("app_owner", None)}


def readable(name):
    return name.replace("_", " ").replace("http", "HTTP").replace("callers", "caller's")


def run(args, cwd, stdin=None):
    env = {**os.environ, "PYTHONPATH": str(cwd), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(args, cwd=cwd, input=stdin, text=True, capture_output=True, timeout=180, env=env)


def ok(result):
    if result.returncode:
        sys.exit(result.stdout + result.stderr)
    return result.stdout


def python_checks(data_file):
    """Run the unit tests under coverage. Returns the readable names and the covered share of each file."""
    result = run([sys.executable, "-m", "coverage", "run", f"--data-file={data_file}", "-m", "unittest", "-v"], ROOT)
    ok(result)
    names = re.findall(r"^test_(\w+) .* ok$", result.stderr, re.M)
    if len(names) != int(re.search(r"^Ran (\d+) tests", result.stderr, re.M)[1]):
        sys.exit("could not read every test name\n" + result.stderr)
    files = "idempotent_webhook/processor.py,mcp_trace/client.py"
    report = json.loads(ok(run([sys.executable, "-m", "coverage", "json", f"--data-file={data_file}", f"--include={files}", "-o", "-", "-q"], ROOT)))
    cover = {name: [d["summary"]["covered_lines"], d["summary"]["num_statements"]] for name, d in report["files"].items()}
    return [readable(n) for n in names], cover


def bids_view(folder):
    """Ask a throwaway Postgres what each person can read at each moment."""
    db = ok(run(["docker", "run", "--rm", "-d", "--network", "none", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "postgres:17-alpine"], ROOT)).strip()
    psql = ["docker", "exec", "-i", db, "psql", "-X", "-q", "-U", "postgres", "-h", "127.0.0.1", "-v", "ON_ERROR_STOP=1"]
    try:
        for _ in range(120):
            if run([*psql, "-c", "SELECT 1"], ROOT).returncode == 0:
                break
            time.sleep(0.5)
        ok(run([*psql, "-c", "CREATE ROLE app_owner; CREATE ROLE app_user; GRANT CREATE ON SCHEMA public TO app_owner"], ROOT))
        ok(run(psql, ROOT, "SET ROLE app_owner;\n" + (folder / "sealed_bids/schema.sql").read_text()))
        script = BIDS_PROBE
        for moment, change in MOMENTS.items():
            script += f"SET ROLE app_owner; UPDATE projects SET {change};\n"
            for viewer, (role, tail) in VIEWERS.items():
                user = f"00000000-0000-0000-0000-00000000000{tail}" if tail else ""
                script += (f"SET ROLE {role}; SELECT set_config('app.current_user_id', '{user}', false) \\g /dev/null\n"
                           f"SELECT '{moment}|{viewer}|' || coalesce(string_agg(amount_cents::text, ',' ORDER BY amount_cents DESC), '') FROM bids;\n")
        seen = {}
        for line in ok(run(psql, ROOT, script)).split():
            moment, viewer, amounts = line.split("|")
            seen.setdefault(moment, {})[viewer] = [int(a) for a in amounts.split(",") if a]
        return seen
    finally:
        run(["docker", "stop", db], ROOT)


def probe(folder):
    return {
        "webhook": json.loads(ok(run([sys.executable, "-c", WEBHOOK_PROBE], folder))),
        "trace": json.loads(ok(run([sys.executable, "-c", TRACE_PROBE], folder))),
        "bids": bids_view(folder),
    }


def without_rule(name, scratch):
    """Take one rule out of a copy. Returns the code on both sides and how its check failed."""
    path, rule, replacement, check = RULES[name]
    source = (scratch / path).read_text()
    changed, count = rule.subn(lambda _: replacement, source)
    if count != 1:
        sys.exit(f"{path}: expected the rule once, found it {count} times")
    match = rule.search(source)
    code = {"path": path, "line": source[: match.start()].count("\n") + 1,
            "on": textwrap.dedent(match[0]).rstrip(), "off": textwrap.dedent(replacement).rstrip()}
    (scratch / path).write_text(changed)
    if name == "bids":
        result = run(["./sealed_bids/run.sh"], scratch)
        failure = re.search(r"ERROR:\s+(.+)", result.stdout + result.stderr)
        caught = failure and failure[1].startswith(check)
    else:
        result = run([sys.executable, "-m", "unittest", check], scratch)
        failure = re.search(r"^(AssertionError: .+)$", result.stderr, re.M)
        caught = result.returncode and failure
    if not caught:
        sys.exit(f"{name}: taking the rule out did not fail its check\n{result.stdout}{result.stderr}")
    return {**code, "check": readable(check.rpartition(".test_")[2]), "failure": failure[1]}


def main():
    database = re.findall(r"^ok  (.+)$", ok(run(["./sealed_bids/run.sh"], ROOT)), re.M)
    with tempfile.TemporaryDirectory() as folder:
        scratch = Path(folder)
        names, cover = python_checks(scratch / "coverage")
        for part in ("idempotent_webhook", "mcp_trace", "sealed_bids"):
            shutil.copytree(ROOT / part, scratch / part, ignore=shutil.ignore_patterns("__pycache__"))
        rules = {name: without_rule(name, scratch) for name in RULES}
        data = {"with": probe(ROOT), "without": probe(scratch), "rules": rules}
    if not database or len(data["without"]["webhook"]["ledger"]) < 2:
        sys.exit("the recordings do not show what the page says")
    data |= {
        "python": names, "database": database, "cover": cover,
        "commit": ok(run(["git", "rev-parse", "HEAD"], ROOT)).strip(),
        "built": time.strftime("%Y-%m-%d", time.gmtime()),
        "run": os.environ.get("GITHUB_RUN_ID", ""),
    }
    OUT.mkdir(exist_ok=True)
    page = (ROOT / "site/index.html").read_text()
    (OUT / "index.html").write_text(page.replace("__DATA__", json.dumps(data).replace("<", "\\u003c")))
    shutil.copy(ROOT / "site/card.png", OUT)
    print(json.dumps(data, indent=1))


if __name__ == "__main__":
    main()
