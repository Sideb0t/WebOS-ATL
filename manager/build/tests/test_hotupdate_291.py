#!/usr/bin/env python3
"""291: Ed25519-signed fail-closed manager hot update + auto_logsend retry-after-failure.

Covers: RFC 8032 test vectors (valid + bit-flipped), manifest/archive security negatives
(tampered tarball, wrong key, missing/malformed signature, downgrade/equal version, path
traversal, symlink/hardlink in tar, disallowed file, oversized archive, 404/unreachable),
positive end-to-end staging+py_compile+backup+atomic apply+rollback restoring exact bytes,
healthcheck boot_recover/mark_healthy, and auto_logsend_once marking only after a successful
upload with backoff/retry cap. No real network requests and no live ntfy publishes."""
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import time
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "manager"))
import hotupdate  # noqa: E402
import nrmgr  # noqa: E402

fails = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def expect_error(name, fn, *needles):
    try:
        fn()
    except hotupdate.HotUpdateError as e:
        ok = all(n in str(e) for n in needles) if needles else True
        check(name, ok)
        return str(e)
    except Exception as e:
        check(name + " (wrong exception %r)" % (e,), False)
        return ""
    check(name + " (no exception)", False)
    return ""


# ============================================================ 1. Ed25519 RFC 8032 vectors
RFC8032 = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", b"",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
     "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", bytes.fromhex("72"),
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
     "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", bytes.fromhex("af82"),
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
     "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
]
for i, (seed, pub, msg, sig) in enumerate(RFC8032, 1):
    seed_b, pub_b, sig_b = bytes.fromhex(seed), bytes.fromhex(pub), bytes.fromhex(sig)
    check("RFC 8032 #%d public key from seed" % i, hotupdate.ed25519_public_from_seed(seed_b) == pub_b)
    check("RFC 8032 #%d valid signature" % i, hotupdate.ed25519_verify(pub_b, msg, sig_b))
    bad_sig = bytearray(sig_b)
    bad_sig[0] ^= 0x01
    check("RFC 8032 #%d bit-flipped signature rejected" % i, not hotupdate.ed25519_verify(pub_b, msg, bytes(bad_sig)))
    bad_sig2 = bytearray(sig_b)
    bad_sig2[-1] ^= 0x01
    check("RFC 8032 #%d bit-flipped S rejected" % i, not hotupdate.ed25519_verify(pub_b, msg, bytes(bad_sig2)))
    bad_pub = bytearray(pub_b)
    bad_pub[0] ^= 0x01
    check("RFC 8032 #%d bit-flipped public key rejected" % i, not hotupdate.ed25519_verify(bytes(bad_pub), msg, sig_b))
    check("RFC 8032 #%d bit-flipped message rejected" % i,
          not hotupdate.ed25519_verify(pub_b, msg + (b"\x00" if not msg else bytes([msg[0] ^ 1])), sig_b))
check("verify never raises on junk", hotupdate.ed25519_verify(b"", b"x", b"") is False
      and hotupdate.ed25519_verify(b"x" * 32, b"x", b"y" * 64) is False)

# embedded public key: 32-byte hex, fingerprint matches, never a private key in the repo
embedded = bytes.fromhex(hotupdate.HOTUPD_PUBKEY_HEX)
check("embedded pubkey is 32 bytes", len(embedded) == 32)
check("embedded key fingerprint", hashlib.sha256(embedded).hexdigest() == hotupdate.HOTUPD_PUBKEY_FINGERPRINT)
check("manifest default URL is https sidebot-dl",
      hotupdate.HOTUPD_MANIFEST_URL == "https://sidebot-dl.sidebot.workers.dev/webos-atl/hotupdate.json")
check("archive cap is 2 MB", hotupdate.HOTUPD_MAX_ARCHIVE == 2 * 1024 * 1024)
check("allowlist is nrmgr.py + report.py + static UI assets (hotupdate.py immutable)",
      set(hotupdate.HOTUPD_FILES) == {"nrmgr.py", "report.py", "assets/index.html",
                                      "assets/login.html", "assets/manager.js", "assets/manager.css"}
      and "hotupdate.py" not in hotupdate.HOTUPD_FILES)
src_hot = open(os.path.join(os.path.dirname(__file__), "..", "manager", "hotupdate.py"), encoding="utf-8").read()
check("no private key in hotupdate.py", "HOTUPD_PRIV" not in src_hot and "PRIVATE KEY" not in src_hot)

# ============================================================ helpers: test key + signing
ORIG_PUB = hotupdate.HOTUPD_PUBKEY_HEX
TEST_SEED = hashlib.sha256(b"atl-webos-291-test-signing-key").digest()
ALT_SEED = hashlib.sha256(b"atl-webos-291-other-key").digest()
TEST_PUB = hotupdate.ed25519_public_from_seed(TEST_SEED)
hotupdate.HOTUPD_PUBKEY_HEX = TEST_PUB.hex()


