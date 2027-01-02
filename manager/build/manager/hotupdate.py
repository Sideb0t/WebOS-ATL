"""Signed, fail-closed hot update of the ATL WebOS manager's Python files (v0.2.291).

What it does
------------
A small signed manifest (JSON) lists the new manager version, the files it replaces and the
archive that holds them. The manifest is signed with Ed25519; only the 32-byte PUBLIC key is
embedded below - the private signing key lives outside the repository and is never shipped.

Flow (all-or-nothing, never silent):
  1. check(): download the manifest over HTTPS (short timeout), verify its Ed25519 signature
     over the canonical JSON (sorted keys, compact separators, UTF-8, without "sig"), validate
     every field strictly, and require version > current installed manager/hotupdate version.
     The page shows version + notes; nothing is installed until the owner taps confirm.
  2. apply(): download the tar.gz over HTTPS (cap 2 MB), verify byte size + SHA-256 against the
     SIGNED manifest, unpack it by hand into a staging dir (regular files only, exact allowlist
     paths, no symlinks/hardlinks/devices, no traversal, per-file size + SHA-256), run
     py_compile on every .py file, back up the files being replaced to <manager>/.hotupd_bak/,
     write the pending-healthcheck marker, then swap each file in atomically (temp + os.replace).
     hotupdate.py itself (verifier, public key, rollback logic) is NOT replaceable: it stays
     immutable in the .ipk, so a hot update can never overwrite the code that checks updates.
  3. Healthcheck: on the next manager start the new code runs boot_recover() first. The first
     start after apply records an attempt (attempts=1); if the new code reaches the ready point
     it calls mark_healthy() and the marker + backup are removed. If the start failed before
     that (import error, crash), the next start sees attempts>=1, restores .hotupd_bak/ to the
     exact old bytes and the caller re-execs the restored manager.

Manifest schema (canonical JSON = json.dumps(body, sort_keys=True, separators=(",", ":"),
ensure_ascii=False).encode("utf-8"), signature = Ed25519(seed, canonical) hex in "sig"):
  {
    "schema": 1,
    "version": "0.2.292",                 # x.y.z, strictly greater than current
    "notes": "short text shown before install (optional, <= 2000 chars)",
    "published": 1798900000,              # optional
    "archive": {"url": "https://.../hotupdate-0.2.292.tar.gz",
                 "sha256": "<64 hex>", "size": 12345},
    "files": [{"path": "nrmgr.py", "sha256": "<64 hex>", "size": 1234}, ...],
    "sig": "<128 hex Ed25519 signature>"
  }

Fail-closed: any malformed signature, wrong key, tampered manifest/archive, missing file, bad
JSON, disallowed path or exception rejects the update and leaves the installed manager untouched.
"""
import hashlib
import io
import json
import os
import py_compile
import re
import shutil
import stat
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

HOTUPD_MODULE_VERSION = "0.2.291"
HOTUPD_MANIFEST_URL = "https://sidebot-dl.sidebot.workers.dev/webos-atl/hotupdate.json"

# 32-byte Ed25519 PUBLIC key only (fingerprint = sha256(raw pubkey) hex below). The private key
# is kept outside the repository at /workspace/.keys/webos-atl-hotupd.key (chmod 600) and is
# never embedded, committed, logged or printed.
HOTUPD_PUBKEY_HEX = "673b2508ac31f761e8195ba43efa8e84e96f6aa983da64e86a7559af5ead9c18"
HOTUPD_PUBKEY_FINGERPRINT = "06da30a0b9e120912f8b38d2fbe1685498309bc547e91c9a7704687ecefa17b3"

HOTUPD_MAX_MANIFEST = 64 * 1024          # manifest JSON cap
HOTUPD_MAX_ARCHIVE = 2 * 1024 * 1024     # downloaded tar.gz cap
HOTUPD_MAX_FILE = 512 * 1024             # one replaced file cap
HOTUPD_MAX_UNPACKED = 4 * 1024 * 1024    # all unpacked files cap
HOTUPD_TIMEOUT = 8                       # seconds per HTTPS request
HOTUPD_SCHEMA = 1
HOTUPD_BAK_DIR = ".hotupd_bak"
HOTUPD_PENDING = "hotupd-pending.json"
HOTUPD_STATE = "hotupd-state.json"

