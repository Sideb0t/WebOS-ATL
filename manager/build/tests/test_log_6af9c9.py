#!/usr/bin/env python3
"""Log ATL-6AF9C9 (Manager 0.2.250) fix batch."""
import pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parents[3]
def read(*p): return (ROOT.joinpath(*p)).read_text()
fails = []
def check(name, cond):
    print(("ok  " if cond else "FAIL"), name)
    if not cond: fails.append(name)

nrmgr = read("manager/build/manager/nrmgr.py") + read("manager/build/manager/assets/launcher.sh")
launcher_only = read("manager/build/manager/assets/launcher.sh")
atlfix = read("native/atlfix/atlfix.c")
report = read("manager/build/manager/report.py")
patch = read("runtime-build/patchset/atl/zzzz9999-tv32-fork-merged-delta-external-launch-identity-peer-players.patch")

check("tcache guard", "glibc.malloc.tcache_count=0" in nrmgr)
check("prefs long repair", "atl_recovered_$t" in nrmgr and ".bak-long" in nrmgr and "data/app.apk_/shared_prefs" in nrmgr)
check("bridge watcher log", "launch-bridge.log" in nrmgr and "watcher started" in nrmgr)
check("bridge request seen", "request seen" in nrmgr)
check("watcher stderr kept", '>> "$R/watcher.log"' in nrmgr)
check("atlfix stat/access/openat64", all(x in atlfix for x in
      ('__asm__("access")', '__asm__("stat")', '__asm__("lstat")', '__asm__("openat64")')))
check("atlfix no access recursion", "SYS_faccessat" in atlfix)
check("atlfix loaded line", "atlfix: loaded, machine-id redirect" in atlfix)
check("report tcache", "tcache_thread_shutdown" in report)
check("report prefs long", "Map value without name" in report)
check("report pinning", "Certificate pinning failure" in report)
check("report device config", "missing required keys" in report)
check("patch bridge logging", "no visible peer matches" in patch)
patchset_atl = "".join(pathlib.Path(ROOT, "runtime-build/patchset/atl", f).read_text() for f in sorted(__import__("os").listdir(pathlib.Path(ROOT, "runtime-build/patchset/atl"))) if f.endswith(".patch"))
check("patch PM features", "getSystemAvailableFeatures" in patchset_atl)
check("patch PM libraries", "getSystemSharedLibraryNames" in patch)
sys.exit(1 if fails else 0)
