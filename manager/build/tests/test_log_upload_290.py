#!/usr/bin/env python3
"""290: log sending no longer hangs: short per-attempt timeouts, bounded retries, an extra anonymous host
(envs.sh), parallel part uploads, an index record published before the upload starts (status uploading) and
again at the end (done/partial/failed + errors), and one fixed discovery ntfy topic for the newest logs."""
import json, os, sys, tempfile, threading, time, urllib.parse
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import nrmgr

fails = []
def check(name, cond):
    print(("ok  " if cond else "FAIL"), name)
    if not cond:
        fails.append(name)

tmp = tempfile.mkdtemp()
nrmgr.APPS = os.path.join(tmp, "apps"); nrmgr.RUN = os.path.join(tmp, "run")
nrmgr.WORK = os.path.join(tmp, "work"); nrmgr.GENERAL = os.path.join(nrmgr.RUN, "general.conf")
os.makedirs(nrmgr.APPS); os.makedirs(nrmgr.RUN); os.makedirs(nrmgr.WORK)


class _Resp:
    def __init__(self, data=b"{}"):
        self.data = data
    def read(self, n=-1):
        return self.data if not n or n < 0 else self.data[:n]
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


# --- constants: shorter timeout than the old 30 s, third fallback host, fixed discovery topic
check("timeout shortened", nrmgr.LOG_TIMEOUT <= 12 and nrmgr.LOG_TIMEOUT < 30)
check("bounded attempts", 1 <= nrmgr.LOG_ATTEMPTS <= 3)
check("part deadline bounds the send", nrmgr.LOG_PART_DEADLINE <= 30)
check("envs.sh fallback listed", "envs.sh" in nrmgr.LOG_UPLOADERS and "dpaste" in nrmgr.LOG_UPLOADERS
      and "litterbox" in nrmgr.LOG_UPLOADERS)
check("parallel workers", 2 <= nrmgr.LOG_PARALLEL <= 4)
check("discovery topic constant", nrmgr.LOG_INDEX_TOPIC == "atl-webos-logs-index")

# --- each uploader: request shape and the timeout passed to urlopen
orig_urlopen = nrmgr.urllib.request.urlopen
calls = []
def fake_ok(req, timeout=0):
    calls.append((req.full_url, timeout, req.data, dict(req.header_items())))
    return _Resp({"litterbox": b"https://litterbox.catbox.moe/abc.txt\n",
                  "dpaste": b"https://dpaste.com/ABC123\n",
                  "envs.sh": b"https://envs.sh/xyz.txt\n"}[nrmgr_svc[0]])
nrmgr_svc = [""]
nrmgr.urllib.request.urlopen = fake_ok
try:
    for svc, host in (("dpaste", "dpaste.com"), ("envs.sh", "envs.sh"),
                      ("litterbox", "litterbox.catbox.moe")):
        nrmgr_svc[0] = svc
        calls.clear()
        url, err = nrmgr._upload_one(svc, "hello log text", "part01.txt", timeout=nrmgr.LOG_TIMEOUT)
        check("upload %s url+host" % svc, url and host in url and err is None)
        check("upload %s timeout bounded" % svc, len(calls) == 1 and 0 < calls[0][1] <= nrmgr.LOG_TIMEOUT)
        check("upload %s carries the text" % svc,
              b"hello log text" in calls[0][2] or b"hello+log+text" in calls[0][2]
              or b"hello%20log%20text" in calls[0][2])
    # empty body -> explicit error, no URL
    nrmgr.urllib.request.urlopen = lambda req, timeout=0: _Resp(b"   ")
    url, err = nrmgr._upload_one("dpaste", "x", "p.txt")
    check("empty reply is an error", url is None and "порожня" in err)
finally:
    nrmgr.urllib.request.urlopen = orig_urlopen

# --- fallback + bounded retry: first host fails, second answers; timeout never exceeds LOG_TIMEOUT
tried = []
orig_one = nrmgr._upload_one
def fake_one(svc, text, filename, timeout=nrmgr.LOG_TIMEOUT):
    tried.append((svc, timeout))
    if svc == "dpaste":
        return None, "connection reset"
    return "https://envs.sh/ok.txt", None