# Only these manager files may be replaced by a hot update: nrmgr.py and report.py plus the
# pure static UI files under assets/. hotupdate.py itself is deliberately NOT in this list:
# the Ed25519 verifier, embedded public key and rollback logic stay immutable in the base .ipk,
# so a hot update can never overwrite the code that verifies hot updates. No launchers, no
# config, no native code, no new paths.
HOTUPD_FILES = (
    "nrmgr.py",
    "report.py",
    "assets/index.html",
    "assets/login.html",
    "assets/manager.js",
    "assets/manager.css",
)


class HotUpdateError(Exception):
    """Any failed check/apply/rollback. Message is short Ukrainian text safe for the page."""


# --------------------------------------------------------------------------- Ed25519 (RFC 8032)
# Compact pure-Python verifier (no third-party deps, works on webOS with the bundled Python
# regardless of the system openssl). Field arithmetic mod p = 2^255-19, group order L.
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _inv(x):
    return pow(x % _P, _P - 2, _P)


def _xrecover(y):
    xx = (y * y - 1) * _inv(_D * y * y + 1) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = x * pow(2, (_P - 1) // 4, _P) % _P
    if x % 2 != 0:
        x = _P - x
    return x


_BY = 4 * _inv(5) % _P
_BX = _xrecover(_BY)
_B = (_BX, _BY)


def _edwards(P, Q):
    x1, y1 = P
    x2, y2 = Q
    t = _D * x1 * x2 * y1 * y2 % _P
    x3 = (x1 * y2 + x2 * y1) * _inv(1 + t) % _P
    y3 = (y1 * y2 + x1 * x2) * _inv(1 - t) % _P
    return (x3, y3)


def _scalarmult(P, e):
    Q = (0, 1)
    while e > 0:
        if e & 1:
            Q = _edwards(Q, P)
        P = _edwards(P, P)
        e >>= 1
    return Q


def _decodepoint(s):
    if not isinstance(s, (bytes, bytearray)) or len(s) != 32:
        raise ValueError("bad point length")
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= _P:
        raise ValueError("y >= p")
    xx = (y * y - 1) * _inv(_D * y * y + 1) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = x * pow(2, (_P - 1) // 4, _P) % _P
    if (x * x - xx) % _P != 0:
        raise ValueError("point not on curve")
    if x == 0 and sign:
        raise ValueError("bad sign bit")
    if (x & 1) != sign:
        x = _P - x
    return (x, y)


def _encodepoint(P):
    x, y = P
    out = bytearray(y.to_bytes(32, "little"))
    out[31] |= (x & 1) << 7
    return bytes(out)


def ed25519_public_from_seed(seed):
    """32-byte public key from a 32-byte RFC 8032 seed (used by key tooling and tests)."""
    if len(seed) != 32:
        raise ValueError("seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return _encodepoint(_scalarmult(_B, a))


def ed25519_verify(public_key, message, signature):
    """True only for a valid RFC 8032 Ed25519 signature. Never raises; any problem is False."""
    try:
        if not isinstance(public_key, (bytes, bytearray)) or len(public_key) != 32:
            return False
        if not isinstance(signature, (bytes, bytearray)) or len(signature) != 64:
            return False
        if not isinstance(message, (bytes, bytearray)):
            return False
        A = _decodepoint(public_key)
        R = _decodepoint(signature[:32])
        S = int.from_bytes(signature[32:], "little")
        if S >= _L:
            return False
        h = int.from_bytes(hashlib.sha512(bytes(signature[:32]) + bytes(public_key) +
                                          bytes(message)).digest(), "little") % _L
        return _scalarmult(_B, S) == _edwards(R, _scalarmult(A, h))
    except Exception:
        return False


def canonical_json(obj):
    """Canonical manifest bytes: sorted keys, compact separators, UTF-8, no trailing newline."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def public_key_bytes(pubkey_hex=None):
    h = HOTUPD_PUBKEY_HEX if pubkey_hex is None else pubkey_hex
    if not isinstance(h, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", h):
        raise HotUpdateError("вбудований публічний ключ пошкоджений")
    return bytes.fromhex(h)


# --------------------------------------------------------------------------- manifest validation
def parse_version(v):
    if not isinstance(v, str) or not re.fullmatch(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})", v):
        raise HotUpdateError("неправильна версія: %r" % (v,))
    return tuple(int(x) for x in v.split("."))


def _sha256_hex(s):
    if not isinstance(s, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", s):
        raise HotUpdateError("неправильний sha256 у маніфесті")
    return s.lower()


def _safe_rel_path(p, allowlist=None):
    if not isinstance(p, str) or not p or len(p) > 120:
        raise HotUpdateError("неправильний шлях файлу в маніфесті")
    if "\x00" in p or "\\" in p or p.startswith("/") or p.startswith(".") or ".." in p.split("/") \
            or "." in p.split("/") or "//" in p:
        raise HotUpdateError("небезпечний шлях у маніфесті: %r" % (p[:60],))
    if p not in (HOTUPD_FILES if allowlist is None else allowlist):
        raise HotUpdateError("файл не в дозволеному списку: %s" % p[:60])
    return p


def verify_manifest(man, pubkey_hex=None):
    """Verify the Ed25519 signature over the canonical manifest JSON (without "sig"). Raises."""
    if not isinstance(man, dict):
        raise HotUpdateError("маніфест не є об'єктом JSON")
    sig_hex = man.get("sig")
    if not isinstance(sig_hex, str) or not sig_hex.strip():
        raise HotUpdateError("у маніфесті немає підпису")
    sig_hex = sig_hex.strip()
    if len(sig_hex) != 128 or not re.fullmatch(r"[0-9a-fA-F]{128}", sig_hex):
        raise HotUpdateError("підпис маніфесту неправильної форми")
    body = {k: v for k, v in man.items() if k != "sig"}
    if not ed25519_verify(public_key_bytes(pubkey_hex), canonical_json(body), bytes.fromhex(sig_hex)):
        raise HotUpdateError("підпис маніфесту не збігається з ключем")
    return True


def validate_manifest(man, current_version):
    """Strict structural validation + forward-only version check. Raises HotUpdateError."""
    if not isinstance(man, dict):
        raise HotUpdateError("маніфест не є об'єктом JSON")
    schema = man.get("schema", HOTUPD_SCHEMA)
    if schema != HOTUPD_SCHEMA:
        raise HotUpdateError("невідома схема маніфесту: %r" % (schema,))
    ver = man.get("version")
    new_v = parse_version(ver)
    cur_v = parse_version(current_version or "0.0.0")
    if new_v <= cur_v:
        raise HotUpdateError("версія %s не новіша за встановлену %s (зниження заборонено)" % (ver, current_version))
    notes = man.get("notes", "")
    if notes is not None and (not isinstance(notes, str) or len(notes) > 2000):
        raise HotUpdateError("notes задовге або не текст")
    arc = man.get("archive")
    if not isinstance(arc, dict):
        raise HotUpdateError("у маніфесті немає archive")
    url = arc.get("url")
    if not isinstance(url, str) or not url.startswith("https://") or len(url) > 500:
        raise HotUpdateError("archive.url має бути https:// посиланням")
    _sha256_hex(arc.get("sha256"))
    size = arc.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0 or size > HOTUPD_MAX_ARCHIVE:
        raise HotUpdateError("розмір архіву поза межами (макс %d байт)" % HOTUPD_MAX_ARCHIVE)
    files = man.get("files")
    if not isinstance(files, list) or not files:
        raise HotUpdateError("у маніфесті немає списку files")
    seen = set()
    total = 0
    for f in files:
        if not isinstance(f, dict):
            raise HotUpdateError("запис files неправильної форми")
        rel = _safe_rel_path(f.get("path"))
        if rel in seen:
            raise HotUpdateError("файл двічі в маніфесті: %s" % rel)
        seen.add(rel)
        _sha256_hex(f.get("sha256"))
        fsz = f.get("size")
        if not isinstance(fsz, int) or isinstance(fsz, bool) or fsz < 0 or fsz > HOTUPD_MAX_FILE:
            raise HotUpdateError("розмір файлу %s поза межами" % rel)
        total += fsz
    if total > HOTUPD_MAX_UNPACKED:
        raise HotUpdateError("розпаковані файли завеликі")
    return True


# --------------------------------------------------------------------------- paths & state
def default_manager_dir():
    return os.path.dirname(os.path.abspath(__file__))


def default_run_dir(manager_dir=None):
    return os.path.join(os.path.dirname(manager_dir or default_manager_dir()), "run")


def pending_path(run_dir):
    return os.path.join(run_dir, HOTUPD_PENDING)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path, obj):
    _atomic_write(path, json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8"), 0o600)


def current_version(manager_dir=None, run_dir=None):
    """Highest of: this module's version, the app's appinfo.json version, the applied hot-update
    state file. Version comparison uses the max so a hot-updated manager cannot be downgraded
    back to the IPK version by replaying an older signed manifest."""
    manager_dir = manager_dir or default_manager_dir()
    run_dir = run_dir or default_run_dir(manager_dir)
    cands = [HOTUPD_MODULE_VERSION]
    app = _read_json(os.path.join(os.path.dirname(manager_dir), "appinfo.json"))
    if isinstance(app, dict) and isinstance(app.get("version"), str):
        cands.append(app["version"])
    st = _read_json(os.path.join(run_dir, HOTUPD_STATE))
    if isinstance(st, dict) and isinstance(st.get("version"), str):
        cands.append(st["version"])
    best = (0, 0, 0)
    best_s = "0.0.0"
    for v in cands:
        try:
            t = parse_version(v)
        except HotUpdateError:
            continue
        if t > best:
            best, best_s = t, v
    return best_s


def pending_info(run_dir):
    m = _read_json(pending_path(run_dir))
    if not isinstance(m, dict):
        return None
    return {"version": m.get("version") or "", "from": m.get("from") or "",
            "attempts": int(m.get("attempts") or 0), "ts": m.get("ts") or 0}


# --------------------------------------------------------------------------- network
def _http_get(url, max_bytes, timeout=HOTUPD_TIMEOUT):
    if not isinstance(url, str) or not url.startswith("https://"):
        raise HotUpdateError("завантаження лише через https")
    req = urllib.request.Request(url, headers={"User-Agent": "webosatl-hotupd/1",
                                               "Accept": "*/*", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HotUpdateError("відповідь сервера більша за ліміт (%d байт)" % max_bytes)
    return data


def _fetch(url, max_bytes, timeout=HOTUPD_TIMEOUT):
    """_http_get with network/HTTP errors mapped to HotUpdateError (fail-closed no-op)."""
    try:
        return _http_get(url, max_bytes, timeout=timeout)
    except HotUpdateError:
        raise
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise HotUpdateError("файл оновлення не знайдено (HTTP 404)")
        raise HotUpdateError("сервер оновлень відповів HTTP %d" % e.code)
    except Exception as e:
        raise HotUpdateError("немає зв'язку з сервером оновлень: %s" % str(e)[:120])


def _load_manifest(manifest_url=None, timeout=HOTUPD_TIMEOUT):
    url = manifest_url or HOTUPD_MANIFEST_URL
    raw = _fetch(url, HOTUPD_MAX_MANIFEST, timeout=timeout)
    if len(raw) > HOTUPD_MAX_MANIFEST:
        raise HotUpdateError("маніфест завеликий")
    try:
        man = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HotUpdateError("маніфест не є JSON")
    verify_manifest(man)
    return man


def check(manifest_url=None, manager_dir=None, run_dir=None, timeout=HOTUPD_TIMEOUT):
    """No-op on 404/unreachable: returns ok=False, update=False, error=<short text>. Never raises."""
    manager_dir = manager_dir or default_manager_dir()
    run_dir = run_dir or default_run_dir(manager_dir)
    cur = current_version(manager_dir, run_dir)
    try:
        man = _load_manifest(manifest_url, timeout=timeout)
        validate_manifest(man, cur)
    except HotUpdateError as e:
        return {"ok": False, "update": False, "current": cur, "latest": "", "error": str(e)[:200]}
    except urllib.error.HTTPError as e:
        msg = "гарячого оновлення немає (HTTP %d)" % e.code if e.code == 404 else "сервер оновлень відповів HTTP %d" % e.code
        return {"ok": False, "update": False, "current": cur, "latest": "", "error": msg}
    except Exception as e:
        return {"ok": False, "update": False, "current": cur, "latest": "",
                "error": "немає зв'язку з сервером оновлень: %s" % str(e)[:120]}
    return {"ok": True, "update": True, "current": cur, "latest": man["version"],
            "notes": str(man.get("notes") or "")[:2000],
            "files": sorted(f["path"] for f in man["files"]),
            "archive_size": man["archive"]["size"], "archive_sha256": man["archive"]["sha256"].lower()}


# --------------------------------------------------------------------------- staging / apply
def _extract_and_verify(data, files, staging):
    """Unpack tar.gz by hand: only regular files on the exact allowlist, exact manifest paths,
    per-file size + sha256; rejects symlinks, hardlinks, devices, traversal, duplicates and extras."""
    want = {f["path"]: f for f in files}
    seen = set()
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except Exception:
        raise HotUpdateError("архів не є tar.gz")
    with tf:
        for m in tf:
            name = m.name
            if m.isdir():
                d = name[2:] if name.startswith("./") else name
                if d.rstrip("/") in ("", "assets"):
                    continue
                raise HotUpdateError("зайва папка в архіві: %s" % name[:80])
            if not m.isfile():
                raise HotUpdateError("архів містить не звичайний файл (симлінк/жорстке посилання/пристрій): %s"
                                     % name[:80])
            _safe_rel_path(name)
            if name not in want:
                raise HotUpdateError("файл відсутній у маніфесті: %s" % name[:80])
            if name in seen:
                raise HotUpdateError("файл двічі в архіві: %s" % name)
            meta = want[name]
            if m.size != meta["size"]:
                raise HotUpdateError("розмір файлу не збігається: %s" % name)
            f = tf.extractfile(m)
            if f is None:
                raise HotUpdateError("не читається файл архіву: %s" % name)
            chunk = f.read(meta["size"] + 1)
            if len(chunk) != meta["size"]:
                raise HotUpdateError("розмір файлу не збігається: %s" % name)
            if hashlib.sha256(chunk).hexdigest() != meta["sha256"].lower():
                raise HotUpdateError("sha256 файлу не збігається: %s" % name)
            dst = os.path.join(staging, *name.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as out:
                out.write(chunk)
            seen.add(name)
    if seen != set(want):
        raise HotUpdateError("в архіві немає всіх файлів із маніфесту")


def _py_compile_all(staging, files):
    for f in files:
        if not f["path"].endswith(".py"):
            continue
        src = os.path.join(staging, *f["path"].split("/"))
        out = os.path.join(staging, ".hotupd-check.pyc")
        try:
            py_compile.compile(src, cfile=out, doraise=True)
        except Exception as e:
            raise HotUpdateError("помилка синтаксису/компіляції в %s: %s" % (f["path"], str(e)[:120]))
        finally:
            try:
                os.unlink(out)
            except OSError:
                pass


def _atomic_write(dst, data, mode):
    d = os.path.dirname(dst)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".hotupd-new-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _apply_files(staging, files, manager_dir, run_dir, new_version, prev_version):
    bak = os.path.join(manager_dir, HOTUPD_BAK_DIR)
    if os.path.exists(bak):
        shutil.rmtree(bak)  # stale backup left without a pending marker
    os.makedirs(bak, exist_ok=True)
    state_path = os.path.join(run_dir, HOTUPD_STATE)
    prev_state = _read_json(state_path)
    backup = {"version": prev_version, "ts": int(time.time()), "files": {}}
    stages = []
    for f in files:
        rel = f["path"]
        dst = os.path.join(manager_dir, *rel.split("/"))
        if os.path.islink(dst):
            raise HotUpdateError("цільовий файл є симлінком: %s" % rel)
        existed = os.path.isfile(dst)
        if existed:
            with open(dst, "rb") as fh:
                old = fh.read()
            mode = stat.S_IMODE(os.stat(dst).st_mode)
            bdst = os.path.join(bak, *rel.split("/"))
            os.makedirs(os.path.dirname(bdst), exist_ok=True)
            with open(bdst, "wb") as bf:
                bf.write(old)
            backup["files"][rel] = {"existed": True, "sha256": hashlib.sha256(old).hexdigest(),
                                    "mode": mode, "size": len(old)}
        else:
            mode = 0o644
            backup["files"][rel] = {"existed": False, "sha256": "", "mode": mode, "size": 0}
        with open(os.path.join(staging, *rel.split("/")), "rb") as sf:
            new = sf.read()
        stages.append((rel, dst, new, mode))
    with open(os.path.join(bak, "backup.json"), "w", encoding="utf-8") as bf:
        json.dump(backup, bf, ensure_ascii=False, sort_keys=True)
    marker = {"version": new_version, "from": prev_version, "ts": int(time.time()), "attempts": 0,
              "files": sorted(f["path"] for f in files), "prev_state": prev_state}
    _write_json(pending_path(run_dir), marker)
    try:
        for rel, dst, new, mode in stages:
            _atomic_write(dst, new, mode)
    except Exception as e:
        try:
            rollback(manager_dir, run_dir)
        except Exception:
            pass
        raise HotUpdateError("не вдалося замінити файли: %s" % str(e)[:120])
    _write_json(state_path, {"version": new_version, "ts": int(time.time()),
                             "files": sorted(f["path"] for f in files)})


def apply(manifest=None, manifest_url=None, manager_dir=None, run_dir=None,
          timeout=HOTUPD_TIMEOUT, expected_version=None):
    """Verify + stage + compile + backup + atomic swap. Raises HotUpdateError on any failure;
    returns a dict on success. The caller must restart the manager so the new files load."""
    manager_dir = manager_dir or default_manager_dir()
    run_dir = run_dir or default_run_dir(manager_dir)
    os.makedirs(run_dir, exist_ok=True)
    cur = current_version(manager_dir, run_dir)
    if manifest is None:
        manifest = _load_manifest(manifest_url, timeout=timeout)
    else:
        verify_manifest(manifest)
    validate_manifest(manifest, cur)
    ver = manifest["version"]
    if expected_version and str(expected_version) != ver:
        raise HotUpdateError("версія маніфесту змінилася (%s != %s), перевір оновлення ще раз"
                             % (ver, expected_version))
    if os.path.exists(pending_path(run_dir)):
        raise HotUpdateError("є незавершене гаряче оновлення: спершу перезапусти ATL WebOS")
    arc = manifest["archive"]
    files = manifest["files"]
    data = _fetch(arc["url"], arc["size"] + 1, timeout=timeout)
    if len(data) != arc["size"]:
        raise HotUpdateError("розмір архіву не збігається (%d != %d)" % (len(data), arc["size"]))
    if hashlib.sha256(data).hexdigest() != arc["sha256"].lower():
        raise HotUpdateError("sha256 архіву не збігається з підписаним маніфестом")
    staging = tempfile.mkdtemp(prefix="hotupd-stage-", dir=run_dir)
    try:
        _extract_and_verify(data, files, staging)
        _py_compile_all(staging, files)
        _apply_files(staging, files, manager_dir, run_dir, ver, cur)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {"ok": True, "version": ver, "from": cur,
            "notes": str(manifest.get("notes") or "")[:2000],
            "files": sorted(f["path"] for f in files),
            "msg": "Гаряче оновлення %s застосовано. Перезапусти ATL WebOS (закрий і відкрий заново), щоб новий код запрацював." % ver}


# --------------------------------------------------------------------------- healthcheck / rollback
def rollback(manager_dir=None, run_dir=None):
    """Restore the exact bytes backed up to .hotupd_bak/ before the last apply; remove files that
    did not exist before; restore the previous hot-update state; clear the pending marker."""
    manager_dir = manager_dir or default_manager_dir()
    run_dir = run_dir or default_run_dir(manager_dir)
    bak = os.path.join(manager_dir, HOTUPD_BAK_DIR)
    bj = _read_json(os.path.join(bak, "backup.json"))
    if not isinstance(bj, dict) or not isinstance(bj.get("files"), dict):
        raise HotUpdateError("немає резервної копії для відкату")
    restored = []
    for rel, meta in bj["files"].items():
        _safe_rel_path(rel)
        if not isinstance(meta, dict):
            raise HotUpdateError("пошкоджений опис резервної копії: %s" % rel)
        dst = os.path.join(manager_dir, *rel.split("/"))
        if meta.get("existed"):
            src = os.path.join(bak, *rel.split("/"))
            try:
                with open(src, "rb") as fh:
                    data = fh.read()
            except OSError:
                raise HotUpdateError("резервна копія пошкоджена: %s" % rel)
            if hashlib.sha256(data).hexdigest() != meta.get("sha256"):
                raise HotUpdateError("резервна копія не збігається з контрольною сумою: %s" % rel)
            _atomic_write(dst, data, int(meta.get("mode") or 0o644))
        else:
            try:
                if os.path.isfile(dst) or os.path.islink(dst):
                    os.unlink(dst)
            except OSError:
                pass
        restored.append(rel)
    marker = _read_json(pending_path(run_dir))
    state_path = os.path.join(run_dir, HOTUPD_STATE)
    prev_state = marker.get("prev_state") if isinstance(marker, dict) else None
    if isinstance(prev_state, dict):
        _write_json(state_path, prev_state)
    else:
        try:
            os.unlink(state_path)
        except OSError:
            pass
    try:
        os.unlink(pending_path(run_dir))
    except OSError:
        pass
    shutil.rmtree(bak, ignore_errors=True)
    return {"ok": True, "restored": sorted(restored), "version": bj.get("version") or ""}


def boot_recover(manager_dir=None, run_dir=None):
    """Startup guard called at the very top of nrmgr.py (before the rest of the manager loads).

    Returns True when a hot update that failed its healthcheck was rolled back and the caller
    must re-exec the (restored) manager. On the first start after apply it records the attempt
    (attempts=1) and returns False; mark_healthy() later clears the marker. Any later start
    that still sees the marker means the previous start never became healthy -> rollback."""
    manager_dir = manager_dir or default_manager_dir()
    run_dir = run_dir or default_run_dir(manager_dir)
    mpath = pending_path(run_dir)
    if not os.path.exists(mpath):
        return False
    m = _read_json(mpath)
    if not isinstance(m, dict):
        m = {}
    attempts = int(m.get("attempts") or 0)
    if attempts >= 1:
        rollback(manager_dir, run_dir)
        return True
    m["attempts"] = attempts + 1
    m["started_ts"] = int(time.time())
    _write_json(mpath, m)
    return False


def mark_healthy(manager_dir=None, run_dir=None):
    """Called once the manager finished starting with the hot-updated code: clear marker + backup."""
    manager_dir = manager_dir or default_manager_dir()
    run_dir = run_dir or default_run_dir(manager_dir)
    mpath = pending_path(run_dir)
    if not os.path.exists(mpath):
        return False
    try:
        os.unlink(mpath)
    except OSError:
        pass
    shutil.rmtree(os.path.join(manager_dir, HOTUPD_BAK_DIR), ignore_errors=True)
    return True
