#!/usr/bin/env python3
"""285: watchdog foreground activities, owner-created activities, immediate
callback respond, launcher version marker, atomic prefs snapshot, future
heartbeat = alive.

Diagnosed causes (no TV needed):
1. background:true activities may be deferred/coalesced by Activity Manager.
2. nrmgr created the services' activities via luna-send-pub: creator/parent
   mismatch, tick may never reach the owner service.
3. Watchdog callbacks answered only after close+launch+20s verify.
4. Launchers without the prefs-snapshot block were never regenerated unless
   pre-machine-id (HD VideoBox kept forgetting its session).
5. Plain cp -f prefs snapshot could keep a truncated file over the good one.
6. A future heartbeat timestamp (clock jump back) read as dead.
Synthetic: source assertions + running the JS heartbeat and the shell
snapshot functions for real + launcher regeneration on a disposable app.
"""
import os, re, subprocess, sys, tempfile
from pathlib import Path
base = os.path.join(os.path.dirname(__file__), "..", "manager")
svc = open(os.path.join(base, "service", "service.js")).read()
clean = open(os.path.join(base, "clean", "service.js")).read()
nrmgr = open(os.path.join(base, "nrmgr.py")).read() + open(os.path.join(base, "assets", "launcher.sh")).read()
fails = []
def check(name, cond):
    print(("ok  " if cond else "FAIL"), name)
    if not cond: fails.append(name)

# 1. no background activity type anywhere; foreground+persist everywhere
for name, src in (("manager svc", svc), ("clean svc", clean)):
    check(name + ": no background:true", "background: true" not in src)
check("nrmgr: no background activity type", '"background":True' not in nrmgr)
check("manager svc: 2 foreground activities",
      svc.count("type: { foreground: true, persist: true }") == 2)
check("clean svc: 4 foreground activities (arm+retry+2 watchdog)",
      clean.count("type: { foreground: true, persist: true }") == 4)
# 284 schedules intact
for name, src in (("manager svc", svc), ("clean svc", clean)):
    check(name + ": precise 1m + smart 5m kept",
          "schedule: preciseSchedule()" in src and "schedule: { interval: '5m' }" in src)

# 2. nrmgr creates no activities; wakes owner services; services self-arm
check("nrmgr: no activitymanager/create", "activitymanager/create" not in nrmgr)
check("nrmgr wakes manager service arm + logs", ".service/arm" in nrmgr
      and 'log("autostart service arm wake"' in nrmgr)
check("nrmgr wakes clean watchdog + logs", ".clean.service/watchdog" in nrmgr
      and 'log("clean watchdog wake"' in nrmgr)
check("manager svc self-arms on start", "\narmAutostart();\n" in svc)
check("manager svc arm handler self-arms",
      "S.register('arm'" in svc and svc.count("armAutostart();") >= 2)
check("clean svc self-arms on start", "\narmWatchdog(null);\n" in clean)
check("clean svc arm handler self-arms", clean.count("armWatchdog(null);") >= 2)

# 3. callbacks respond immediately, work under hold, result logged
for name, src, reg, work, logfn in (
        ("manager svc", svc, "S.register('autostart'", "autostart(function", "alog('watchdog pass result"),
        ("clean svc", clean, "S.register('watchdog'", "watchdog(function", "wdLog('watchdog pass result")):
    block = src[src.index(reg):]
    block = block[:block.index("\n});")]
    check(name + ": hold before respond before work",
          block.index("hold(") < block.index("m.respond(") < block.index(work))
    check(name + ": result logged", logfn in block)
    check(name + ": complete restart:true kept", "restart: true" in block)

# 6. heartbeatAge: future timestamp counts as alive (run the real function)
m = re.search(r"function heartbeatAge\(\) \{.*?\n\}", svc, re.S)
js = ("var fs = { readFileSync: function () { return String(Math.floor(Date.now()/1000) + 3600); } };\n"
      "var RUN = '/nonexistent/';\n" + m.group(0) +
      "\nvar age = heartbeatAge(); console.log(age);"
      "\nif (!(age >= 0 && age < 90)) process.exit(1);")
out = subprocess.run(["node", "-e", js], capture_output=True, text=True)
check("heartbeatAge future = alive (age " + out.stdout.strip() + ")", out.returncode == 0)
check("clean wdHeartbeatFresh future = alive", "age < 0 || age < 90" in clean)

