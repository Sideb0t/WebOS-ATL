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


STREAM = {"application/vnd.apple.mpegurl", "application/x-mpegurl", "application/dash+xml"}
def mime_match(filter_mime, want):
    if want in STREAM and ("video/*" in filter_mime or "*/*" in filter_mime):
        return True
    if want == "video/*" and STREAM & set(filter_mime):
        return True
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
# HLS stream intent: Just Player (video/* only) must be visible, not only MPV (names mpegurl)
check("HLS type matches video/* player (Just Player)", mime_match(["video/*"], "application/vnd.apple.mpegurl"))
check("DASH type matches video/* player", mime_match(["video/*"], "application/dash+xml"))
check("video/* query matches HLS-only filter", mime_match(["application/vnd.apple.mpegurl"], "video/*"))
check("HD VideoBox sees Just Player", any(p[0] == "com.brouken.player" for p in players))
check("HD VideoBox sees VLC", any(p[0] == "org.videolan.vlc" for p in players))
check("players carry labels", all(p[2] for p in players))
check("Just Player not in HD VideoBox queries (visibility fix is what exposes it)",
      "com.brouken.player" not in APPS[0]["queries"])

# --- runtime patches carry the fixes ---
p30 = read("runtime-build", "patchset", "atl", "zzzz9999-tv32-fork-merged-delta-external-launch-identity-peer-players.patch")
check("peer visibility patch", "peerApks().containsKey(targetPackageName)" in p30)
check("mimeType parsed", "addDataType(mimeType)" in p30)
check("mime matched in query", "atlMatchesType(intent.getType())" in p30)
check("chooser label + log", "queryIntentActivities match" in p30)

p29 = read("runtime-build", "patchset", "atl", "zzzz9999-tv32-fork-merged-delta-external-launch-identity-peer-players.patch")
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

src = (read("manager", "build", "manager", "nrmgr.py")
       + read("manager", "build", "manager", "assets", "launcher.sh"))
page = (read("manager", "build", "manager", "assets", "manager.js")
        + read("manager", "build", "manager", "assets", "index.html")
        + read("manager", "build", "manager", "assets", "manager.css"))
check("registry refreshed right after install", src.count("write_installed_registry()") >= 4)
check("pending web request labelled on page", "Сторінка оновлення" in page)

vlc = next(c for c in nrmgr.CATALOG if c["id"] == "vlc")
check("VLC catalog url is official armeabi-v7a .apk",
      vlc["url"] == "https://artifacts.videolan.org/vlc-android/release/VLC-Android-3.7.2-armeabi-v7a.apk")
check("VLC fallback mirror is official download.videolan.org .apk",
      vlc.get("mirrors") == ["https://download.videolan.org/pub/videolan/vlc-android/3.7.2/VLC-Android-3.7.2-armeabi-v7a.apk"])
# audit every catalog URL + mirror: https and path ends .apk (2026-12-18 TV bug looked like
# a missing .apk because errors truncated the URL at 80 chars)
import urllib.parse as _up
for c in nrmgr.CATALOG:
    for u in [c["url"]] + c.get("mirrors", []):
        check("catalog %s url ends .apk: %s" % (c["id"], _up.urlparse(u).netloc),
              u.startswith("https://") and _up.urlparse(u).path.endswith(".apk"))
check("url label keeps full .apk name", nrmgr._url_label(vlc["url"]).startswith("VLC-Android-3.7.2-armeabi-v7a.apk"))

# DNS failure: retries, then fallback mirror; Ukrainian error naming DNS + host
import socket, tempfile
nrmgr.WORK = tempfile.mkdtemp()
nrmgr.time.sleep = lambda *_: None
calls = []
def dns_boom(url, tmp, max_bytes, label, expect_size=0):
    calls.append(url)
    raise ValueError("телевізор не зміг знайти сервер %s (DNS: тимчасова помилка) для %s"
                     % (_up.urlparse(url).netloc, label))
real_dl = nrmgr._download_file
nrmgr._download_file = dns_boom
ok, msg = real_from_url(vlc["url"], vlc["mirrors"], "VLC APK")
check("DNS failure tries primary then mirror", calls == [vlc["url"]] + vlc["mirrors"])
check("DNS error Ukrainian with both hosts", not ok and "DNS" in msg
      and "artifacts.videolan.org" in msg and "download.videolan.org" in msg)
# shared downloader itself retries DNS 4 times and raises the Ukrainian DNS error
attempts = []
def boom_urlopen(req, timeout=0):
    attempts.append(req.full_url)
    raise nrmgr.urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
nrmgr.urllib.request.urlopen = boom_urlopen
try:
    real_dl(vlc["url"], os.path.join(nrmgr.WORK, "x.apk"), nrmgr.MAX_APK, "VLC APK")
    dns_msg = ""
except ValueError as e:
    dns_msg = str(e)
check("downloader retries DNS 4x", len(attempts) == 4)
check("downloader DNS error Ukrainian", "DNS" in dns_msg and "artifacts.videolan.org" in dns_msg)

# launch bridge: registry appid, not $PRE$PKG; failure surfaces log + toast
check("launch target from registry", 'installed-apps.json' in src and 'TARGET=$BASE' in src)
check("launch failure logged + toast", "launch peer FAILED" in src and "не відкрився" in src)
check("old broken PRE$PKG launch gone", 'launch-$PRE$PKG' not in src and '"id\":\"$PRE$PKG\"' not in src)
p31 = read("runtime-build", "patchset", "atl",
           "zzzz9999-tv32-fork-merged-delta-external-launch-identity-peer-players.patch")
check("HLS mime patch", "application/vnd.apple.mpegurl" in p31 and "typeIsStream" in p31)
check("peer list re-read on mtime", "peer_apks_mtime" in p31)

print("FAILURES:", fails)
sys.exit(1 if fails else 0)
