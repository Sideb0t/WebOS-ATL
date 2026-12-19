#!/usr/bin/env python3
"""Big «Підключити Muse» TV button (remote OK, PIN big, no typing) + SSAP screen limit."""
import json, os, sys, tempfile
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
sys.path.insert(0, os.path.join(ROOT, "manager", "build", "manager"))
import nrmgr
fails = []
def check(n, c):
    print(("ok  " if c else "FAIL"), n)
    if not c: fails.append(n)

src = open(os.path.join(ROOT, "manager/build/manager/nrmgr.py"), encoding="utf-8").read()
nrui = open(os.path.join(ROOT, "manager/build/manager/nrui.c"), encoding="utf-8").read()
for tok in ("Підключити помічника — натисни OK", "claude-connect.req", "button.claude",
            "claudepin", "on_claude", "refresh_claude", "PIN помічника: %s"):
    check("nrui " + tok, tok in nrui)
for tok in ("relay_enable_tv", "tv_claude_loop", "claude-relay.txt", "bigbtn", "pinbig",
            "inputmode=numeric", "getPowerState", "Межа чесно"):
    check("nrmgr " + tok, tok in src)
check("no relay PIN input", "relaypin" not in src)
check("no PIN typing required", "Невірний PIN" not in src)
check("relay bases not ntfy.sh", all("ntfy.sh" not in b for b in nrmgr.NTFY_BASES) and "ntfy.adminforge.de" in nrmgr.NTFY_BASES[0])
check("fullscreen screen", "tvFull" in src and "requestFullscreen" in src and "На весь екран" in src)
check("no Muse in page", "Muse" not in nrmgr.PAGE)
check("log index by number only", '"atl-webos-log-%s"%rec["number"]' in src)

# TV OK toggles relay: enable -> PIN big + fresh token; press again -> revoked.
tmp = tempfile.mkdtemp()
nrmgr.RUN = tmp
nrmgr._relay_path = lambda: os.path.join(tmp, "claude-relay.json")
nrmgr.status = lambda *a, **k: None
ok, msg = nrmgr.relay_enable_tv()
r = json.loads(msg)
check("tv ok enables", ok and nrmgr.relay_state()["enabled"])
check("pin 6 digits", len(r["pin"]) == 6 and r["pin"].isdigit())
check("token fresh on page", nrmgr.relay_state()["token"] == r["token"] and len(r["token"]) == 64)
check("tv state file pin", open(os.path.join(tmp, "claude-relay.txt")).read() == "on\t%s\n" % r["pin"])
ok, msg = nrmgr.relay_enable_tv()
check("tv ok again revokes", ok and not nrmgr.relay_state()["enabled"]
      and open(os.path.join(tmp, "claude-relay.txt")).read().startswith("off"))

# turnOnScreen denied by paired SSAP: allowed routes tried, honest limit, no false success.
nrmgr.tv_network = lambda: {"mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.68.54"}
calls = []
def ssap_denied(uri, payload=None, timeout=8):
    calls.append(uri)
    if "getPowerState" in uri: return {"state": "Screen Off"}
    raise OSError("403 turnOnScreen denied")
nrmgr.ssap_request = ssap_denied
nrmgr._ssap_button = lambda name: (_ for _ in ()).throw(OSError("pointer denied"))
nrmgr._luna_try = lambda uri, payload, timeout=8: (False, "denied")
ok, msg = nrmgr.tv_remote("wake_panel")
check("wake denied honest", not ok and "Межа чесно" in msg and "turnOnScreen" in msg
      and "фізичний пульт" in msg)
check("wake tried allowed ssap", any("getPowerState" in c for c in calls)
      and any("turnOnScreen" in c for c in calls)
      and any("system.launcher/launch" in c for c in calls))

# POWER button via SSAP wakes when state known off, verified by getPowerState.
state = {"on": False}
def ssap_power(uri, payload=None, timeout=8):
    if "getPowerState" in uri: return {"state": "Active" if state["on"] else "Screen Off"}
    if "turnOnScreen" in uri: raise OSError("403 denied")
    return {}
nrmgr.ssap_request = ssap_power
def press_power(name):
    assert name == "POWER"; state["on"] = True; return True
nrmgr._ssap_button = press_power
ok, msg = nrmgr.tv_remote("wake_panel")
check("wake via ssap power", ok and "Power через SSAP" in msg)
ok, msg = nrmgr.tv_remote("wake_panel")
check("wake already on", ok and "вже увімкнено" in msg)

print("FAILURES", len(fails)); sys.exit(1 if fails else 0)
