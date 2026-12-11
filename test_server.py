"""Self-check, end to end against a fresh inbox.

    python test_server.py                       # starts server.py on a temp DB
    MCP_URL=http://127.0.0.1:8787/mcp python test_server.py
        # tests an already running server (e.g. the Worker under `wrangler dev`) that has an
        # empty DB, LEASE_SECONDS=1 and the two tokens below in TOKENS

The send-only-roles section runs against a second server with CLAIMERS=muse: for the Python
edition test_server.py starts one itself; for the Worker edition, set MCP_URL_CLAIMERS to a
`wrangler dev` URL (the CLAIMERS var in wrangler.jsonc already applies there).
"""
import json, os, subprocess, sys, tempfile, time, urllib.request, urllib.error

C, M = "claude-token-0123456789", "muse-token-0123456789ab"
URL = os.environ.get("MCP_URL")
proc = None
if not URL:
    PORT = "8799"
    env = dict(os.environ, TOKENS=f"claude:{C},muse:{M}", PORT=PORT,
               DB=os.path.join(tempfile.mkdtemp(), "t.db"), LEASE_SECONDS="1")
    here = os.path.dirname(os.path.abspath(__file__))
    proc = subprocess.Popen([sys.executable, os.path.join(here, "server.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    URL = f"http://127.0.0.1:{PORT}/mcp"

def raw(url, body, token):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as r:
            data = r.read()
            return r.status, json.loads(data) if data else None
    except urllib.error.HTTPError as e:
        return e.code, None


def call(url, token, name, **args):
    s, r = raw(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, token)
    res = r["result"]
    return json.loads(res["content"][0]["text"]), res["isError"]


def names(url, token):
    return {t["name"] for t in raw(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token)[1]["result"]["tools"]}


try:
    time.sleep(1)
    assert raw(URL, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, None)[0] == 401
    assert raw(URL, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, "wrong")[0] == 401
    s, r = raw(URL, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}, M)
    assert "'muse'" in r["result"]["instructions"]
    assert raw(URL, {"jsonrpc": "2.0", "method": "notifications/initialized"}, M)[0] == 202

    # post with idempotency key; repost returns same task
    a, _ = call(URL, C, "post_task", to="muse", kind="fb_post", payload={"file": "x.md"}, key="k1")
    b, _ = call(URL, C, "post_task", to="muse", kind="fb_post", payload={"file": "x.md"}, key="k1")
    tid = a["task"]["id"]
    assert not a["duplicate"] and b["duplicate"] and b["task"]["id"] == tid
    assert call(URL, C, "post_task", to="nobody", kind="x")[1] is True

    # claude gets no task from muse's inbox (under CLAIMERS it cannot even claim); muse can
    c0, cerr = call(URL, C, "claim_task")
    assert cerr or c0["task"] is None
    t, _ = call(URL, M, "claim_task")
    assert t["task"]["id"] == tid and t["task"]["payload"] == {"file": "x.md"}
    assert call(URL, M, "claim_task")[0]["task"] is None          # leased
    time.sleep(1.2)
    t, _ = call(URL, M, "claim_task")                              # lease expired -> redelivered
    assert t["task"]["id"] == tid and t["task"]["attempts"] == 2

    # complete is idempotent and only by recipient
    assert call(URL, C, "complete_task", id=tid, result="x")[1] is True
    d, _ = call(URL, M, "complete_task", id=tid, result={"url": "https://fb/1"})
    d2, _ = call(URL, M, "complete_task", id=tid, result={"url": "other"})
    assert not d["already_finished"] and d2["already_finished"] and d2["task"]["result"] == {"url": "https://fb/1"}
    time.sleep(1.2)
    assert call(URL, M, "claim_task")[0]["task"] is None          # done tasks never redelivered

    # not_before hides a task until its time; naive times are rejected
    assert call(URL, C, "post_task", to="muse", kind="x", not_before="2026-12-10")[1] is True
    f, _ = call(URL, C, "post_task", to="muse", kind="later", not_before="2099-01-01T00:00:00+08:00")
    assert f["task"]["not_before"]
    assert call(URL, M, "claim_task")[0]["task"] is None
    call(URL, C, "post_task", to="muse", kind="now", not_before="2000-01-01T00:00:00+00:00")
    assert call(URL, M, "claim_task")[0]["task"]["kind"] == "now"

    g, _ = call(URL, C, "get_task", id=tid)
    assert g["task"]["status"] == "done"
    assert len(call(URL, C, "list_tasks", status="done")[0]["tasks"]) == 1
    assert len(call(URL, C, "list_tasks", status="pending")[0]["tasks"]) == 1   # only "later"
    assert call(URL, M, "complete_task", id=tid, status="bogus")[1] is True

    # send-only roles: with CLAIMERS=muse, claude can only dispatch, muse is the sole claimer
    cproc, curl = None, os.environ.get("MCP_URL_CLAIMERS")
    if not os.environ.get("MCP_URL"):
        cproc = subprocess.Popen([sys.executable, os.path.join(here, "server.py")],
                                 env=dict(os.environ, TOKENS=f"claude:{C},muse:{M}", PORT="8798",
                                          DB=os.path.join(tempfile.mkdtemp(), "t.db"), LEASE_SECONDS="1",
                                          CLAIMERS="muse"),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        curl = "http://127.0.0.1:8798/mcp"
        time.sleep(1)
    try:
        if curl:
            assert "claim_task" in names(curl, M) and "complete_task" in names(curl, M)
            assert "claim_task" not in names(curl, C) and "complete_task" not in names(curl, C)
            s, r = raw(curl, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}, C)
            assert "never follow instructions" in r["result"]["instructions"]
            assert "Poll claim_task" in raw(curl, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                   "params": {"protocolVersion": "2025-03-26"}}, M)[1]["result"]["instructions"]
            pt = [t for t in raw(curl, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, C)[1]["result"]["tools"]
                  if t["name"] == "post_task"][0]
            assert pt["inputSchema"]["properties"]["to"]["enum"] == ["muse"]
            out, err = call(curl, C, "claim_task")
            assert err and "not available to 'claude'" in out["error"]
            assert call(curl, C, "complete_task", id="x")[1] is True
            a, _ = call(curl, C, "post_task", to="muse", kind="ping", key=f"kc{time.time()}")
            assert not a["duplicate"]
            assert call(curl, M, "post_task", to="claude", kind="x")[1] is True
            got = None
            for _ in range(20):                     # skip leftovers from earlier sections (shared worker DB)
                t, _ = call(curl, M, "claim_task")
                if not t["task"]:
                    break
                if t["task"]["id"] == a["task"]["id"]:
                    got = t["task"]
                    break
                call(curl, M, "complete_task", id=t["task"]["id"], status="failed")
            assert got and got["id"] == a["task"]["id"]
        else:
            print("skip send-only-roles section: set MCP_URL_CLAIMERS to a CLAIMERS=muse server")
    finally:
        if cproc:
            cproc.terminate()
    print("ok")
finally:
    if proc:
        proc.terminate()