def sign(msg, seed=TEST_SEED):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    A = hotupdate._scalarmult(hotupdate._B, a)
    pk = hotupdate._encodepoint(A)
    r = int.from_bytes(hashlib.sha512(h[32:] + msg).digest(), "little") % hotupdate._L
    R = hotupdate._scalarmult(hotupdate._B, r)
    Rs = hotupdate._encodepoint(R)
    k = int.from_bytes(hashlib.sha512(Rs + pk + msg).digest(), "little") % hotupdate._L
    S = (r + k * a) % hotupdate._L
    return Rs + S.to_bytes(32, "little")


def sign_manifest(man, seed=TEST_SEED):
    body = {k: v for k, v in man.items() if k != "sig"}
    return dict(body, sig=sign(hotupdate.canonical_json(body), seed).hex())


def make_archive(files, extra=None):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))
        for ti in extra or []:
            tf.addfile(ti, io.BytesIO(ti._data) if hasattr(ti, "_data") else None)
    return buf.getvalue()


def manifest_for(version, files, archive_bytes, notes="", seed=TEST_SEED):
    recs = [{"path": p, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)} for p, d in files.items()]
    man = {"schema": 1, "version": version, "notes": notes, "published": 1798900000,
           "archive": {"url": "https://example.invalid/hotupdate-%s.tar.gz" % version,
                       "sha256": hashlib.sha256(archive_bytes).hexdigest(), "size": len(archive_bytes)},
           "files": recs}
    return sign_manifest(man, seed)


class FakeHTTP:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, url, max_bytes, timeout=hotupdate.HOTUPD_TIMEOUT):
        self.calls.append((url, max_bytes, timeout))
        if url not in self.routes:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        val = self.routes[url]
        if isinstance(val, Exception):
            raise val
        if len(val) > max_bytes:
            raise hotupdate.HotUpdateError("відповідь сервера більша за ліміт")
        return val


ORIG_HTTP = hotupdate._http_get

OLD_FILES = {
    "nrmgr.py": b"print('old nrmgr 291')\n",
    "report.py": b"report_old = 1\n",
    "hotupdate.py": b"HOTUPD_MODULE_VERSION = '0.2.291'\n",
    "assets/index.html": b"<html>old</html>",
    "assets/manager.js": b"// old js",
    "assets/manager.css": b"/* old css */",
}
NEW_FILES = {
    "nrmgr.py": b"print('new nrmgr 292')\n",
    "report.py": b"report_new = 2\n",
    "assets/index.html": b"<html>new</html>",
    "assets/manager.js": b"// new js",
    "assets/manager.css": b"/* new css */",
    "assets/login.html": b"<html>new login</html>",
}
MANIFEST_URL = "https://example.invalid/webos-atl/hotupdate.json"


def mk_env():
    tmp = tempfile.mkdtemp(prefix="hotupd-test-")
    app = os.path.join(tmp, "io.github.sarahahzub.webosatl")
    bin_dir = os.path.join(app, "bin")
    run_dir = os.path.join(app, "run")
    os.makedirs(os.path.join(bin_dir, "assets"))
    os.makedirs(run_dir)
    open(os.path.join(app, "appinfo.json"), "w").write('{"version": "0.2.291"}')
    for rel, data in OLD_FILES.items():
        p = os.path.join(bin_dir, *rel.split("/"))
        with open(p, "wb") as f:
            f.write(data)
        os.chmod(p, 0o755 if rel.endswith(".py") else 0o644)
    with open(os.path.join(bin_dir, "keep.txt"), "wb") as f:
        f.write(b"untouched")
    return tmp, app, bin_dir, run_dir


def snapshot(bin_dir):
    out = {}
    for root, _dirs, files in os.walk(bin_dir):
        if ".hotupd_bak" in root.split(os.sep):
            continue
        for n in files:
            p = os.path.join(root, n)
            with open(p, "rb") as f:
                out[os.path.relpath(p, bin_dir)] = f.read()
    return out


