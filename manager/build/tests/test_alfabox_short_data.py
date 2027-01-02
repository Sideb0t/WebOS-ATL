#!/usr/bin/env python3
"""Synthetic test for the HD AlfaBox loadDex crash on the long webOS app data path (Log #133,
ATL-2D3B7F, rc=139): the app data dir is <app>/run/private/data (112 chars) and the packer's
<dir>/app.apk_/.ffv5ui/vm.odex is 137 chars, longer than its char[128] stack buffers. Its second
sprintf overwrote the first buffer (dex_path) with "i/vm.odex", which Android resolved against the
app directory to <app>/i/vm.odex (missing) -> dex2oat "Skipping non-existent dex file" -> IOException
-> ART AssertNoPendingException. The launcher now passes a short symlink as ANDROID_APP_DATA_DIR.
Run: python3 manager/build/tests/test_alfabox_short_data.py
"""
import os
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
sys.path.insert(0, os.path.join(ROOT, "manager", "build", "manager"))

fails = 0


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


with open(os.path.join(ROOT, "manager", "build", "manager", "assets", "launcher.sh"), encoding="utf-8") as f:
    LAUNCHER = f.read()
with open(os.path.join(ROOT, "manager", "build", "manager", "nrmgr.py"), encoding="utf-8") as f:
    NRMGR = f.read()

check("launcher marker 289", "# atl-launcher-version: 289" in LAUNCHER)
check("manager marker 289", 'LAUNCHER_MARKER = b"# atl-launcher-version: 289"' in NRMGR)
check("launcher makes a short data-dir symlink",
      'SD="/tmp/atld-$(id -u)-${ID##*.}"' in LAUNCHER and 'ln -s "$P/data" "$SD"' in LAUNCHER)
check("launcher uses the short path when it points at run/private/data",
      'readlink "$SD"' in LAUNCHER and '= "$P/data"' in LAUNCHER)
check("launcher launches ATL with the chosen data dir", 'ANDROID_APP_DATA_DIR="$AD"' in LAUNCHER)
check("fallback stays the real private data dir", 'AD="$P/data"' in LAUNCHER)
check("exit diagnostics show the packer dex files",
      "exit diagnostics: packer dex files:" in LAUNCHER and 'i/vm.odex=$(fv "$D/i/vm.odex")' in LAUNCHER)
check("exit diagnostics ls the i/ dir if it exists", '[ -d "$D/i" ] && o "exit diagnostics: app i/:' in LAUNCHER)

# the arithmetic that caused the corruption: old path 137 chars (>127) and its overflow tail is i/vm.odex
app = "/media/developer/apps/usr/palm/applications/io.github.sarahahzub.webosatl.app.comhdvideoboxalfa"
old_dir = app + "/run/private/data"
old_gp = old_dir + "/app.apk_/.ffv5ui"
old_path = old_gp + "/vm.odex"
new_sd = "/tmp/atld-5666-" + app.rsplit(".", 1)[1]
new_path = new_sd + "/app.apk_/.ffv5ui/vm.odex"
check("old app data dir is 112 chars", len(old_dir) == 112)
check("old packer path is 137 chars and overflows 128:", len(old_path) == 137)
check("overflow tail would be i/vm.odex", old_path[128:] == "i/vm.odex")
check("short path fits char[128] with room (%d chars)" % len(new_path), len(new_path) <= 127)
# also any normal package name length still fits: max data dir length = 103
check("short data dir leaves >=11 chars of headroom", len(new_sd) + len("/app.apk_/.ffv5ui/vm.dex") <= 127)

# rendered launcher (with private-state.sh) parses and has the symlink block before the env start line
import manager_assets  # noqa: E402
check("rendered RUN_SH has no placeholder", "@PRIVATE_STATE@" not in manager_assets.RUN_SH)
check("rendered RUN_SH puts the short path before the app start",
      0 < manager_assets.RUN_SH.index("SD=\"/tmp/atld-") < manager_assets.RUN_SH.index("ANDROID_APP_DATA_DIR=\"$AD\""))
try:
    subprocess.run(["sh", "-n"], input=manager_assets.RUN_SH, text=True, check=True, capture_output=True)
    check("rendered launcher parses as sh", True)
except subprocess.CalledProcessError as e:
    check("rendered launcher parses as sh: " + e.stderr.strip(), False)

# report explains the old crash line
import report  # noqa: E402
causes = " | ".join(c for c, _, _ in report.analyze(
    "W/dex2oat ( 9876): Skipping non-existent dex file '/x/app/i/vm.odex'\n"
    "A/android-translation-layer( 9702): thread.cc:2349] No pending exception expected: "
    "java.io.IOException: No original dex files found for dex location /x/app/i/vm.odex\n"))
check("report names the missing vm.odex cause", "temporary vm.odex" in causes)

print("FAILURES:", fails)
sys.exit(1 if fails else 0)
