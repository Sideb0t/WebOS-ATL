#!/usr/bin/env python3
"""TV remote self-update + send-log tails + web-update progress + SDK floor (2026-12-18)."""
import os

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
fails = 0


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8", errors="replace") as f:
        return f.read()


nrmgr = read("manager", "build", "manager", "nrmgr.py")
nrui = read("manager", "build", "manager", "nrui.c")
check("manager writes selfupdate.txt for TV", '"selfupdate.txt"' in nrmgr)
check("tv update loop polls req", "tv_update_loop" in nrmgr and "selfupdate-install.req" in nrmgr)
check("tv update uses same verified install", "work(self_update_install, True)" in nrmgr)
check("status tells remote OK", "натисни OK на пульті" in nrmgr)
check("send-log manager complete", "_full_log_file(LOG" in nrmgr)
check("send-log bridge complete", "launch-bridge.log" in nrmgr and "_complete_app_log" in nrmgr)
check("send-log no truncation", "tail=10**9" in nrmgr and "_split_log_parts" in nrmgr)
check("web update progress status", "оновлення застосунку: відкриваю сторінку" in nrmgr)
check("web update error status", "оновлення застосунку не вдалося" in nrmgr)
check("nrui update banner", "Доступне оновлення ATL WebOS" in nrui and "натисни OK" in nrui)
check("nrui writes install req", "selfupdate-install.req" in nrui)
check("nrui focuses banner once", "upd_seen" in nrui and "gtk_widget_grab_focus(upd_b)" in nrui)
sdk = read("runtime-build", "patchset", "atl",
           "zzzz9999-tv32-fork-merged-delta-external-launch-identity-peer-players.patch")
check("sdk floor 21 patch", "VERSION_CODES.LOLLIPOP" in sdk)
print("FAILURES:", fails)
raise SystemExit(1 if fails else 0)
