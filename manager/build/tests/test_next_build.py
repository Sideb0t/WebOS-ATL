#!/usr/bin/env python3
"""Next-build scope tests: bundles, catalog, sizes/cache, backup-all, updates,
install bridge, PIN default off, locale/remote general settings. Synthetic only."""
import io, json, os, sys, tarfile, tempfile, zipfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import bundleapk, nrmgr

fails = []
def check(name, cond):
    print(("ok  " if cond else "FAIL"), name)
    if not cond: fails.append(name)

tmp = tempfile.mkdtemp()
def make_apk(path, entries):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("AndroidManifest.xml", b"\x03\x00\x08\x00")
        for n, d in entries.items(): z.writestr(n, d)

# 1 bundles: apks / xapk / apkm detect + merge keeps armeabi-v7a lib
base = os.path.join(tmp, "base.apk"); make_apk(base, {"classes.dex": b"dex"})
abi = os.path.join(tmp, "split_config.armeabi_v7a.apk")
make_apk(abi, {"lib/armeabi-v7a/libx.so": b"\x7fELF" + b"\0" * 100})
for ext, extra in (("apks", {}), ("xapk", {"manifest.json": json.dumps({"package_name": "com.x"})}),
                   ("apkm", {"manifest.json": json.dumps({"package_name": "com.x"})})):
    bundle = os.path.join(tmp, "app." + ext)
    with zipfile.ZipFile(bundle, "w") as z:
        z.write(base, "base.apk"); z.write(abi, "split_config.armeabi_v7a.apk")
        for n, d in extra.items(): z.writestr(n, d)
    kind = bundleapk.detect_bundle(bundle)
    check("detect %s (%s)" % (ext, kind), kind in ("apks", "xapk"))
    out = os.path.join(tmp, "merged-" + ext + ".apk")
    bundleapk.merge_to_apk(bundle, out)
    names = zipfile.ZipFile(out).namelist()
    check("merge %s keeps 32-bit lib" % ext, "lib/armeabi-v7a/libx.so" in names)

# sandbox manager dirs
nrmgr.APPS = os.path.join(tmp, "apps"); nrmgr.RUN = os.path.join(tmp, "run")
nrmgr.WORK = os.path.join(tmp, "work"); nrmgr.GENERAL = os.path.join(nrmgr.RUN, "general.conf")
os.makedirs(nrmgr.APPS); os.makedirs(nrmgr.RUN)
appid = nrmgr.PREFIX + "orgvideolanvlc"
app = os.path.join(nrmgr.APPS, appid)
os.makedirs(os.path.join(app, "run", "home", ".cache"))
os.makedirs(os.path.join(app, "run", "home", "shared_prefs"))
open(os.path.join(app, "app.apk"), "wb").write(b"x" * 1048576)
open(os.path.join(app, "apk.conf"), "w").write("PKG=org.videolan.vlc\n")
open(os.path.join(app, "appinfo.json"), "w").write(json.dumps({"title": "VLC", "version": "3.6.0"}))
open(os.path.join(app, "run", "home", ".cache", "c.bin"), "wb").write(b"c" * 524288)
open(os.path.join(app, "run", "home", "shared_prefs", "p.xml"), "w").write("<map/>")

# 3 catalog installed state + 6 update compare
cat = {c["id"]: c for c in nrmgr.catalog_state()}
check("catalog has players+stores", {"vlc", "justplayer", "mpv", "aurora", "fdroid", "microg"} <= set(cat))
check("catalog vlc installed", cat["vlc"]["installed"] and cat["vlc"]["ver"] == "3.6.0")
check("catalog mpv not installed", not cat["mpv"]["installed"])
upd = {u["id"]: u for u in nrmgr.update_check()}
check("update vlc 3.6.0 -> 3.7.2", upd.get("vlc", {}).get("update") is True)

# 4 sizes + cache clear keeps data
sz = nrmgr.app_sizes(appid)
check("sizes apk/data/cache", sz["apk_mb"] == 1.0 and sz["cache_mb"] >= 0.5 and sz["data_mb"] >= 0.5)
ok, msg = nrmgr.clear_cache(appid)
check("cache clear", ok and not os.path.exists(os.path.join(app, "run", "home", ".cache", "c.bin")))
check("cache clear keeps prefs", os.path.exists(os.path.join(app, "run", "home", "shared_prefs", "p.xml")))

# 5 backup all + autobackup due
data, msg = nrmgr.backup_all()
names = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz").getnames()
check("backup-all archive", "manifest.json" in names and any(n.startswith("apps/") for n in names))
check("autobackup off not due", nrmgr.autobackup_due() is False)
nrmgr.set_general(autobackup="daily")
check("autobackup daily due (no stamp)", nrmgr.autobackup_due() is True)

# 8 install bridge synthetic
nrmgr.INSTALL_REQ_DIR = os.path.join(tmp, "atlnr"); os.makedirs(nrmgr.INSTALL_REQ_DIR)
req = os.path.join(nrmgr.INSTALL_REQ_DIR, "install-" + appid + ".req")
open(req, "w").write("action=android.intent.action.INSTALL_PACKAGE\ndata=https://example.com/app.apk\ntype=\npackage=\n")
pend = nrmgr.pending_installs()
check("pending install listed", len(pend) == 1 and pend[0]["data"].endswith("app.apk"))
ok, msg = nrmgr.dismiss_install(os.path.basename(req))
check("dismiss install", ok and nrmgr.pending_installs() == [])
ok, msg = nrmgr.confirm_install("../evil.req")
check("confirm rejects traversal", not ok)

# 10 PIN default off, 7 locale/remote persist
os.remove(nrmgr.GENERAL) if os.path.exists(nrmgr.GENERAL) else None
check("pin default off", nrmgr.read_general()["pinmode"] == "off" and nrmgr.pin_required() is False)
nrmgr.set_general(pinmode="on", locale="uk_UA", remote="media")
g = nrmgr.read_general()
check("general pin/locale/remote", g["pinmode"] == "on" and g["locale"] == "uk_UA" and g["remote"] == "media")
txt = open(nrmgr.GENERAL).read()
check("general env lines", "ENV_LANG=uk_UA.UTF-8" in txt and "ENV_ATL_REMOTE_MAP=media" in txt)

print("FAILURES", len(fails))
sys.exit(1 if fails else 0)