# ============================================================ 2. positive e2e + rollback
tmp, app, bin_dir, run_dir = mk_env()
archive = make_archive(NEW_FILES)
man = manifest_for("0.2.292", NEW_FILES, archive, notes="hot fix 292: test notes")
routes = {MANIFEST_URL: json.dumps(man, ensure_ascii=False).encode("utf-8"), man["archive"]["url"]: archive}
fake = FakeHTTP(routes)
hotupdate._http_get = fake
try:
    st = hotupdate.check(MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir)
    check("check: update offered", st["ok"] and st["update"] and st["latest"] == "0.2.292"
          and st["current"] == "0.2.291" and st["notes"] == "hot fix 292: test notes")
    check("check: short timeout used", all(0 < t <= hotupdate.HOTUPD_TIMEOUT for _u, _m, t in fake.calls))
    check("check: archive not downloaded during check", len(fake.calls) == 1)
    # apply without explicit confirm at nrmgr level is rejected
    ok, msg = nrmgr.hotupdate_apply(False)
    check("nrmgr apply requires confirm=True", ok is False and "підтвердження" in msg)
    res = hotupdate.apply(manager_dir=bin_dir, run_dir=run_dir, manifest_url=MANIFEST_URL,
                          expected_version="0.2.292")
    check("apply: version", res["ok"] and res["version"] == "0.2.292" and res["from"] == "0.2.291")
    changed = {rel: open(os.path.join(bin_dir, *rel.split("/")), "rb").read() for rel in NEW_FILES}
    check("apply: all new bytes in place", changed == NEW_FILES)
    check("apply: immutable hotupdate.py untouched",
          open(os.path.join(bin_dir, "hotupdate.py"), "rb").read() == OLD_FILES["hotupdate.py"])
    check("apply: nrmgr.py mode preserved 755", (os.stat(os.path.join(bin_dir, "nrmgr.py")).st_mode & 0o777) == 0o755)
    check("apply: untouched file kept", open(os.path.join(bin_dir, "keep.txt"), "rb").read() == b"untouched")
    bak = os.path.join(bin_dir, ".hotupd_bak")
    check("apply: backup dir created with old bytes",
          os.path.isfile(os.path.join(bak, "backup.json"))
          and open(os.path.join(bak, "nrmgr.py"), "rb").read() == OLD_FILES["nrmgr.py"])
    check("apply: pending healthcheck marker written",
          os.path.isfile(os.path.join(run_dir, "hotupd-pending.json")))
    check("apply: state records 0.2.292", json.load(open(os.path.join(run_dir, "hotupd-state.json")))["version"] == "0.2.292")
    check("current version is now 0.2.292", hotupdate.current_version(bin_dir, run_dir) == "0.2.292")
    # replaying the same signed manifest after apply is rejected (no downgrade/equal)
    st2 = hotupdate.check(MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir)
    check("check after apply: same version rejected", st2["update"] is False and "не новіша" in st2["error"])
    # rollback restores exact prior bytes, removes newly added file, clears state/marker/bak
    rb = hotupdate.rollback(manager_dir=bin_dir, run_dir=run_dir)
    check("rollback: restored list", rb["ok"] and "nrmgr.py" in rb["restored"])
    check("rollback: exact prior bytes restored", snapshot(bin_dir) == dict(OLD_FILES, **{"keep.txt": b"untouched"}))
    check("rollback: newly added login.html removed", not os.path.exists(os.path.join(bin_dir, "assets", "login.html")))
    check("rollback: state/marker/bak cleared",
          not os.path.exists(os.path.join(run_dir, "hotupd-state.json"))
          and not os.path.exists(os.path.join(run_dir, "hotupd-pending.json"))
          and not os.path.exists(bak))
    check("rollback: version back to 0.2.291", hotupdate.current_version(bin_dir, run_dir) == "0.2.291")

    # --- healthcheck: first boot after apply records attempt; crash without mark_healthy -> next boot rolls back
    hotupdate.apply(manager_dir=bin_dir, run_dir=run_dir, manifest_url=MANIFEST_URL)
    check("boot: first start after apply records attempt, no rollback",
          hotupdate.boot_recover(bin_dir, run_dir) is False
          and json.load(open(os.path.join(run_dir, "hotupd-pending.json")))["attempts"] == 1
          and open(os.path.join(bin_dir, "nrmgr.py"), "rb").read() == NEW_FILES["nrmgr.py"])
    check("boot: second start after unhealthy first start rolls back", hotupdate.boot_recover(bin_dir, run_dir) is True)
    check("boot: rollback restored exact old bytes", snapshot(bin_dir) == dict(OLD_FILES, **{"keep.txt": b"untouched"}))

    # --- healthy path: mark_healthy clears marker + backup; next boot is a no-op
    hotupdate.apply(manager_dir=bin_dir, run_dir=run_dir, manifest_url=MANIFEST_URL)
    check("healthy: first start records attempt", hotupdate.boot_recover(bin_dir, run_dir) is False)
    check("healthy: mark_healthy clears pending + backup",
          hotupdate.mark_healthy(bin_dir, run_dir) is True
          and not os.path.exists(os.path.join(run_dir, "hotupd-pending.json"))
          and not os.path.exists(bak))
    check("healthy: next boot is a no-op and new bytes stay",
          hotupdate.boot_recover(bin_dir, run_dir) is False
          and open(os.path.join(bin_dir, "nrmgr.py"), "rb").read() == NEW_FILES["nrmgr.py"])