# 4+5. launcher marker, regeneration, atomic snapshot: import nrmgr like
# test_startup does, on a disposable app folder
sys.path.insert(0, base)
import nrmgr as mod
check("marker constant matches RUN_SH",
      mod.LAUNCHER_MARKER.decode() in mod.RUN_SH and b"289" in mod.LAUNCHER_MARKER)
with tempfile.TemporaryDirectory() as td:
    mod.APPS = mod.RUN = mod.WORK = td
    app = mod.PREFIX + "test285"
    d = Path(td) / app
    (d / "bin").mkdir(parents=True)
    prefs = d / "run/private/data/app.apk_/shared_prefs"
    prefs.mkdir(parents=True)
    (prefs / "session.xml").write_text("<map><string name=\"s\">keep-me</string></map>\n")
    launcher = d / "bin/run.sh"
    # a launcher with machine-id but without the prefs-snapshot block and
    # without the version marker (the HD VideoBox case)
    stale = (mod.RUN_SH.replace("@MANAGER@", mod.MANAGER_ID)
             .replace(mod.LAUNCHER_MARKER.decode() + "\n", "")
             .replace("prefs-snapshot", "prefs-old"))
    assert "ATL_MACHINE_ID_FILE" in stale and "prefs-snapshot" not in stale
    assert mod.LAUNCHER_MARKER.decode() not in stale
    launcher.write_text(stale)
    check("stale launcher regenerated", mod.upgrade_launcher_stamp(app))
    new = launcher.read_text()
    check("regenerated has snapshot block + marker",
          "prefs-snapshot" in new and mod.LAUNCHER_MARKER.decode() in new
          and "snap_prefs" in new)
    check("regenerated equals current template",
          new == mod.RUN_SH.replace("@MANAGER@", mod.MANAGER_ID))
    check("app data preserved",
          (prefs / "session.xml").read_text() == "<map><string name=\"s\">keep-me</string></map>\n")
    check("second upgrade is a no-op", not mod.upgrade_launcher_stamp(app))
    subprocess.run(["sh", "-n", str(launcher)], check=True)
    check("regenerated launcher parses as sh", True)

    # 5. run the real shell snapshot functions: valid replaces atomically,
    # truncated never overwrites the good snapshot, no tmp left behind
    fns = mod.RUN_SH[mod.RUN_SH.index("xml_ok() {"):mod.RUN_SH.index("mkdir -p \"$R/prefs-snapshot\" \"$P/data")]
    root = Path(td) / "snap"
    (root / "run").mkdir(parents=True)
    sp = root / "private/data/app.apk_/shared_prefs"
    sp.mkdir(parents=True)
    (sp / "a.xml").write_text("<?xml version='1.0' encoding='utf-8' ?>\n<map><string name=\"s\">v1</string></map>\n")
    script = ("R=%s; P=%s; o() { echo \"LOG $*\"; }\n" % (root / "run", root / "private")
              + fns + "\nsnap_prefs test1\n")
    out = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    snap = root / "run/prefs-snapshot/a.xml"
    check("snapshot saved + logged with bytes",
          out.returncode == 0 and snap.exists() and "a.xml" in out.stdout
          and "bytes" in out.stdout and "v1" in snap.read_text())
    (sp / "a.xml").write_text("<map><string name=\"s\">truncated")  # mid-rewrite
    out = subprocess.run(["sh", "-c", script.replace("test1", "test2")],
                         capture_output=True, text=True)
    check("truncated prefs do not overwrite good snapshot",
          "v1" in snap.read_text() and "skipped a.xml" in out.stdout)
    check("no tmp files left", not list((root / "run/prefs-snapshot").glob("*.tmp.*")))
    (sp / "a.xml").write_text("<?xml version='1.0' ?>\n<map><string name=\"s\">v2</string></map>\n")
    out = subprocess.run(["sh", "-c", script.replace("test1", "test3")],
                         capture_output=True, text=True)
    check("valid newer prefs replace snapshot", "v2" in snap.read_text())

# snapshot call sites: watcher, close, normal exit; no plain cp of prefs left
check("snap_prefs call sites", nrmgr.count("snap_prefs running") == 1
      and nrmgr.count("snap_prefs close") == 1 and nrmgr.count("snap_prefs exit") == 1)
check("no plain cp prefs snapshot left",
      'cp -f "$P"/data/app.apk_/shared_prefs/*.xml "$R/prefs-snapshot/"' not in nrmgr)
check("restore validates + atomic", "restore skipped" in nrmgr and 'tmp="$df.tmp.$$"' in nrmgr)

sys.exit(1 if fails else 0)
