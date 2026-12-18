#!/usr/bin/env python3
"""Regression: the manager page script must parse as JS (an unescaped apostrophe in a
single-quoted string once killed the whole script: Installed apps/Storage stuck on
Loading... and APK upload dead, TV test 2026-12-18). Uses node --check when available."""
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "manager"))
import nrmgr  # noqa: E402

page = nrmgr.PAGE % {"css": nrmgr.CSS}
scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
assert scripts, "no script in page"
js = scripts[-1]
assert "PIN code" in page, "PIN toggle missing from General settings"
node = shutil.which("node")
if node:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(js)
        path = f.name
    r = subprocess.run([node, "--check", path], capture_output=True, text=True)
    os.unlink(path)
    assert r.returncode == 0, r.stderr
    print("ok   page script parses (node --check)")
else:
    print("ok   page script present (node not available, syntax unchecked)")
print("ALL OK")
