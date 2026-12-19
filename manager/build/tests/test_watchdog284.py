#!/usr/bin/env python3
"""284: watchdog activities must not use bare smart {interval:'1m'}.

Smart intervals are only allowed in multiples of days, 1/3/6/12h and
5/10/15m (Activity Manager Schedule data type), so '1m' smart is invalid
and the activity likely never fired - the manager was not revived after
the 283 self-update. The 1-minute repeat is now precise
(precise + local start ~now+70s + interval + local) in all four arming
places, plus a valid smart '5m' fallback activity per watchdog (same
callback, which completes with restart:true for either activity).
Synthetic: source assertions + actually running the schedule helpers.
"""
import os, re, subprocess, sys, time
base = os.path.join(os.path.dirname(__file__), "..", "manager")
svc = open(os.path.join(base, "service", "service.js")).read()
clean = open(os.path.join(base, "clean", "service.js")).read()
nrmgr = open(os.path.join(base, "nrmgr.py")).read()
fails = []
def check(name, cond):
    print(("ok  " if cond else "FAIL"), name)
    if not cond: fails.append(name)

# no bare smart 1m schedule left anywhere (comments may mention it)
for name, src in (("manager svc", svc), ("clean svc", clean), ("nrmgr", nrmgr)):
    code = "\n".join(l for l in src.splitlines()
                     if not l.strip().startswith(("//", "#")) and "smart" not in l)
    check(name + ": no bare 1m schedule",
          "schedule: { interval: '1m' }" not in code
          and '"schedule":{"interval":"1m"}' not in code)

# precise helper in both services, used for the primary activity
for name, src in (("manager svc", svc), ("clean svc", clean)):
    check(name + ": preciseSchedule helper", "function preciseSchedule()" in src)
    check(name + ": precise 1m local", "precise: true, start: start, interval: '1m', local: true" in src)
    check(name + ": start is now+70s", "Date.now() + 70000" in src)
    check(name + ": primary uses preciseSchedule", "schedule: preciseSchedule()" in src)
    check(name + ": 5m smart fallback", "schedule: { interval: '5m' }" in src)
check("manager svc fallback name", "ID + '.autostart5'" in svc)
check("clean svc fallback name", "'webosatl-manager-watchdog5'" in clean)
# same callback for primary and fallback, complete(restart:true) covers both
check("manager svc same callback x2", svc.count("luna://' + ID + '/autostart'") == 2)
check("clean svc same callback x2", clean.count("luna://' + ID + '/watchdog'") == 2)
for name, src in (("manager svc", svc), ("clean svc", clean)):
    check(name + ": callback completes restart:true",
          "activitymanager/complete" in src and "restart: true" in src)
# create replies still logged in full, with the schedule that was sent
check("manager svc logs arm reply", "alog('arm activity '" in svc and "JSON.stringify(r.payload" in svc)
check("clean svc logs arm reply", "log('create watchdog activity '" in clean and "wdLog('arm watchdog activity '" in clean)

# nrmgr: precise helper + 2 precise + 2 fallback activities, full log
check("nrmgr precise helper", "def _precise_schedule():" in nrmgr)
check("nrmgr precise shape", '{"precise":True,"start":start,"interval":"1m","local":True}' in nrmgr)
check("nrmgr start now+70 local", 'time.localtime(time.time()+70)' in nrmgr
      and '"%Y-%m-%d %H:%M:%S"' in nrmgr)
check("nrmgr two precise activities", nrmgr.count('"schedule":_precise_schedule()') == 2)
check("nrmgr two 5m fallbacks", nrmgr.count('"schedule":{"interval":"5m"}') == 2)
check("nrmgr fallback names", ".service.autostart5" in nrmgr and "webosatl-manager-watchdog5" in nrmgr)
check("nrmgr logs create reply", 'log("watchdog activity create"' in nrmgr)

# run the JS helper for real: start must parse and be ~70s ahead, local format
for name, src in (("manager svc", svc), ("clean svc", clean)):
    m = re.search(r"function preciseSchedule\(\) \{.*?\n\}", src, re.S)
    out = subprocess.run(["node", "-e", m.group(0) + "\nconsole.log(JSON.stringify(preciseSchedule()));"],
                         capture_output=True, text=True)
    import json
    s = json.loads(out.stdout) if out.returncode == 0 else {}
    t = time.mktime(time.strptime(s.get("start", ""), "%Y-%m-%d %H:%M:%S")) if s else 0
    check(name + ": JS schedule runs, start ~now+70s",
          s.get("precise") is True and s.get("interval") == "1m" and s.get("local") is True
          and 55 < t - time.time() < 85)

# run the Python helper for real (extracted, nrmgr import has side effects)
m = re.search(r"def _precise_schedule\(\):.*?\n(?=\ndef )", nrmgr, re.S)
ns = {"time": time}
exec(m.group(0), ns)
s = ns["_precise_schedule"]()
t = time.mktime(time.strptime(s["start"], "%Y-%m-%d %H:%M:%S"))
check("nrmgr: py schedule runs, start ~now+70s",
      s["precise"] is True and s["interval"] == "1m" and s["local"] is True
      and 55 < t - time.time() < 85)

sys.exit(1 if fails else 0)