finally:
    hotupdate._http_get = ORIG_HTTP

# ============================================================ 3. negative security tests
def neg_env():
    tmp, app, bin_dir, run_dir = mk_env()
    return tmp, app, bin_dir, run_dir


def apply_neg(name, routes, expect_needles, manifest=None, version="0.2.292"):
    tmp, app, bin_dir, run_dir = neg_env()
    hotupdate._http_get = FakeHTTP(routes)
    before = snapshot(bin_dir)
    try:
        err = expect_error(name, lambda: hotupdate.apply(
            manifest=manifest or manifest_for(version, NEW_FILES, make_archive(NEW_FILES)),
            manager_dir=bin_dir, run_dir=run_dir, manifest_url=MANIFEST_URL), *expect_needles)
    finally:
        hotupdate._http_get = ORIG_HTTP
    check(name + ": manager files untouched, no pending",
          snapshot(bin_dir) == before and not os.path.exists(os.path.join(run_dir, "hotupd-pending.json")))
    return err


# tampered tarball: bytes changed after signing
tmp, app, bin_dir, run_dir = neg_env()
arc_good = make_archive(NEW_FILES)
man = manifest_for("0.2.292", NEW_FILES, arc_good)
arc_bad = bytearray(arc_good)
arc_bad[len(arc_bad) // 2] ^= 0xFF
routes = {MANIFEST_URL: json.dumps(man).encode(), man["archive"]["url"]: bytes(arc_bad)}
hotupdate._http_get = FakeHTTP(routes)
before = snapshot(bin_dir)
try:
    expect_error("tampered tarball rejected", lambda: hotupdate.apply(
        manifest_url=MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir), "sha256")
    check("tampered tarball: files untouched", snapshot(bin_dir) == before)
finally:
    hotupdate._http_get = ORIG_HTTP

# inner file tampered but archive hash matches manifest's archive hash (signed)
tmp, app, bin_dir, run_dir = neg_env()
tampered_files = dict(NEW_FILES, **{"report.py": b"report_new = 9\n"})
arc_tampered_inner = make_archive(tampered_files)
# manifest file list hashes NEW_FILES but archive hash is for the tampered archive
recs = [{"path": p, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)} for p, d in NEW_FILES.items()]
man_inner = sign_manifest({"schema": 1, "version": "0.2.292", "notes": "",
                           "archive": {"url": "https://example.invalid/a.tar.gz",
                                       "sha256": hashlib.sha256(arc_tampered_inner).hexdigest(),
                                       "size": len(arc_tampered_inner)},
                           "files": recs})
routes = {man_inner["archive"]["url"]: arc_tampered_inner}
hotupdate._http_get = FakeHTTP(routes)
try:
    expect_error("inner file sha mismatch rejected", lambda: hotupdate.apply(
        manifest=man_inner, manager_dir=bin_dir, run_dir=run_dir), "sha256 файлу")
    check("inner tamper: files untouched", snapshot(bin_dir) == dict(OLD_FILES, **{"keep.txt": b"untouched"}))
finally:
    hotupdate._http_get = ORIG_HTTP

# wrong signing key
tmp, app, bin_dir, run_dir = neg_env()
man_wrong = manifest_for("0.2.292", NEW_FILES, arc_good, seed=ALT_SEED)
routes = {MANIFEST_URL: json.dumps(man_wrong).encode(), man_wrong["archive"]["url"]: arc_good}
hotupdate._http_get = FakeHTTP(routes)
try:
    st = hotupdate.check(MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir)
    check("wrong signing key: check rejects", st["update"] is False and "підпис" in st["error"])
    expect_error("wrong signing key: apply rejects", lambda: hotupdate.apply(
        manifest_url=MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir), "підпис")
finally:
    hotupdate._http_get = ORIG_HTTP

# missing signature
man_nosig = {k: v for k, v in manifest_for("0.2.292", NEW_FILES, arc_good).items() if k != "sig"}
expect_error("missing signature rejected", lambda: hotupdate.verify_manifest(man_nosig), "немає підпису")

# malformed signatures
for label, bad in (("non-hex", "z" * 128), ("short", "ab" * 32), ("odd length", "a" * 127),
                   ("not a string", 12345)):
    m = dict(man, sig=bad)
    expect_error("malformed signature (%s) rejected" % label, lambda m=m: hotupdate.verify_manifest(m),
                 "неправильної форми" if label != "not a string" else "немає підпису")

