#!/usr/bin/env python3
"""295: content:// bridge for external players + DpadFocus key-throw stack + tab click.

HD AlfaBox hands VLC a FileProvider URI (logs #205/#209):
  content://com.hd.videoboxalfa.fsmedia_provider/external_cache_files/alloha_master_*.m3u8
Every app is its own process/data dir, so the peer player cannot open another app's
content:// and playback silently does nothing. ATLExternalLaunch now resolves the one
named file inside the caller's own data dir, copies only that file to the shared sticky
/tmp/atlnr and hands the peer a file:// URI. Only the caller's own provider roots,
no ".." escape, https/file VIEW unchanged.

SWEET.TV: focused view throws NPE getClass() on null inside its key dispatch; the log
had no stack. DpadFocus now logs the full stack once per exception class and returns
false so the arrow still reaches focus search.

Material Tabs: tab performClick reports handled=false; clickable ancestors get a
performClick try before the synthetic tap.

Run: python3 manager/build/tests/test_content_bridge_295.py
"""
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
ATL_DIR = os.path.join(ROOT, "runtime-build", "patchset", "atl")
PATCH_NAME = "zzzzz93639-tv32-content-bridge-external-player-DpadFocus-key-throw-tab-click.patch"
PATCH = os.path.join(ATL_DIR, PATCH_NAME)

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


check("ATL 295 patch exists", os.path.isfile(PATCH))
names = sorted(n for n in os.listdir(ATL_DIR) if n.endswith(".patch"))
check("patch sorts after the 294 patch (applied last)",
      names and names[-1] == PATCH_NAME)
text = open(PATCH).read() if os.path.isfile(PATCH) else ""
added = "\n".join(l[1:] for l in text.splitlines()
                  if l.startswith("+") and not l.startswith("+++"))

check("bridge hook in launch request data", "bridgeContentData(intent, primary.pkg.packageName)" in added)
check("only content scheme bridged", '"content".equals(uri.getScheme())' in added)
check("only own provider authority", "authority.startsWith(selfPkg" in added)
check("external_cache_files root mapped to cache", '"/external_cache_files/"' in added and '"cache"' in added)
check("dot-dot rejected", 'rel.contains("..")' in added)
check("canonical path stays under root", "getCanonicalFile()" in added
      and "src.getPath().startsWith(root.getPath()" in added)
check("size cap", "512L * 1024 * 1024" in added)
check("one file copied to shared sticky dir", 'new File("/tmp/atlnr")' in added
      and "Files.copy(src.toPath(), tmp.toPath())" in added)
check("peer gets file:// URI", 'return "file://" + dst.getPath();' in added)
check("https/file data unchanged path", "return uri.toString();" in added)
check("DpadFocus logs stack once per class", "keyThrowLogged" in added
      and 'Log.w(TAG, "focused view threw on a key: " + ex, ex)' in added)
check("tab ancestor performClick before tap", "atlHasOnClickListener()" in added
      and "done = pv.performClick();" in added)

# simulate the root resolution decision
def resolve(authority, self_pkg, path):
    if authority != self_pkg and not authority.startswith(self_pkg + "."):
        return None
    roots = {"/external_cache_files/": "cache", "/cache_files/": "cache",
             "/external_files/": "extfiles", "/files/": "files"}
    for root, d in roots.items():
        if path.startswith(root):
            rel = path[len(root):]
            if not rel or ".." in rel:
                return None
            return (d, rel)
    return None

check("sim: AlfaBox fsmedia m3u8 resolves",
      resolve("com.hd.videoboxalfa.fsmedia_provider", "com.hd.videoboxalfa",
              "/external_cache_files/alloha_master_1.m3u8") == ("cache", "alloha_master_1.m3u8"))
check("sim: other package provider refused",
      resolve("com.other.provider", "com.hd.videoboxalfa", "/external_cache_files/x.m3u8") is None)
check("sim: dot-dot refused",
      resolve("com.hd.videoboxalfa.fsmedia_provider", "com.hd.videoboxalfa",
              "/external_cache_files/../shared_prefs/x.xml") is None)
check("sim: unknown root refused",
      resolve("com.hd.videoboxalfa.fsmedia_provider", "com.hd.videoboxalfa",
              "/databases/x.db") is None)

print("FAILURES: %d" % len(fails) if fails else "ALL PASS")
sys.exit(1 if fails else 0)
