#!/usr/bin/env python3
"""Self-update from GitHub releases + one-tap send-log (redacted, opt-in auto default off)."""
import json, os, sys, tempfile, urllib.parse
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import nrmgr

fails = []
def check(name, cond):
    print(("ok  " if cond else "FAIL"), name)
    if not cond: fails.append(name)

tmp = tempfile.mkdtemp()
nrmgr.APPS = os.path.join(tmp, "apps"); nrmgr.RUN = os.path.join(tmp, "run")
nrmgr.WORK = os.path.join(tmp, "work"); nrmgr.GENERAL = os.path.join(nrmgr.RUN, "general.conf")
os.makedirs(nrmgr.APPS); os.makedirs(nrmgr.RUN); os.makedirs(nrmgr.WORK)

# --- release parsing: prereleases, digest, newest first
rel = [{"tag_name": "v0.2.249", "draft": False, "prerelease": True,
        "html_url": "https://github.com/Sideb0t/WebOS-ATL/releases/tag/v0.2.249",
        "assets": [{"name": "io.github.sarahahzub.webosatl.manifest.json", "size": 661},
                   {"name": "io.github.sarahahzub.webosatl_0.2.249_arm.ipk", "size": 114000000,
                    "digest": "sha256:" + "a" * 64,
                    "browser_download_url": "https://example.invalid/x.ipk"}]}]
st = nrmgr.parse_github_releases(rel, "0.2.248")
check("update detected", st["update"] and st["latest"] == "0.2.249")
check("digest parsed", st["sha256"] == "a" * 64 and st["size"] == 114000000)
check("same version no update", not nrmgr.parse_github_releases(rel, "0.2.249")["update"])
check("no ipk asset", nrmgr.parse_github_releases([{"tag_name": "v9", "assets": []}], "0.2.248").get("error"))
check("install needs confirm", nrmgr.self_update_install(False)[0] is False)

# --- log text: redaction + issue fallback
appid = nrmgr.PREFIX + "demo"
os.makedirs(os.path.join(nrmgr.APPS, appid, "run"))
open(os.path.join(nrmgr.APPS, appid, "run", "app.log"), "w").write(
    "start token=supersecretvalue123 mail me@example.com ip 192.168.1.50\ncrash signal 6\n")
nrmgr.installed = lambda: [{"id": appid, "title": "Demo"}]
title, text = nrmgr.build_send_log(appid)
check("log redacted", "supersecretvalue123" not in text and "me@example.com" not in text
      and "192.168.1.50" not in text)
url = nrmgr.log_issue_url("ATL-ABC123", title, text * 50)
q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
check("issue url prefilled+truncated", "ATL-ABC123" in q["title"][0] and len(url) < 9000)

# --- send_log: upload success and failure both return code+issue
# unit test: no real ntfy index publish here (it would post fake "Demo" logs to the public topics,
# including the fixed discovery topic atl-webos-logs-index; the index is covered by its own test below)
_publish_index = nrmgr._publish_log_index
nrmgr._publish_log_index = lambda rec: rec
nrmgr._upload_log_text = lambda text, fn: ("https://litter.catbox.moe/abc.txt", "litterbox")
ok, msg = nrmgr.send_log(appid)
r = json.loads(msg)
check("send ok code+url", ok and r["code"].startswith("ATL-") and r["url"].endswith("abc.txt")
      and "issues/new" in r["issue_url"])
nrmgr._upload_log_text = lambda text, fn: (None, "litterbox: down")
ok, msg = nrmgr.send_log(appid)
r = json.loads(msg)
check("send fallback issue", ok and r["url"] is None and "Submit" in r["msg"])
nrmgr._publish_log_index = _publish_index

# --- auto toggle default off; on -> sends once per crashed run
check("logsend default off", nrmgr.read_general()["logsend"] == "off")
sent = []
check("auto off sends nothing", nrmgr.auto_logsend_once(sender=lambda i: sent.append(i)) == 0 and not sent)
nrmgr.set_general(logsend="on")
check("logsend persists", nrmgr.read_general()["logsend"] == "on")
open(os.path.join(nrmgr.APPS, appid, "run", "runs.log"), "w").write(
    json.dumps({"ev": "start", "t": 100, "up": 10}) + "\n" +
    json.dumps({"ev": "end", "t": 102, "up": 12, "how": "crashed (signal 6 SIGABRT)", "rc": -6}) + "\n")
n = nrmgr.auto_logsend_once(sender=lambda i: sent.append(i))
check("auto on sends crash once", n == 1 and sent == [appid])
check("auto does not resend", nrmgr.auto_logsend_once(sender=lambda i: sent.append(i)) == 0)
nrmgr.set_general(logsend="off")


# --- shared download: GitHub-style 302/308 redirect to a signed asset host path, progress, errors
import http.server, threading, hashlib
PAYLOAD = b"IPKDATA" * 300000  # ~2.1 MB
class _H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path == "/releases/download/v0.2.248/app.ipk":
            self.send_response(302); self.send_header("Location", "/signed/asset?sig=secret"); self.end_headers()
        elif self.path == "/old.ipk":
            self.send_response(308); self.send_header("Location", "/signed/asset?sig=secret"); self.end_headers()
        elif self.path.startswith("/signed/asset"):
            rng = self.headers.get("Range", "")
            start = int(rng.split("=")[1].rstrip("-")) if rng else 0
            body = PAYLOAD[start:]
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()
srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_address[1]
for path in ("/releases/download/v0.2.248/app.ipk", "/old.ipk"):
    out = os.path.join(tmp, "dl.ipk")
    n, digest = nrmgr._download_file(base + path, out, 400 << 20, "IPK")
    check("redirect download " + path, n == len(PAYLOAD)
          and digest == hashlib.sha256(PAYLOAD).hexdigest()
          and open(out, "rb").read() == PAYLOAD)