# downgrade + equal version
for label, ver in (("downgrade", "0.2.290"), ("equal version", "0.2.291")):
    m = manifest_for(ver, NEW_FILES, make_archive(NEW_FILES))
    tmp, app, bin_dir, run_dir = neg_env()
    hotupdate._http_get = FakeHTTP({MANIFEST_URL: json.dumps(m).encode(), m["archive"]["url"]: make_archive(NEW_FILES)})
    try:
        st = hotupdate.check(MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir)
        check("%s: check rejects" % label, st["update"] is False and "не новіша" in st["error"])
        expect_error("%s: apply rejects" % label, lambda m=m: hotupdate.apply(
            manifest=m, manager_dir=bin_dir, run_dir=run_dir), "не новіша")
    finally:
        hotupdate._http_get = ORIG_HTTP

# path traversal in manifest
for bad_path in ("../evil.py", "assets/../../evil.py", "/etc/passwd", "assets\\..\\evil.py", "./nrmgr.py"):
    bad_files = {"nrmgr.py": NEW_FILES["nrmgr.py"], bad_path: b"evil"}
    arc = make_archive(bad_files)
    m = manifest_for("0.2.292", bad_files, arc)
    expect_error("manifest path %r rejected" % bad_path, lambda m=m: hotupdate.validate_manifest(m, "0.2.291"),
                 "шлях" if bad_path != "../evil.py" else "шлях")

# traversal / extra file inside tar (manifest only lists allowed files)
arc_traversal = make_archive(NEW_FILES, extra=[tarfile.TarInfo("../evil.py")])
# put data into that member properly by building manually
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as tf:
    for name, data in NEW_FILES.items():
        ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
    ti = tarfile.TarInfo("../evil.py"); ti.size = 4
    tf.addfile(ti, io.BytesIO(b"evil"))
arc_traversal = buf.getvalue()
m_trav = sign_manifest({"schema": 1, "version": "0.2.292", "notes": "",
                        "archive": {"url": "https://example.invalid/t.tar.gz",
                                    "sha256": hashlib.sha256(arc_traversal).hexdigest(),
                                    "size": len(arc_traversal)},
                        "files": [{"path": p, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)}
                                  for p, d in NEW_FILES.items()]})
tmp, app, bin_dir, run_dir = neg_env()
hotupdate._http_get = FakeHTTP({m_trav["archive"]["url"]: arc_traversal})
try:
    expect_error("tar traversal member ../evil.py rejected", lambda: hotupdate.apply(
        manifest=m_trav, manager_dir=bin_dir, run_dir=run_dir), "шлях")
    check("tar traversal: nothing written outside", not os.path.exists(os.path.join(app, "evil.py"))
          and not os.path.exists(os.path.join(os.path.dirname(app), "evil.py")))
finally:
    hotupdate._http_get = ORIG_HTTP

# immutable updater: attempting to replace hotupdate.py itself is rejected (manifest and tar)
files_hu = dict(NEW_FILES, **{"hotupdate.py": b"HOTUPD_MODULE_VERSION = '9.9.9'\n"})
m_hu = manifest_for("0.2.292", files_hu, make_archive(files_hu))
expect_error("manifest replacing hotupdate.py rejected",
             lambda: hotupdate.validate_manifest(m_hu, "0.2.291"), "дозволеному списку")
expect_error("verify/apply replacing hotupdate.py rejected",
             lambda: hotupdate.apply(manifest=m_hu, manager_dir=bin_dir, run_dir=run_dir),
             "дозволеному списку")

# disallowed filename in manifest + in tar
for bad in ("run.sh", "assets/launcher.sh", "manager/run.sh", "evil.py", "apkinfo.py"):
    files = dict(NEW_FILES, **{bad: b"x"})
    m = manifest_for("0.2.292", files, make_archive(files))
    expect_error("disallowed manifest file %s rejected" % bad,
                 lambda m=m: hotupdate.validate_manifest(m, "0.2.291"), "дозволеному списку")
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as tf:
    for name, data in NEW_FILES.items():
        ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
    ti = tarfile.TarInfo("assets/evil.js"); ti.size = 3; tf.addfile(ti, io.BytesIO(b"bad"))
arc_extra = buf.getvalue()
m_extra = sign_manifest({"schema": 1, "version": "0.2.292", "notes": "",
                         "archive": {"url": "https://example.invalid/e.tar.gz",
                                     "sha256": hashlib.sha256(arc_extra).hexdigest(), "size": len(arc_extra)},
                         "files": [{"path": p, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)}
                                   for p, d in NEW_FILES.items()]})
tmp, app, bin_dir, run_dir = neg_env()
hotupdate._http_get = FakeHTTP({m_extra["archive"]["url"]: arc_extra})
try:
    expect_error("tar extra disallowed file rejected", lambda: hotupdate.apply(
        manifest=m_extra, manager_dir=bin_dir, run_dir=run_dir), "дозволеному списку")
finally:
    hotupdate._http_get = ORIG_HTTP

