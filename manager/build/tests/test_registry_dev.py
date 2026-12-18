#!/usr/bin/env python3
"""Tests for the installed-apps registry (apkinfo.intent_info) and developer-mode helpers.
Run: python3 manager/build/tests/test_registry_dev.py [real.apk]
With a real APK argument, also checks its <queries> packages parse (e.g. HdAlfaBox)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "manager"))
import apkinfo  # noqa: E402

fails = 0


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


# a minimal binary manifest is hard to synthesize; the parser is exercised on a real APK when given,
# and the pure helpers below always run.
check("attr_str picks first present", apkinfo._attr_str({"name": (3, 0, "x")}, "missing", "name") == "x")
check("attr_str none", apkinfo._attr_str({}, "name") is None)

if len(sys.argv) > 1:
    r = apkinfo.intent_info(sys.argv[1])
    check("package parsed: %s" % r["package"], bool(r["package"]))
    check("activities parsed: %d" % len(r["activities"]), len(r["activities"]) > 0)
    check("classes fully qualified", all("." in a["class"] for a in r["activities"]))
    check("exported is bool", all(isinstance(a["exported"], bool) for a in r["activities"]))
    print("queries:", r["queries"])
    for a in r["activities"]:
        for f in a["filters"]:
            if "android.intent.action.VIEW" in f["actions"]:
                print("VIEW filter:", a["class"], a["exported"], f)

print("FAILURES", fails)
sys.exit(1 if fails else 0)
