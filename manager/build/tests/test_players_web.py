#!/usr/bin/env python3
"""Synthetic tests: HD VideoBox external-player discovery (queries -> Just Player/VLC)
and the YouTube Pro web-update bridge (page -> .apk link -> install, browser fallback).
Run: python3 manager/build/tests/test_players_web.py"""
import os, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
sys.path.insert(0, os.path.join(ROOT, "manager", "build", "manager"))

fails = 0


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8", errors="replace") as f:
        return f.read()


# --- simulated registry + visibility + VIEW video/* matching (mirrors the runtime rules) ---
APPS = [
    {"package": "dkc.video.hdbox", "label": "HD VideoBox",
     "queries": ["com.mxtech.videoplayer.ad", "org.videolan.vlc"],
     "activities": [{"class": "dkc.video.hdbox.Main", "exported": True,
                     "filters": [{"actions": ["android.intent.action.MAIN"], "mime": [], "schemes": []}]}]},
    {"package": "com.brouken.player", "label": "Just Player", "queries": [],
     "activities": [{"class": "com.brouken.player.PlayerActivity", "exported": True,
                     "filters": [{"actions": ["android.intent.action.VIEW"],
                                  "mime": ["video/*"], "schemes": ["http", "https", "file", "content"]}]}]},
    {"package": "org.videolan.vlc", "label": "VLC", "queries": [],
     "activities": [{"class": "org.videolan.vlc.StartActivity", "exported": True,
                     "filters": [{"actions": ["android.intent.action.VIEW"],
                                  "mime": ["video/*", "audio/*"], "schemes": ["http", "https", "file", "content"]}]}]},
]


def visible(caller, target):
    # peer apps installed by the owner are visible to each other (zz95130), queries or not
    return target["package"] in {a["package"] for a in APPS}


def mime_match(filter_mime, want):
    for t in filter_mime:
        if t == "*/*" or t == want:
            return True
        if t.endswith("/*") and want.startswith(t[:-1]):
            return True
        if want.endswith("/*") and t.startswith(want[:-1]):
            return True
    return False


def query_view_video(caller_pkg):
    caller = next(a for a in APPS if a["package"] == caller_pkg)
    out = []
    for app in APPS:
        if app["package"] == caller_pkg or not visible(caller, app):
            continue
        for act in app["activities"]:
            if not act["exported"]:
                continue
            for f in act["filters"]:
                if "android.intent.action.VIEW" in f["actions"] and mime_match(f["mime"], "video/*"):
                    out.append((app["package"], act["class"], app["label"]))
    return out


players = query_view_video("dkc.video.hdbox")
check("HD VideoBox sees Just Player", any(p[0] == "com.brouken.player" for p in players))
check("HD VideoBox sees VLC", any(p[0] == "org.videolan.vlc" for p in players))
check("players carry labels", all(p[2] for p in players))
check("Just Player not in HD VideoBox queries (visibility fix is what exposes it)",
      "com.brouken.player" not in APPS[0]["queries"])

# --- runtime patches carry the fixes ---
p30 = read("runtime-build", "patchset", "atl", "zz95130-tv32-peer-players-visible-mime-view-queries.patch")
check("peer visibility patch", "peerApks().containsKey(targetPackageName)" in p30)
check("mimeType parsed", "addDataType(mimeType)" in p30)
check("mime matched in query", "atlMatchesType(intent.getType())" in p30)
check("chooser label + log", "queryIntentActivities match" in p30)

p29 = read("runtime-build", "patchset", "atl", "zz95129-tv32-web-view-links-to-manager-not-own-activity.patch")
check("no scheme-only own fallback for http/https", '"https".equals(scheme)' in p29)
check("web link to manager kind=web", "kind=web" in p29)
check("own deep link stays", "own deep link" in p29)

# --- manager web-update: page -> apk link choice, browser fallback ---
import nrmgr  # noqa: E402

installed = []
real_from_url = nrmgr.from_url
nrmgr.from_url = lambda u: (installed.append(u), (True, "installed"))[1]


class FakeResp:
    def __init__(self, url, body, ctype="text/html"):
        self._url, self._body = url, body
        self.headers = type("H", (), {"get_content_type": lambda s: ctype})()

    def geturl(self):
        return self._url

    def read(self, n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


PAGE = b"""<html><a href="/dl/youtube-pro-arm64.apk">arm64</a>
<a href="files/YouTube_Pro_universal.apk?x=1">universal</a>
<a href="/other.apk">other</a></html>"""
nrmgr.urllib.request.urlopen = lambda req, timeout=0: FakeResp(
    "https://9mod.com/youtube-revanced.html", PAGE)
ok, msg = nrmgr._web_update_install("https://9mod.com/youtube-revanced.html",
                                    "com.google.android.youtube.pro")
check("web update installs an apk from the page", ok and installed)
check("web update prefers universal over arm64", installed and "universal" in installed[-1])

installed.clear()
nrmgr.urllib.request.urlopen = lambda req, timeout=0: FakeResp(
    "https://example.com/page.html", b"<html>no apk here</html>")
nrmgr.lunapub = lambda uri, payload, timeout=0: '{"returnValue":true}'
ok, msg = nrmgr._web_update_install("https://example.com/page.html", "com.example")
check("no apk link -> TV browser fallback", ok and "браузері телевізора" in msg)

src = read("manager", "build", "manager", "nrmgr.py")
check("registry refreshed right after install", src.count("write_installed_registry()") >= 4)
check("pending web request labelled on page", "Сторінка оновлення" in src)

vlc = next(c for c in nrmgr.CATALOG if c["id"] == "vlc")
check("VLC catalog url is official armeabi-v7a",
      vlc["url"] == "https://artifacts.videolan.org/vlc-android/release/VLC-Android-3.7.2-armeabi-v7a.apk")
def boom(req, timeout=0):
    raise nrmgr.urllib.error.HTTPError(req.full_url, 404, "Not Found", None, None)
import tempfile
nrmgr.WORK = tempfile.mkdtemp()
nrmgr.urllib.request.urlopen = boom
ok, msg = real_from_url(vlc["url"])
check("download HTTP error is Ukrainian with reason", not ok and "HTTP 404" in msg and "сервер" in msg)

print("FAILURES:", fails)
sys.exit(1 if fails else 0)