# symlink + hardlink inside tar
for kind, ttype in (("symlink", tarfile.SYMTYPE), ("hardlink", tarfile.LNKTYPE)):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in NEW_FILES.items():
            if name == "report.py":
                ti = tarfile.TarInfo(name); ti.type = ttype; ti.linkname = "/etc/passwd"; ti.size = 0
                tf.addfile(ti)
            else:
                ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
    arc_link = buf.getvalue()
    recs = [{"path": p, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)} for p, d in NEW_FILES.items()]
    m_link = sign_manifest({"schema": 1, "version": "0.2.292", "notes": "",
                            "archive": {"url": "https://example.invalid/l.tar.gz",
                                        "sha256": hashlib.sha256(arc_link).hexdigest(), "size": len(arc_link)},
                            "files": recs})
    tmp, app, bin_dir, run_dir = neg_env()
    hotupdate._http_get = FakeHTTP({m_link["archive"]["url"]: arc_link})
    try:
        expect_error("%s in tar rejected" % kind, lambda m_link=m_link: hotupdate.apply(
            manifest=m_link, manager_dir=bin_dir, run_dir=run_dir), "не звичайний файл")
    finally:
        hotupdate._http_get = ORIG_HTTP

# oversized archive: declared size above cap, and actual download above declared/cap
big_arc = make_archive(NEW_FILES)
m_big = sign_manifest({"schema": 1, "version": "0.2.292", "notes": "",
                       "archive": {"url": "https://example.invalid/big.tar.gz",
                                   "sha256": hashlib.sha256(big_arc).hexdigest(),
                                   "size": hotupdate.HOTUPD_MAX_ARCHIVE + 1},
                       "files": [{"path": p, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)}
                                 for p, d in NEW_FILES.items()]})
expect_error("manifest archive over 2 MB cap rejected",
             lambda: hotupdate.validate_manifest(m_big, "0.2.291"), "поза межами")
# actual response larger than declared size
m_small = manifest_for("0.2.292", NEW_FILES, big_arc)
tmp, app, bin_dir, run_dir = neg_env()
hotupdate._http_get = FakeHTTP({m_small["archive"]["url"]: big_arc + b"\x00" * 10})
try:
    expect_error("actual archive bigger than signed size rejected", lambda: hotupdate.apply(
        manifest=m_small, manager_dir=bin_dir, run_dir=run_dir), "більша за ліміт")
finally:
    hotupdate._http_get = ORIG_HTTP

# 404 / unreachable host -> safe no-op, no raise
tmp, app, bin_dir, run_dir = neg_env()
hotupdate._http_get = FakeHTTP({})
try:
    st404 = hotupdate.check(MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir)
    check("404 manifest: safe no-op", st404["update"] is False and st404["ok"] is False
          and "404" in st404["error"])
    expect_error("404 on apply rejected", lambda: hotupdate.apply(
        manifest_url=MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir), "404")
finally:
    hotupdate._http_get = ORIG_HTTP
hotupdate._http_get = FakeHTTP({MANIFEST_URL: urllib.error.URLError("offline"), MANIFEST_URL + "x": urllib.error.URLError("offline")})
try:
    st_un = hotupdate.check(MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir)
    check("unreachable host: safe no-op", st_un["update"] is False and "зв'язку" in st_un["error"])
finally:
    hotupdate._http_get = ORIG_HTTP
expect_error("http:// archive url rejected (https only)",
             lambda: hotupdate.validate_manifest(sign_manifest({
                 "schema": 1, "version": "0.2.292",
                 "archive": {"url": "http://example.invalid/a.tar.gz", "sha256": "a" * 64, "size": 10},
                 "files": [{"path": "nrmgr.py", "sha256": "b" * 64, "size": 1}]}), "0.2.291"), "https")
try:
    hit = False
    try:
        hotupdate._http_get("http://example.invalid/x", 100)
    except hotupdate.HotUpdateError as e:
        hit = "https" in str(e)
    check("_http_get refuses plain http without network", hit)
except Exception:
    check("_http_get refuses plain http without network", False)

# py_compile failure: signed archive with syntax-broken nrmgr.py rejected before swapping
broken_files = dict(NEW_FILES, **{"nrmgr.py": b"def broken(:\n  pass\n"})
arc_broken = make_archive(broken_files)
m_broken = manifest_for("0.2.292", broken_files, arc_broken)
tmp, app, bin_dir, run_dir = neg_env()
hotupdate._http_get = FakeHTTP({m_broken["archive"]["url"]: arc_broken})
before = snapshot(bin_dir)
try:
    expect_error("py_compile failure rejected", lambda: hotupdate.apply(
        manifest=m_broken, manager_dir=bin_dir, run_dir=run_dir), "синтаксису")
    check("py_compile failure: files untouched", snapshot(bin_dir) == before)
finally:
    hotupdate._http_get = ORIG_HTTP

