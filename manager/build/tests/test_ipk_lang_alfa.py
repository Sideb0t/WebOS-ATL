#!/usr/bin/env python3
"""IPK install staging/parse, UI language persistence, HD AlfaBox mirror check.
Synthetic only; the real v0.2.246 IPK parse is checked when dist/ has it."""
import hashlib, io, json, os, sys, tarfile, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import nrmgr

fails = []
def check(name, cond):
    print(("ok  " if cond else "FAIL"), name)
    if not cond: fails.append(name)

tmp = tempfile.mkdtemp()
nrmgr.APPS = os.path.join(tmp, "apps"); nrmgr.RUN = os.path.join(tmp, "run")
nrmgr.WORK = os.path.join(tmp, "work"); nrmgr.GENERAL = os.path.join(nrmgr.RUN, "general.conf")
os.makedirs(nrmgr.APPS); os.makedirs(nrmgr.RUN); os.makedirs(nrmgr.WORK)

def ar(members):
    out = io.BytesIO(); out.write(b"!<arch>\n")
    for name, data in members:
        hdr = ("%-16s%-12d%-6d%-6d%-8o%-10d`\n" % (name, 0, 0, 0, 0o100644, len(data))).encode()
        out.write(hdr); out.write(data)
        if len(data) % 2: out.write(b"\n")
    return out.getvalue()

def targz(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name); info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()

def make_ipk(path, pkg="com.example.tv", ver="1.2.3", title="Example TV"):
    ctl = ("Package: %s\nVersion: %s\nArchitecture: arm\nDescription: Example\n" % (pkg, ver)).encode()
    appinfo = json.dumps({"id": pkg, "title": title, "version": ver}).encode()
    data = targz({"usr/palm/applications/%s/appinfo.json" % pkg: appinfo})
    open(path, "wb").write(ar([("debian-binary", b"2.0\n"),
                               ("control.tar.gz", targz({"control": ctl})),
                               ("data.tar.gz", data)]))

ipk = os.path.join(tmp, "example.ipk"); make_ipk(ipk)
info = nrmgr.ipk_info(ipk)
check("ipk parse id/version/title/arch", info["id"] == "com.example.tv" and info["version"] == "1.2.3"
      and info["title"] == "Example TV" and info["arch"] == "arm")
bad = os.path.join(tmp, "bad.ipk"); open(bad, "wb").write(b"not an ipk at all")
try:
    nrmgr.ipk_info(bad); check("bad ipk refused", False)
except ValueError as e:
    check("bad ipk refused (%s)" % e, True)

real = os.path.join(os.path.dirname(__file__), "..", "..", "..", "dist",
                    "io.github.sarahahzub.webosatl_0.2.246_arm.ipk")
if os.path.isfile(real):
    ri = nrmgr.ipk_info(real)
    check("real 0.2.246 ipk parse", ri["id"] == "io.github.sarahahzub.webosatl" and ri["version"] == "0.2.246")

ok, msg = nrmgr._stage_ipk(ipk, "test")
meta = nrmgr.staged_ipk()
check("stage ok + meta", ok and meta and meta["id"] == "com.example.tv"
      and meta["sha256"] == hashlib.sha256(open(ipk, "rb").read()).hexdigest())
ok2, msg2 = nrmgr.ipk_install("0" * 64)
check("sha mismatch refused", not ok2 and "sha256" in msg2)
# install route: stub the Luna call, app_version reports the new version
nrmgr.lunapub_until = lambda uri, payload, done, timeout=0, poll=None: '{"state":"installed"}'
nrmgr.app_version = lambda appid: "1.2.3"
ok3, msg3 = nrmgr.ipk_install(meta["sha256"])
check("install confirmed ok + staged cleared", ok3 and nrmgr.staged_ipk() is None)
ok4, _ = nrmgr.ipk_install("")
check("install without staged refused", not ok4)
# refusal text surfaces
make_ipk(ipk); nrmgr._stage_ipk(ipk, "test"); meta = nrmgr.staged_ipk()
nrmgr.lunapub_until = lambda uri, payload, done, timeout=0, poll=None: \
    '{"state":"install failed","reason":"IPK Extraction Failure"}'
nrmgr.app_version = lambda appid: None
ok5, msg5 = nrmgr.ipk_install(meta["sha256"])
check("extraction failure honest + staged kept", not ok5 and "Extraction" in msg5 and nrmgr.staged_ipk())
nrmgr.ipk_dismiss()
check("dismiss clears", nrmgr.staged_ipk() is None)

# UI language persistence
check("uilang default uk", nrmgr.read_general()["uilang"] == "uk")
nrmgr.set_general(uilang="en")
check("uilang en saved", nrmgr.read_general()["uilang"] == "en"
      and "UILANG=en" in open(nrmgr.GENERAL).read())
nrmgr.set_general(uilang="xx")
check("uilang invalid ignored", nrmgr.read_general()["uilang"] == "en")
page = nrmgr.PAGE % {"css": nrmgr.CSS}
check("page has lang toggle + ipk card + alfa div",
      "setLang('uk')" in page and "setLang('en')" in page
      and "Встановити IPK" in page and "id=alfabox" in page and "data-en=" in page)

# AlfaBox mirror parse + confirm gate
ver, apk = nrmgr.parse_alfabox_page('<title>Скачать HD AlfaBox 2.6.0 для Андроид</title>'
                                    '<a href="/dl/hd-alfabox-2.6.0.apk">Скачать</a>')
check("alfa parse version+apk", ver == "2.6.0" and apk == "https://android-igry.ru/dl/hd-alfabox-2.6.0.apk")
ver2, apk2 = nrmgr.parse_alfabox_page("<title>HD AlfaBox 2.5.1</title><p>no link</p>")
check("alfa parse no apk link honest", ver2 == "2.5.1" and apk2 is None)
ok6, msg6 = nrmgr.alfabox_install(False)
check("alfa install without confirm refused", not ok6 and "дзеркало" in msg6)
nrmgr.alfabox_state = lambda force=False: {"apk_url": None, "latest": "2.6.0"}
ok7, msg7 = nrmgr.alfabox_install(True)
check("alfa install no direct link honest", not ok7 and "android-igry.ru" in msg7)

print("FAILURES", len(fails))
sys.exit(1 if fails else 0)