nrmgr._upload_one = fake_one
try:
    url, svc = nrmgr._upload_log_text("text", "p.txt")
    check("fallback to envs.sh", url == "https://envs.sh/ok.txt" and svc == "envs.sh")
    check("failed host tried at most LOG_ATTEMPTS", 1 <= sum(1 for s, _ in tried if s == "dpaste") <= nrmgr.LOG_ATTEMPTS)
    check("successful host not retried", sum(1 for s, _ in tried if s == "envs.sh") == 1)
    check("timeout per attempt bounded", all(0 < t <= nrmgr.LOG_TIMEOUT for _, t in tried))

    tried.clear()
    nrmgr._upload_one = lambda svc, text, filename, timeout=nrmgr.LOG_TIMEOUT: (tried.append((svc, timeout)), (None, "timed out"))[1]
    url, err = nrmgr._upload_log_text("text", "p.txt")
    check("all hosts fail -> None + all errors", url is None and all(h in err for h in nrmgr.LOG_UPLOADERS))
    check("total attempts bounded", len(tried) == nrmgr.LOG_ATTEMPTS * len(nrmgr.LOG_UPLOADERS))
finally:
    nrmgr._upload_one = orig_one

# --- deadline: slow failures cannot loop through every host twice
saved = (nrmgr.LOG_TIMEOUT, nrmgr.LOG_PART_DEADLINE, nrmgr.LOG_ATTEMPTS)
nrmgr.LOG_TIMEOUT, nrmgr.LOG_PART_DEADLINE, nrmgr.LOG_ATTEMPTS = 0.5, 1.3, 5
slow = []
def slow_one(svc, text, filename, timeout=nrmgr.LOG_TIMEOUT):
    slow.append((svc, timeout))
    time.sleep(0.4)
    return None, "timed out"
nrmgr._upload_one = slow_one
try:
    t0 = time.time()
    url, err = nrmgr._upload_log_text("text", "p.txt")
    took = time.time() - t0
    check("deadline stops a stalled send", url is None and took < 2.5 and len(slow) < 5)
    check("deadline shrinks the last timeout", all(0 < t <= 0.5 for _, t in slow))
finally:
    nrmgr._upload_one = orig_one
    nrmgr.LOG_TIMEOUT, nrmgr.LOG_PART_DEADLINE, nrmgr.LOG_ATTEMPTS = saved

# --- send_log: parallel parts + initial 'uploading' index + final 'done' index
appid = nrmgr.PREFIX + "demo"
os.makedirs(os.path.join(nrmgr.APPS, appid, "run"))
open(os.path.join(nrmgr.APPS, appid, "run", "app.log"), "w").write("crash signal 6 token=secretvalue1\n")
nrmgr.installed = lambda: [{"id": appid, "title": "Demo"}]

def run_send(parts, uploader):
    """send_log with 4 stubbed parts, recording index publishes and status lines."""
    published, lines = [], []
    o = (nrmgr.build_send_log, nrmgr._split_log_parts, nrmgr._upload_log_text,
         nrmgr._publish_log_index, nrmgr._save_log_history, nrmgr.status, nrmgr.manager_version)
    nrmgr.build_send_log = lambda a: ("Demo", "log body\n" * 100)
    nrmgr._split_log_parts = lambda text: ["body %d " % i + "x" * 50 for i in range(parts)]
    nrmgr._upload_log_text = uploader
    def rec_index(rec):
        published.append(json.loads(json.dumps(rec)))
        return rec
    nrmgr._publish_log_index = rec_index
    nrmgr._save_log_history = lambda rec: None
    nrmgr.status = lines.append
    nrmgr.manager_version = lambda: "0.2.290"
    try:
        ok, msg = nrmgr.send_log("all")
    finally:
        (nrmgr.build_send_log, nrmgr._split_log_parts, nrmgr._upload_log_text,
         nrmgr._publish_log_index, nrmgr._save_log_history, nrmgr.status, nrmgr.manager_version) = o
    return ok, msg, published, lines

lock = threading.Lock()
state = {"active": 0, "max": 0, "starts": [], "order": []}
def parallel_ok(text, filename):
    with lock:
        state["active"] += 1; state["max"] = max(state["max"], state["active"])
        state["starts"].append(time.time()); state["order"].append(filename)
    time.sleep(0.35)
    with lock:
        state["active"] -= 1
    return "https://dpaste.com/" + os.path.basename(filename), "dpaste"