# manifest files mismatch: file listed but missing from archive
arc_missing = make_archive({k: v for k, v in NEW_FILES.items() if k != "report.py"})
m_missing = manifest_for("0.2.292", NEW_FILES, arc_missing)
tmp, app, bin_dir, run_dir = neg_env()
hotupdate._http_get = FakeHTTP({m_missing["archive"]["url"]: arc_missing})
try:
    expect_error("missing file in archive rejected", lambda: hotupdate.apply(
        manifest=m_missing, manager_dir=bin_dir, run_dir=run_dir), "немає всіх файлів")
finally:
    hotupdate._http_get = ORIG_HTTP

# bad JSON manifest
hotupdate._http_get = FakeHTTP({MANIFEST_URL: b"{not json"})
try:
    st_json = hotupdate.check(MANIFEST_URL, manager_dir=bin_dir, run_dir=run_dir)
    check("bad JSON manifest: safe no-op", st_json["update"] is False and "JSON" in st_json["error"])
finally:
    hotupdate._http_get = ORIG_HTTP

hotupdate.HOTUPD_PUBKEY_HEX = ORIG_PUB

# ============================================================ 4. auto_logsend_once retry fix
tmp = tempfile.mkdtemp(prefix="autolog-291-")
nrmgr.APPS = os.path.join(tmp, "apps"); nrmgr.RUN = os.path.join(tmp, "run")
nrmgr.WORK = os.path.join(tmp, "work"); nrmgr.GENERAL = os.path.join(nrmgr.RUN, "general.conf")
os.makedirs(nrmgr.APPS); os.makedirs(nrmgr.RUN); os.makedirs(nrmgr.WORK)
orig_status = nrmgr.status
nrmgr.status = lambda *a: None
orig_mv = nrmgr.manager_version
nrmgr.manager_version = lambda: "0.2.291"
appid = nrmgr.PREFIX + "demo"
run_app = os.path.join(nrmgr.APPS, appid, "run")
os.makedirs(run_app)
nrmgr.installed = lambda: [{"id": appid, "title": "Demo"}]
nrmgr.set_general(logsend="on")
nrmgr._optin_save({"asked": True, "pending": "", "last_version": "0.2.291"})


def append_crash(t, rc=-6):
    with open(os.path.join(run_app, "runs.log"), "a") as f:
        f.write(json.dumps({"ev": "start", "t": t, "up": t}) + "\n" +
                json.dumps({"ev": "end", "t": t + 2, "up": t + 2, "how": "crashed (signal 6)", "rc": rc}) + "\n")


# direct table of the success predicate
check("auto-log ok: failed is NOT ok",
      nrmgr._auto_log_upload_ok(True, json.dumps({"number": 1, "status": "failed", "uploaded_parts": 0})) is False)
check("auto-log ok: partial with 0 parts is NOT ok",
      nrmgr._auto_log_upload_ok(True, json.dumps({"number": 1, "status": "partial", "uploaded_parts": 0})) is False)
check("auto-log ok: partial with 1 part is NOT ok (only done counts)",
      nrmgr._auto_log_upload_ok(True, json.dumps({"number": 1, "status": "partial", "uploaded_parts": 1})) is False)
check("auto-log ok: uploading is NOT ok",
      nrmgr._auto_log_upload_ok(True, json.dumps({"number": 1, "status": "uploading", "uploaded_parts": 0})) is False)
check("auto-log ok: done is ok",
      nrmgr._auto_log_upload_ok(True, json.dumps({"number": 1, "status": "done", "uploaded_parts": 1})) is True)
check("auto-log ok: ok=False is NOT ok",
      nrmgr._auto_log_upload_ok(False, json.dumps({"number": 1})) is False)
check("auto-log ok: legacy number-only sender still ok",
      nrmgr._auto_log_upload_ok(True, json.dumps({"number": 7})) is True)

append_crash(100)
calls = []


def fail_sender(a):
    calls.append(a)
    return True, json.dumps({"number": 11, "code": "ATL-AAA111", "status": "failed", "urls": [],
                             "uploaded_parts": 0, "parts": 1, "errors": ["частина 1: timeout"]})


# failed upload: not marked, backoff blocks immediate spam retry
t0 = time.time()
n1 = nrmgr.auto_logsend_once(sender=fail_sender)
n2 = nrmgr.auto_logsend_once(sender=fail_sender)
seen = json.load(open(os.path.join(nrmgr.RUN, "logsend-auto.json")))
retry = json.load(open(os.path.join(nrmgr.RUN, "logsend-auto-retry.json")))
check("failed auto upload: returns 0 and not marked", n1 == 0 and appid not in seen)
check("failed auto upload: backoff prevents immediate retry", n2 == 0 and len(calls) == 1)
check("failed auto upload: retry state has tries=1 and future next",
      list(retry.values())[0]["tries"] == 1 and list(retry.values())[0]["next"] > t0)

