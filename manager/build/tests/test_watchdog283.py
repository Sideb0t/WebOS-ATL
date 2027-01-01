#!/usr/bin/env python3
"""283: separate light watchdog service (permanent access) + VideoBox session.
Synthetic: source assertions for the two services and the launcher script."""
import os, sys
base = os.path.join(os.path.dirname(__file__), "..", "manager")
svc = open(os.path.join(base, "service", "service.js")).read()
clean = open(os.path.join(base, "clean", "service.js")).read()
nrmgr = open(os.path.join(base, "nrmgr.py")).read() + open(os.path.join(base, "assets", "launcher.sh")).read()
fails = []
def check(name, cond):
    print(("ok  " if cond else "FAIL"), name)
    if not cond: fails.append(name)

# watchdog close/launch must go through luna-send-pub (jailed bus denial)
check("manager svc luna-send-pub close", "lunaPub('luna://com.webos.applicationManager/dev/closeByAppId'" in svc)
check("manager svc luna-send-pub launch", "lunaPub('luna://com.webos.applicationManager/launch'" in svc)
check("clean svc luna-send-pub close", "lunaPub('luna://com.webos.applicationManager/dev/closeByAppId'" in clean)
check("clean svc luna-send-pub launch", "lunaPub('luna://com.webos.applicationManager/launch'" in clean)
# revival not gated on reading relay json from the jail
check("manager svc off-flag gate", "atl-watchdog-off" in svc and "claude-relay.json" not in svc)
check("clean svc off-flag gate", "atl-watchdog-off" in clean)
# separate light service arms itself + interval, no manager needed
check("clean svc self-arm", "armWatchdog(null);" in clean and "setInterval(function () { watchdog(null); }, 60000)" in clean)
check("manager wakes clean watchdog", "clean.service/watchdog" in nrmgr)
check("manager writes watchdog-off flag", "watchdog-off" in nrmgr)
# VideoBox session snapshot/restore/graceful close
check("prefs snapshot restore", "prefs-snapshot" in nrmgr and "restored from snapshot" in nrmgr)
check("prefs snapshot while running", "SNAP % 30" in nrmgr)
check("graceful close waits for flush", "i -lt 25" in nrmgr and "snapshot saved on close" in nrmgr)
sys.exit(1 if fails else 0)