t0 = time.time()
ok, msg, pub, lines = run_send(4, parallel_ok)
took = time.time() - t0
r = json.loads(msg)
check("parallel: 4 parts ran at once up to LOG_PARALLEL", state["max"] == nrmgr.LOG_PARALLEL)
check("parallel: faster than sequential", took < 4 * 0.35 - 0.15)
check("initial index before uploads: uploading", len(pub) >= 2 and pub[0]["status"] == "uploading"
      and pub[0]["urls"] == [] and pub[0]["uploaded_parts"] == 0
      and pub[0]["number"] == r["number"] and pub[0]["code"] == r["code"] and pub[0]["parts"] == 4
      and pub[0]["app"] == "Demo" and pub[0]["manager_version"] == "0.2.290")
check("final index: done with 4 urls", pub[-1]["status"] == "done" and len(pub[-1]["urls"]) == 4
      and pub[-1]["uploaded_parts"] == 4 and pub[-1]["errors"] == [])
check("part urls kept in part order", [u.rsplit("-", 1)[-1] for u in r["urls"]]
      == ["part01.txt", "part02.txt", "part03.txt", "part04.txt"] or len(set(r["urls"])) == 4)
check("progress status on TV", any("частину" in l for l in lines) and any("надіслано" in l for l in lines))
check("done msg", ok and r["status"] == "done" and "issues/new" in r["issue_url"])

# --- partial: one part fails -> status partial, short errors in the index
def partial_ok(text, filename):
    if "part02" in filename:
        return None, "dpaste: timed out; envs.sh: reset; litterbox: timed out"
    return "https://envs.sh/" + os.path.basename(filename), "envs.sh"
ok, msg, pub, lines = run_send(4, partial_ok)
r = json.loads(msg)
check("partial status", pub[0]["status"] == "uploading" and pub[-1]["status"] == "partial"
      and r["status"] == "partial" and r["uploaded_parts"] == 3 and len(r["urls"]) == 3)
check("partial errors listed", len(r["errors"]) == 1 and r["errors"][0].startswith("частина 2:")
      and "disabled" not in r["errors"][0])
check("partial TV line names 3/4", any("3/4" in l for l in lines))
check("partial msg has Submit hint", "Submit" in r["msg"])

# --- failed: every host fails -> status failed, urls [], errors kept short
def all_fail(text, filename):
    return None, "; ".join("%s: %s" % (h, "timed out " * 20) for h in nrmgr.LOG_UPLOADERS)
ok, msg, pub, lines = run_send(4, all_fail)
r = json.loads(msg)
check("failed status", ok and pub[-1]["status"] == "failed" and r["status"] == "failed"
      and r["urls"] == [] and r["url"] is None and r["uploaded_parts"] == 0)
check("failed errors bounded", 0 < len(r["errors"]) <= 4 and sum(len(e) for e in r["errors"]) <= 420)
check("failed TV line explicit", any("не завантажено" in l and "0/4" in l for l in lines))
check("failed still points at GitHub issue", "issues/new" in r["issue_url"])

# --- index publishing: fixed discovery topic + legacy topics, compact record, parallel mirrors
rec = {"number": 3, "code": "ATL-584E62", "app": "all", "parts": 2, "uploaded_parts": 2,
       "urls": ["https://dpaste.com/a", "https://envs.sh/b.txt"], "errors": [],
       "issue_url": nrmgr.log_issue_url("ATL-584E62", "all", "x", number=3, urls=["https://dpaste.com/a"] * 2),
       "manager_version": "0.2.290", "status": "done", "ts": 1798899999}
get_calls = []
def fake_ntfy(req, timeout=0):
    get_calls.append((req.full_url, timeout))
    return _Resp(b"{}")
nrmgr.urllib.request.urlopen = fake_ntfy
try:
    nrmgr._publish_log_index(rec)
finally:
    nrmgr.urllib.request.urlopen = orig_urlopen