# with backoff disabled (and the stored next time made due), next call retries; on success it marks done
nrmgr.AUTO_LOGSEND_BACKOFF = 0
for _k in list(retry):
    retry[_k]["next"] = 0
json.dump(retry, open(os.path.join(nrmgr.RUN, "logsend-auto-retry.json"), "w"))
ok_calls = []


def ok_sender(a):
    ok_calls.append(a)
    return True, json.dumps({"number": 11, "code": "ATL-AAA111", "status": "done", "urls": ["https://x/1.txt"],
                             "uploaded_parts": 1, "parts": 1, "errors": []})


n3 = nrmgr.auto_logsend_once(sender=ok_sender)
seen = json.load(open(os.path.join(nrmgr.RUN, "logsend-auto.json")))
check("retry succeeds: marked done, returns 1", n3 == 1 and ok_calls == [appid] and appid in seen)
check("retry succeeded: retry state cleared", not os.path.exists(os.path.join(nrmgr.RUN, "logsend-auto-retry.json")))
n4 = nrmgr.auto_logsend_once(sender=ok_sender)
check("after success: not sent again", n4 == 0 and ok_calls == [appid])

# partial with >=1 part does NOT count as handled: stays unmarked and retries; done later marks it
append_crash(200)
partial_calls = []


def partial_sender(a):
    partial_calls.append(a)
    return True, json.dumps({"number": 12, "status": "partial", "uploaded_parts": 1,
                             "urls": ["u1"], "parts": 2})


n5 = nrmgr.auto_logsend_once(sender=partial_sender)
seen = json.load(open(os.path.join(nrmgr.RUN, "logsend-auto.json")))
check("partial (1 of 2 parts) is NOT marked handled", n5 == 0 and len(partial_calls) == 1
      and seen.get(appid) != "%s:%s" % (appid, 202))
check("partial: retry state recorded", os.path.exists(os.path.join(nrmgr.RUN, "logsend-auto-retry.json")))


def done_sender(a):
    partial_calls.append(a)
    return True, json.dumps({"number": 12, "status": "done", "uploaded_parts": 2,
                             "urls": ["u1", "u2"], "parts": 2})


n6 = nrmgr.auto_logsend_once(sender=done_sender)
seen = json.load(open(os.path.join(nrmgr.RUN, "logsend-auto.json")))
check("partial retried: done marks handled", n6 == 1 and len(partial_calls) == 2
      and seen.get(appid) == "%s:%s" % (appid, 202))
check("after done: not sent again", nrmgr.auto_logsend_once(sender=done_sender) == 0
      and len(partial_calls) == 2)

# retry cap: after MAX_TRIES failures give up (mark handled, no more attempts)
append_crash(300)
cap_calls = []


def cap_fail(a):
    cap_calls.append(a)
    return True, json.dumps({"number": 13, "status": "failed", "uploaded_parts": 0, "urls": [], "parts": 1})


nrmgr.AUTO_LOGSEND_BACKOFF = 0
for _ in range(nrmgr.AUTO_LOGSEND_MAX_TRIES + 2):
    nrmgr.auto_logsend_once(sender=cap_fail)
seen = json.load(open(os.path.join(nrmgr.RUN, "logsend-auto.json")))
check("retry cap: sender called exactly MAX_TRIES times", len(cap_calls) == nrmgr.AUTO_LOGSEND_MAX_TRIES)
check("retry cap: run marked handled after giving up",
      seen.get(appid) == "%s:%s" % (appid, 302) and not os.path.exists(os.path.join(nrmgr.RUN, "logsend-auto-retry.json")))

nrmgr.status = orig_status
nrmgr.manager_version = orig_mv

# ============================================================ 5. wiring: endpoints + UI
page = nrmgr.PAGE
for needle in ("/api/hotupdate/check", "/api/hotupdate/apply", "hotUpdCard", "hotUpdCheck",
               "Перевірити оновлення зараз", "Встановити оновлення", "id=hotupd"):
    check("page wiring has " + needle, needle in page)
nsrc = open(os.path.join(os.path.dirname(__file__), "..", "manager", "nrmgr.py"), encoding="utf-8").read()
for needle in ('"/api/hotupdate/check"', '"/api/hotupdate/apply"', ".boot_recover",
               "hotupdate.mark_healthy", "hotupdate_apply", '"hotupdate": hotupdate_state()'):
    check("nrmgr wiring has " + needle, needle in nsrc)
stage = open(os.path.join(os.path.dirname(__file__), "..", "stage-manager.sh"), encoding="utf-8").read()
check("stage-manager ships hotupdate.py", "hotupdate.py" in stage)

print("FAILURES", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
