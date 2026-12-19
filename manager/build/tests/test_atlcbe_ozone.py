#!/usr/bin/env python3
"""Regression test for issue #27: the TV web engine helper must not force --ozone-platform=wayland.

LG's libcbe.so is built with its own compiled-in Ozone platform (`ozone_auto_platforms=false` in webOS Chromium),
so a forced `wayland` platform aborts in `platform_selection.cc` with `Invalid ozone platform: wayland` (SIGABRT 134).
Without the switch Chromium defaults to its first compiled-in platform. `ATLCBE_OZONE=<name>` stays available for
an explicit test override. Run: python3 manager/build/tests/test_atlcbe_ozone.py
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[3]
SRC = (ROOT / "native/atlcbe/atlcbe.cc").read_text()
README = (ROOT / "native/README.md").read_text()

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


m = re.search(r"const char\* sw\[\]\s*=\s*\{(.*?)\};", SRC, re.S)
check("atlcbe has its WebAppMgr switch table", m is not None)
sw = m.group(1) if m else ""

# The regression: the hardcoded platform is not compiled into TV libcbe.so, and Chromium aborts on it.
check("default switches do not force --ozone-platform", "--ozone-platform" not in sw)
for required in ("--no-sandbox", "--in-process-gpu", "--disable-oop-rasterization",
                 "--force-gpu-mem-available-mb=250", "--enable-neva-ime"):
    check("keeps %s" % required, required in sw)

# The explicit override remains opt-in and still builds the Chromium switch.
check("optional ATLCBE_OZONE override is read", 'getenv("ATLCBE_OZONE")' in SRC)
check("ATLCBE_OZONE formats --ozone-platform=%s",
      'snprintf(a_oz, sizeof a_oz, "--ozone-platform=%s", ozone);' in SRC)
check("ATLCBE_OZONE argument reaches WebOSMain", "args[na++] = a_oz;" in SRC)
check("empty/unset ATLCBE_OZONE does not add a platform switch",
      re.search(r'getenv\("ATLCBE_OZONE"\).*?if \(ozone && \*ozone\).*?snprintf\(a_oz', SRC, re.S) is not None)

# Removing the Ozone flag must not disturb the graphics/compositor environment or the engine run path.
check("EGL_PLATFORM stays wayland (EGL backend, not Ozone)", 'setenv("EGL_PLATFORM", "wayland", 1)' in SRC)
check("XDG_RUNTIME_DIR stays /tmp/xdg", 'setenv("XDG_RUNTIME_DIR", "/tmp/xdg", 0)' in SRC)
check("engine still receives the built argv", "E.wom_run(wom, na, args)" in SRC)
check("view creation callback is still scheduled", "E.g_timeout_add(50, create_view, nullptr)" in SRC)
check("README documents the no-flag default and ATLCBE_OZONE", "ATLCBE_OZONE=<name>" in README and
      "ozone_auto_platforms=false" in README)

if fails:
    print("FAILURES", fails)
    sys.exit(1)
print("ALL OK")
