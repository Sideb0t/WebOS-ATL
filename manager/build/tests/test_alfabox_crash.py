#!/usr/bin/env python3
"""Synthetic tests for the HD AlfaBox crash fixes (2026-12-18, rc=255 packer exit):
report causes, launcher machine-id/locale/native-libs/exit diagnostics, atlfix redirect,
and the runtime patches (pthread wrappers, complete Build identity).
Run: python3 manager/build/tests/test_alfabox_crash.py"""
import os, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
sys.path.insert(0, os.path.join(ROOT, "manager", "build", "manager"))
import report  # noqa: E402

fails = 0


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8", errors="replace") as f:
        return f.read()


LOG = """\
xdp_portal_initable_new failed: Cannot spawn a message bus without a machine-id: Unable to load /var/lib/dbus/machine-id
W/[bionic_linker]( 8291): Could not read prelink_info_t structure for `/x/run/private/data/app.apk_/.ffv5ui/libzwn9p0trqx.so`
symbol may need to be wrapped: pthread_once
symbol may need to be wrapped: pthread_getspecific
symbol may need to be wrapped: pthread_key_delete
symbol may need to be wrapped: pthread_key_create
3617.73 ATL exited rc=255
"""
causes = " | ".join(c for c, _, _ in report.analyze(LOG))
check("report names the packer boundary", "packed/protected" in causes)
check("report names pthread wraps", "pthread_once/key" in causes)
check("report names machine-id", "machine-id" in causes)
check("report names rc=255 exit", "code 255" in causes)

nrmgr = (read("manager", "build", "manager", "nrmgr.py")
         + read("manager", "build", "manager", "assets", "launcher.sh")
         + read("manager", "build", "manager", "assets", "private-state.sh"))
check("launcher exports ATL_MACHINE_ID_FILE", "ATL_MACHINE_ID_FILE=" in nrmgr)
check("launcher validates machine-id shape", "[0-9a-f]{32}" in nrmgr)
check("launcher locale falls back to C.UTF-8", "LOCENV=\"LANG=C.UTF-8 LC_ALL=C.UTF-8\"" in nrmgr)
check("native-libs match ignores mtime, keeps size+count", 'if [ "$LS" = "$AS" ]' in nrmgr)
check("native-libs mismatch logs both sides", "marker size=$LS" in nrmgr)
check("exit diagnostics in nr.log", "exit diagnostics: last lines of app.log" in nrmgr)
check("exit diagnostics list extracted libs", "native libraries in lib/ now" in nrmgr)

atlfix = read("native", "atlfix", "atlfix.c")
check("atlfix redirects /etc/machine-id", '"/etc/machine-id"' in atlfix)
check("atlfix redirects dbus machine-id", '"/var/lib/dbus/machine-id"' in atlfix)
check("atlfix reads ATL_MACHINE_ID_FILE", "ATL_MACHINE_ID_FILE" in atlfix)
check("atlfix wraps open/open64/openat", all(x in atlfix for x in
      ('__asm__("open")', '__asm__("open64")', '__asm__("openat")')))

bionic = read("runtime-build", "patchset", "bionic",
              "zzz99003-tv32-pthread-once-key-wrappers-complete-native-properties.patch")
check("bionic patch wraps pthread_once", "bionic_pthread_once" in bionic)
check("bionic patch wraps key functions", all(x in bionic for x in
      ("bionic_pthread_key_create", "bionic_pthread_key_delete",
       "bionic_pthread_getspecific", "bionic_pthread_setspecific")))
check("bionic patch fills fingerprint/abi", "ro.build.fingerprint" in bionic
      and "armeabi-v7a,armeabi" in bionic)

atl = read("runtime-build", "patchset", "atl",
           "zzzz9999-tv32-fork-merged-delta-external-launch-identity-peer-players.patch")
check("atl patch fills Build identity", all(x in atl for x in
      ("ro.build.fingerprint", "ro.build.version.release", "ro.build.version.security_patch",
       "ro.product.board", "ro.serialno")))
check("atl patch empties abilist64 on 32-bit", 'ro.product.cpu.abilist64", ""' in atl)

print("FAILURES:", fails)
sys.exit(1 if fails else 0)