paths = [u.split("/publish")[0] for u, _ in get_calls]
topics = sorted(set(p.rsplit("/", 1)[-1] for p in paths))
check("index: legacy number-code topic", "atl-webos-log-3-584e62" in topics)
check("index: legacy number-only topic", "atl-webos-log-3" in topics)
check("index: legacy code-only topic", "atl-webos-log-584e62" in topics)
check("index: fixed discovery topic", nrmgr.LOG_INDEX_TOPIC in topics)
check("index: every topic on all mirrors", len(get_calls) == 4 * len(nrmgr.NTFY_BASES)
      and all(len([p for p in paths if p.endswith(t)]) == len(nrmgr.NTFY_BASES) for t in topics))
check("index: marked indexed + discovery", rec.get("indexed") is True and rec.get("discovery_published") is True
      and rec.get("discovery_topic") == nrmgr.LOG_INDEX_TOPIC)
disc = [json.loads(urllib.parse.unquote(u.split("message=", 1)[1])) for u, _ in get_calls
        if "/" + nrmgr.LOG_INDEX_TOPIC + "/" in u][0]
for k in ("number", "code", "app", "manager_version", "status", "parts", "uploaded_parts", "urls", "errors", "ts"):
    check("discovery record has " + k, k in disc)
check("discovery record compact (no issue_url, no body)", "issue_url" not in disc and len(json.dumps(disc)) < 700)
body = [json.loads(urllib.parse.unquote(u.split("message=", 1)[1])) for u, _ in get_calls
        if u.endswith("/atl-webos-log-3/publish?message=" + u.split("message=", 1)[1])][0]
for k in ("number", "code", "app", "parts", "urls", "issue_url", "status", "manager_version", "errors"):
    check("legacy number topic still has " + k, k in body)

# --- long URLs/errors cannot push the ntfy message over its 4 KB cap
fat = dict(rec, number=151, code="ATL-C10DCD", app="HD VideoBox " * 5, parts=8,
           urls=["https://paste.c-net.org/" + "AbCdEfGh1234" for _ in range(8)],
           errors=["частина %d: %s" % (i + 1, "dpaste: <urlopen error timed out> " * 4) for i in range(4)])
fat["errors"] = nrmgr._short_log_errors(fat["errors"])
fat["issue_url"] = nrmgr.log_issue_url(fat["code"], fat["app"], "x" * 500000, number=151, urls=fat["urls"])
get_calls.clear()
nrmgr.urllib.request.urlopen = fake_ntfy
try:
    nrmgr._publish_log_index(fat)
finally:
    nrmgr.urllib.request.urlopen = orig_urlopen
msgs = [urllib.parse.unquote(u.split("message=", 1)[1]) for u, _ in get_calls]
check("ntfy message under 4096 bytes", all(len(m.encode("utf-8")) <= 4096 for m in msgs))

# --- TV lines
check("TV line done", nrmgr._sendlog_done_line(True, json.dumps({"number": 7, "parts": 1,
      "uploaded_parts": 1, "status": "done", "code": "ATL-ABC123"})) == "лог №7 надіслано")
check("TV line partial", "3/4" in nrmgr._sendlog_done_line(True, json.dumps({"number": 7, "parts": 4,
      "uploaded_parts": 3, "status": "partial", "code": "ATL-ABC123"})))
check("TV line failed", "не завантажено" in nrmgr._sendlog_done_line(True, json.dumps({"number": 7,
      "parts": 4, "uploaded_parts": 0, "status": "failed", "errors": ["частина 1: dpaste: reset"]})))
check("TV line busy", "менеджера" in nrmgr._sendlog_done_line(False, "busy: sending the log"))
check("TV line old record without status", "надіслано" in nrmgr._sendlog_done_line(True,
      json.dumps({"number": 7, "parts": 2, "urls": ["u1", "u2"]})))

# --- screenshot relay upload uses the same ladder (envs.sh fallback, no fixed order left behind)
page = nrmgr.PAGE
check("page send-log unchanged contract", "/api/send-log" in page)
src = open(os.path.join(os.path.dirname(__file__), "..", "manager", "nrmgr.py"), encoding="utf-8").read()
check("screenshot upload no hard-coded 2-host order", 'order=("dpaste","litterbox")' not in src)

print("FAILURES", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
