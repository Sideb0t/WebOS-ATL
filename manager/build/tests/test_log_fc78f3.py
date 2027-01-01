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
# issue title only simple number; ATL code + all full-log parts in body, no excerpt
url=nrmgr.log_issue_url("ATL-FC78F3","HD VideoBox","SECRET-EXCERPT-MUST-NOT-APPEAR",number=7,
                        urls=["https://litter.catbox.moe/p1.txt","https://litter.catbox.moe/p2.txt"])
q=urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
check("issue title number only", q["title"][0]=="7")
check("issue body code+parts", "ATL-FC78F3" in q["body"][0] and "p1.txt" in q["body"][0] and "p2.txt" in q["body"][0])
check("issue body no truncated excerpt", "SECRET-EXCERPT" not in q["body"][0])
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
# complete, no tails/truncation: first and last lines of a long log both present
open(os.path.join(run,"app.log"),"w").write("FIRST-LINE\n"+"x\n"*5000+"LAST-LINE\n")
open(os.path.join(nrmgr.RUN,"nrmgr.log"),"w").write("MANAGER-FIRST\nMANAGER-LAST\n")
nrmgr.LOG=os.path.join(nrmgr.RUN,"nrmgr.log")
_,full=nrmgr.build_send_log("all")
check("full all apps no truncation", all(x in full for x in ("FIRST-LINE","LAST-LINE","MANAGER-FIRST","MANAGER-LAST")))
parts=nrmgr._split_log_parts(full,1000)
check("parts join complete", "".join(parts)==full and len(parts)>1)
# persistent simple numbering 1,2,3
check("log numbers sequence", [nrmgr._next_log_number() for _ in range(3)]==[1,2,3])
atlfix=(ROOT/"native/atlfix/atlfix.c").read_text()
check("machine-id stat64/faccessat", all(x in atlfix for x in ('__asm__("stat64")','__asm__("lstat64")','__asm__("faccessat")')))
patch=(ROOT/"runtime-build/patchset/atl/zzzz9999-tv32-fork-merged-delta-external-launch-identity-peer-players.patch").read_text()
check("toast pub first once", "luna-send-pub" in patch and "logged once" in patch)
rep=(ROOT/"manager/build/manager/report.py").read_text()
check("causes webview134/toast", "helper exited with 134" in rep and "Permission denied" in rep)
print("FAILURES",fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