try:
    nrmgr._download_file(base + "/nope.ipk", os.path.join(tmp, "x.ipk"), 400 << 20, "IPK")
    check("404 ukrainian error", False)
except ValueError as e:
    check("404 ukrainian error", "HTTP 404" in str(e) and "сервер відмовив" in str(e))
srv.shutdown()

# --- UI wiring present
page = nrmgr.PAGE
for needle in ("selfupd", "Оновити одним тапом", "Надіслати лог", "Авто-лог",
               "/api/self-update-install", "/api/send-log"):
    check("page has " + needle, needle in page)


# log index: number+code finds parts without submitted issue (log No3 ATL-584E62)
check("index topic", nrmgr._log_index_topic(3,"ATL-584E62")=="atl-webos-log-3-584e62")
iu=nrmgr.log_issue_url("ATL-584E62","all","x",number=3,urls=["https://litter.catbox.moe/a.txt"]*6)
check("issue title number only", "title=3" in iu)
rec={"number":3,"code":"ATL-584E62","app":"all","parts":6,"urls":["u%d"%i for i in range(6)],"issue_url":iu}
orig=nrmgr.urllib.request.urlopen
class _R:
 def read(self,n=-1): return b"{}"
 def __enter__(self): return self
 def __exit__(self,*a): pass
nrmgr.urllib.request.urlopen=lambda req,timeout=0:_R()
try: nrmgr._publish_log_index(rec)
finally: nrmgr.urllib.request.urlopen=orig
check("indexed", rec.get("indexed") is True and rec["index_url"].endswith("atl-webos-log-3/json?poll=1"))
nrmgr._save_log_history(rec)
check("history by number", any(h["number"]==3 and len(h["urls"])==6 for h in nrmgr.log_history()))
check("page all part links", "частина '+(i+1)" in page)


# one-time opt-in: first update asks only, accept -> auto sends number only, decline never asks
sent=[]
def fake_sender(appid): sent.append(appid); return True, json.dumps({"number":7})
nrmgr._optin_save({"asked":False,"pending":"","last_version":"0.2.1"})
nrmgr.set_general(logsend="off")
check("optin pending no send", nrmgr.auto_logsend_once(fake_sender)==0 and not sent and nrmgr.autolog_state()["pending"])
ok,msg=nrmgr.autolog_optin(True)
check("optin accept enables", ok and nrmgr.autolog_state()["enabled"] and nrmgr.autolog_state()["asked"])
nrmgr._optin_save({"asked":True,"pending":"","last_version":"0.2.1"})
check("auto after update sends", nrmgr.auto_logsend_once(fake_sender)==1 and sent==["all"])
check("auto update once", nrmgr.auto_logsend_once(fake_sender)==0)
nrmgr.autolog_optin(False); nrmgr._optin_save({"asked":True,"pending":"","last_version":"0.2.1"})
check("decline no send no ask", nrmgr.auto_logsend_once(fake_sender)==0 and not nrmgr.autolog_state()["pending"])
check("page optin banner", "autologCard" in page and "/api/autolog-optin" in page)


# normal close: baseline first, next close sends per-app immediately
sent2=[]; nrmgr.set_general(logsend='on')
open(os.path.join(nrmgr.APPS, appid, "run", "runs.log"), "a").write(
    json.dumps({"ev":"start","t":200,"up":20})+"\n"+json.dumps({"ev":"end","t":210,"up":30,"how":"closed","rc":0})+"\n")
check("normal close sends per-app", nrmgr.auto_logsend_once(sender=lambda i: sent2.append(i) or (True,json.dumps({"number":8})))==1 and sent2==[appid])
check("normal close once", nrmgr.auto_logsend_once(sender=lambda i: sent2.append(i))==0)


# Muse relay: TV OK consent (PIN big, no typing), HMAC only, replay/stale/unauth rejected
import hmac as _hm, hashlib as _hl
ok,msg=nrmgr.relay_enable_tv(); tok=json.loads(msg)["token"]; pin=json.loads(msg)["pin"]
check("relay pin big no typing", len(pin)==6 and pin.isdigit())
check("relay enabled token", ok and len(tok)==64 and nrmgr.relay_state()["enabled"])
env={"cmd":"status","args":{},"ts":int(__import__("time").time()),"nonce":"n1"}
env["sig"]=_hm.new(tok.encode(),nrmgr._relay_canon(env),_hl.sha256).hexdigest()
check("relay hmac ok", nrmgr.relay_verify(env,tok,[])[0])
check("relay replay rejected", not nrmgr.relay_verify(env,tok,["n1"])[0])
bad=dict(env,nonce="n2",sig="0"*64)
check("relay unauth rejected", not nrmgr.relay_verify(bad,tok,[])[0])
check("relay shell not allowed", not nrmgr.relay_verify(dict(env,cmd="shell",nonce="n3"),tok,[])[0])
nrmgr.relay_revoke()
check("relay revoked", not nrmgr.relay_state()["enabled"])
check("page relay card", "relayCard" in page and "Відкликати керування помічником" in page)

print("FAILURES", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
