"""Self-check, end to end against a fresh inbox.

    python test_server.py                       # starts server.py on a temp DB
    MCP_URL=http://127.0.0.1:8787/mcp python test_server.py
        # tests an already running server (e.g. the Worker under `wrangler dev`) that has an
        # empty DB, LEASE_SECONDS=1 and the two tokens below in TOKENS
    MCP_URL_SCHEDULED=1 MCP_URL=... python test_server.py
        # prints how to check the Worker's daily cleanup by hand: `npx wrangler dev --test-scheduled`,
        # then `curl http://127.0.0.1:8788/__scheduled` fires the cron; pending tasks older than
        # PENDING_TTL_DAYS become failed and done/failed tasks older than RETENTION_DAYS are deleted
"""
import json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error

C, M = "claude-token-0123456789", "muse-token-0123456789ab"
URL = os.environ.get("MCP_URL")
here = os.path.dirname(os.path.abspath(__file__))
proc = None
if not URL:
    PORT = "8799"
    env = dict(os.environ, TOKENS=f"claude:{C},muse:{M}", PORT=PORT,
               DB=os.path.join(tempfile.mkdtemp(), "t.db"), LEASE_SECONDS="1")
    proc = subprocess.Popen([sys.executable, os.path.join(here, "server.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    URL = f"http://127.0.0.1:{PORT}/mcp"

def raw(body, token, url=None):
    req = urllib.request.Request(url or URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as r:
            data = r.read()
            return r.status, json.loads(data) if data else None
    except urllib.error.HTTPError as e:
        return e.code, None


def call(token, name, url=None, **args):
    s, r = raw({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
               token, url)
    res = r["result"]
    return json.loads(res["content"][0]["text"]), res["isError"]


try:
    time.sleep(1)
    assert raw({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, None)[0] == 401
    assert raw({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "wrong")[0] == 401
    s, r = raw({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}, M)
    assert "'muse'" in r["result"]["instructions"]
    assert raw({"jsonrpc": "2.0", "method": "notifications/initialized"}, M)[0] == 202

    # post with idempotency key; repost returns same task
    a, _ = call(C, "post_task", to="muse", kind="fb_post", payload={"file": "x.md"}, key="k1")
    b, _ = call(C, "post_task", to="muse", kind="fb_post", payload={"file": "x.md"}, key="k1")
    tid = a["task"]["id"]
    assert not a["duplicate"] and b["duplicate"] and b["task"]["id"] == tid
    assert call(C, "post_task", to="nobody", kind="x")[1] is True

    # claude can't claim muse's task; muse can
    assert call(C, "claim_task")[0]["task"] is None
    t, _ = call(M, "claim_task")
    assert t["task"]["id"] == tid and t["task"]["payload"] == {"file": "x.md"}
    assert call(M, "claim_task")[0]["task"] is None          # leased
    time.sleep(1.2)
    t, _ = call(M, "claim_task")                              # lease expired -> redelivered
    assert t["task"]["id"] == tid and t["task"]["attempts"] == 2

    # complete is idempotent and only by recipient
    assert call(C, "complete_task", id=tid, result="x")[1] is True
    d, _ = call(M, "complete_task", id=tid, result={"url": "https://fb/1"})
    d2, _ = call(M, "complete_task", id=tid, result={"url": "other"})
    assert not d["already_finished"] and d2["already_finished"] and d2["task"]["result"] == {"url": "https://fb/1"}
    time.sleep(1.2)
    assert call(M, "claim_task")[0]["task"] is None          # done tasks never redelivered

    # not_before hides a task until its time; naive times are rejected
    assert call(C, "post_task", to="muse", kind="x", not_before="2026-12-10")[1] is True
    f, _ = call(C, "post_task", to="muse", kind="later", not_before="2099-01-01T00:00:00+08:00")
    assert f["task"]["not_before"]
    assert call(M, "claim_task")[0]["task"] is None
    call(C, "post_task", to="muse", kind="now", not_before="2000-01-01T00:00:00+00:00")
    assert call(M, "claim_task")[0]["task"]["kind"] == "now"

    g, _ = call(C, "get_task", id=tid)
    assert g["task"]["status"] == "done"
    assert len(call(C, "list_tasks", status="done")[0]["tasks"]) == 1
    assert len(call(C, "list_tasks", status="pending")[0]["tasks"]) == 1   # only "later"
    assert call(M, "complete_task", id=tid, status="bogus")[1] is True
    print("ok")
finally:
    if proc:
        proc.terminate()

# Retention: with RETENTION_DAYS=0 / PENDING_TTL_DAYS=0 the startup cleanup drops finished tasks
# and fails unclaimed pending ones. The Worker's cron cannot be restarted here, so this section
# is Python-only (see the docstring for the manual Worker check).
if os.environ.get("MCP_URL"):
    if os.environ.get("MCP_URL_SCHEDULED"):
        print("scheduled check: run `npx wrangler dev --test-scheduled`, then `curl http://127.0.0.1:8788/__scheduled`; "
              "pending tasks older than PENDING_TTL_DAYS become failed, done/failed older than RETENTION_DAYS are deleted")
    else:
        print("skip retention: Worker test; set MCP_URL_SCHEDULED for the manual cron check")
else:
    renv = dict(os.environ, TOKENS=f"claude:{C},muse:{M}", PORT="8798",
                DB=os.path.join(tempfile.mkdtemp(), "t.db"), RETENTION_DAYS="0", PENDING_TTL_DAYS="0")
    rurl = "http://127.0.0.1:8798/mcp"

    def rstart():
        return subprocess.Popen([sys.executable, os.path.join(here, "server.py")], env=renv,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        rp = rstart()
        try:
            time.sleep(1)
            d, _ = call(C, "post_task", to="muse", kind="browse", url=rurl)
            dtid = d["task"]["id"]
            t, _ = call(M, "claim_task", url=rurl)   # claim_task takes the oldest pending, so this one first
            assert t["task"]["id"] == dtid
            call(M, "complete_task", id=dtid, result={"ok": True}, url=rurl)
            p, _ = call(C, "post_task", to="muse", kind="fb_post", url=rurl)  # left pending
        finally:
            rp.terminate(); rp.wait()
        rp = rstart()                                # same DB; the startup cleanup runs
        try:
            time.sleep(1)
            assert call(C, "get_task", id=dtid, url=rurl)[1] is True  # finished task was deleted
            g, _ = call(C, "get_task", id=p["task"]["id"], url=rurl)
            assert g["task"]["status"] == "failed" and g["task"]["result"] == {"error": "not claimed within 0 days"}
        finally:
            rp.terminate(); rp.wait()
        print("retention ok")
    except AssertionError:
        print("retention FAILED")
        raise
