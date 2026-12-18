#!/usr/bin/env python3
"""ATL-FC78F3: GitHub issue send-log + bridge/watcher/cbe visibility + toast/machine-id."""
import json, os, pathlib, sys, tempfile, urllib.parse
ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "manager/build/manager"))
import nrmgr, report
fails=[]
def check(n,c):
    print(("ok  " if c else "FAIL"),n)
    if not c: fails.append(n)
# strict redaction
out,_=report.redact("ghp_12345678901234567890 github_pat_12345678901234567890 Cookie: sid=abc123 Authorization: Bearer abcdefghij")
check("github tokens redacted", "ghp_" not in out and "github_pat_" not in out and "abc123" not in out)
# issue title exactly code, public warning, litter link
url=nrmgr.log_issue_url("ATL-FC78F3","HD VideoBox","token=supersecretvalue123","https://litter.catbox.moe/x.txt")
q=urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
check("issue title code", q["title"][0]=="ATL-FC78F3")
check("issue public+litter", "публічний" in q["body"][0] and "litter.catbox" in q["body"][0])
# watcher/bridge/cbe included
tmp=tempfile.mkdtemp(); nrmgr.APPS=os.path.join(tmp,"apps"); nrmgr.RUN=os.path.join(tmp,"run")
appid=nrmgr.PREFIX+"demo"; run=os.path.join(nrmgr.APPS,appid,"run")
os.makedirs(os.path.join(run,"cbe")); os.makedirs(nrmgr.RUN)
open(os.path.join(run,"app.log"),"w").write("start\n")
open(os.path.join(run,"watcher.log"),"w").write("launch bridge: request seen package=is.xyz.mpv\n")
open(os.path.join(run,"cbe","atlcbe.log"),"w").write("atlcbe CRASH helper\n")
open(os.path.join(nrmgr.RUN,"launch-bridge.log"),"w").write("launch peer FAILED target=x\n")
nrmgr.installed=lambda:[{"id":appid,"title":"Demo"}]
_,text=nrmgr.build_send_log(appid)
check("watcher included", "request seen package=is.xyz.mpv" in text)
check("bridge log included", "launch peer FAILED" in text)
check("cbe log included", "atlcbe CRASH" in text)
atlfix=(ROOT/"native/atlfix/atlfix.c").read_text()
check("machine-id stat64/faccessat", all(x in atlfix for x in ('__asm__("stat64")','__asm__("lstat64")','__asm__("faccessat")')))
patch=(ROOT/"runtime-build/patchset/atl/zz95134-tv32-toast-luna-send-pub-first.patch").read_text()
check("toast pub first once", "luna-send-pub" in patch and "logged once" in patch)
rep=(ROOT/"manager/build/manager/report.py").read_text()
check("causes webview134/toast", "helper exited with 134" in rep and "Permission denied" in rep)
print("FAILURES",fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
