#!/usr/bin/env python3
"""nrmgr: ATL WebOS without root - the manager's web server (stdlib only, runs jailed as the manager app's user).

While the manager app is open it serves a page on port 8792 (phone or PC on the same network, PIN on the TV screen):
add an Android app (APK by URL or file upload), list and remove the installed ones. Each Android app becomes its own
webOS developer app (io.github.sarahahzub.webosatl.app.<name>): the APK, its icon and a bin/run that starts the manager's shared
runtime (<manager>/rt). The IPK is built here and installed with appInstallService/dev/install through luna-send-pub
(a developer app may install and remove developer apps). Status lines for the TV window go to run/status.txt.
Problem reports (report.py): each app's card has "Get report" (a zip of its last 3 runs' logs, private details
blanked), "Copy summary" and an "Extra logging" switch (stays on until turned off); the TV window shows a QR code of the page (run/qr.png).
"""
import os as _os
import sys as _sys
# 291: signed hot-update healthcheck guard. Runs before the rest of the manager imports so a
# hot-updated file that fails to import is rolled back from .hotupd_bak/ and the restored
# manager is re-executed instead of leaving the TV without a working manager.
_BIN_DIR = _os.path.dirname(_os.path.abspath(__file__))
try:
    if _BIN_DIR not in _sys.path:
        _sys.path.insert(0, _BIN_DIR)
    import hotupdate as _hotupdate_boot
    if _hotupdate_boot.boot_recover(manager_dir=_BIN_DIR,
                                    run_dir=_os.path.join(_os.path.dirname(_BIN_DIR), "run")):
        _os.execv(_sys.executable, [_sys.executable] + _sys.argv)
except Exception:
    pass
import concurrent.futures
import errno
import hashlib
import base64
import http.client
import io
import struct
import http.server
import json
import os
import random
import re
import secrets
import shutil
import socket
import socketserver
import ssl
import stat
import subprocess
import sys
import tarfile
import zlib
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

D = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the manager app folder
sys.path.insert(0, os.path.join(D, "bin"))
import apkinfo  # noqa: E402
import bundleapk  # noqa: E402
import report  # noqa: E402
import drm_plugins  # noqa: E402
import jail_config  # noqa: E402
import storage_files  # noqa: E402
import hotupdate  # noqa: E402
import tv_lights  # noqa: E402
import wrapper_ipk  # noqa: E402
from storage_files import ART_CACHE  # noqa: E402
from manager_assets import CSS, LOGIN, PAGE, RUN_SH  # noqa: E402
_video_outcome = tv_lights._video_outcome  # kept for the remote/diagnostics tests after the tv_lights split

MANAGER_ID = os.path.basename(D)
APPS = os.path.dirname(D)
PREFIX = "io.github.sarahahzub.webosatl.app."
# the earlier IDs (org.webosatl.nr*, then io.github.sarahahzub.webosatl.nr*): this manager can't run their apps, so
# they are listed as leftovers
LEGACY_PREFIXES = ("org.webosatl.nrapp.", "io.github.sarahahzub.webosatl.nrapp.")
LEGACY_MANAGER_IDS = ("org.webosatl.nr", "io.github.sarahahzub.webosatl.nr")
RUN = os.path.join(D, "run")
WORK = os.path.join(RUN, "work")
STATUS = os.path.join(RUN, "status.txt")
LOG = os.path.join(RUN, "nrmgr.log")
PORT = int(os.environ.get("NRMGR_PORT", "8792"))
MAX_APK = 400 << 20
MAX_PLUGIN = 64 << 20
CODE_SITE = "https://go.aftvnews.com/"  # what the Downloader app opens for a code
WEB_PAGE = ("That link opens a web page, not an app file. Open it on your phone or PC, then upload the app here or paste "
            "the link of its download button.")
# The page is plain HTTP on the home network, so what a listener there could pick up is kept short-lived: the PIN
# is new at every start of the manager (shown on the TV), and the login cookie is valid only until the manager
# closes. PIN lockout: the PIN is 4 digits, so 5 wrong PINs in a row lock PIN entry for 10 minutes. The counter is
# kept in run/pin-fails (count and time of the last failure) so a restart doesn't reset it; a correct PIN does.
# The check, the comparison and the count are one step under _pin_lock (pin_attempt): the server is threaded.
PIN_MAX_FAILS = 5
PIN_LOCK_SECONDS = 600
PIN_FAILS_FILE = os.path.join(RUN, "pin-fails")
_pin_lock = threading.Lock()
lock = threading.Lock()
_report_lock = threading.Lock()
busy = {"what": ""}
NAMES = {"self_update_install": "updating ATL WebOS", "hotupdate_apply": "installing a hot update", "send_log": "sending the log", "ipk_from_url": "downloading an IPK", "ipk_install": "installing an IPK", "from_url": "installing from a link", "from_upload": "installing an uploaded APK", "remove_app": "removing an app", "rebuild_app": "updating an app", "storage_move": "moving storage", "claim_usb_drive": "claiming a USB drive", "remove_all_apps": "removing all apps", "remove_legacy": "removing a leftover", "set_startup": "preparing an app's startup code", "install_plugin": "installing a DRM plugin", "remove_plugin": "removing a DRM plugin"}


def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > (1 << 20):  # keep it bounded: 1 MB + the previous 1 MB
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def status(msg):
    log("status:", msg)
    try:
        lines = open(STATUS).read().splitlines()[-5:] if os.path.exists(STATUS) else []
    except OSError:
        lines = []
    lines.append(time.strftime("%H:%M ") + msg)
    try:
        _publish(STATUS, "\n".join(lines[-6:]) + "\n")
    except OSError as e:  # flash full: the page must still work
        log("status not written:", e)


def tv_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("1.1.1.1", 53))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "?"


_pin = {"v": None}


def _publish(path, data, mode=0o600):
    """Create a fresh, exclusive inode before publishing in a shared directory."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".atl-")
    try:
        with os.fdopen(fd, "wb") as f:
            if hasattr(data, "read"):
                shutil.copyfileobj(data, f, 1 << 20)
            else:
                f.write(data.encode() if isinstance(data, str) else data)
            f.flush()
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def pin():
    """this run's PIN: a new one at the first call of each manager start, written to run/pin for the TV screen"""
    if _pin["v"] is None:
        v = "%04d" % random.SystemRandom().randrange(10000)
        p = os.path.join(RUN, "pin")
        _publish(p, v)
        _pin["v"] = v
    return _pin["v"]


_pin_state = {"n": None, "last": 0.0}


def _pin_state_load():
    """the saved count, read once per manager run (the counter in memory decides after that). No file: no failures.
    A file that cannot be read or parsed counts as a full lock from now, so a storage error never lifts the limit."""
    try:
        with open(PIN_FAILS_FILE) as f:
            n, last = f.read().strip().split()
        return max(0, int(n)), float(last)
    except FileNotFoundError:
        return 0, 0.0
    except (OSError, ValueError) as e:
        log("pin-fails unreadable, PIN entry locked", repr(e))
        return PIN_MAX_FAILS, time.time()


def _pin_state_save(n, last):
    """keep the count across manager restarts; on a write error the counter in memory still enforces the limit"""
    try:
        if n == 0:
            try:
                os.remove(PIN_FAILS_FILE)
            except FileNotFoundError:
                pass
            return
        _publish(PIN_FAILS_FILE, "%d %d" % (n, int(last)))
    except OSError as e:
        log("pin-fails not saved (the limit still holds until the manager closes)", repr(e))


def pin_attempt(given):
    """one PIN attempt: the lock check, the comparison and the count update happen under one lock, so parallel
    requests cannot try more PINs than the limit. Returns ("ok" | "wrong" | "locked", seconds the lock has left)."""
    with _pin_lock:
        if _pin_state["n"] is None:
            _pin_state["n"], _pin_state["last"] = _pin_state_load()
        now = time.time()
        n, last = _pin_state["n"], _pin_state["last"]
        if n >= PIN_MAX_FAILS:
            left = last + PIN_LOCK_SECONDS - now
            if left > 0:
                return "locked", left
            n = 0  # lock expired: the next wrong PIN starts a fresh count
        if secrets.compare_digest(str(given).encode(), pin().encode()):
            _pin_state["n"], _pin_state["last"] = 0, 0.0
            _pin_state_save(0, 0)
            return "ok", 0
        n += 1
        _pin_state["n"], _pin_state["last"] = n, now
        _pin_state_save(n, now)
        return ("locked", PIN_LOCK_SECONDS) if n >= PIN_MAX_FAILS else ("wrong", 0)


def lunapub_until(uri, payload, done, timeout=300, poll=None):
    """subscribe and read replies until done(text so far) is true (the install/remove finished), poll() is true
    (checked every 2 s: luna-send-pub may not flush its replies into a pipe) or the timeout"""
    args = ["luna-send-pub", "-n", "200", "-w", str(int(timeout * 1000)), uri, json.dumps(payload)]
    out = []
    try:
        pr = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, start_new_session=True)
    except Exception as e:
        return "error: %r" % (e,)

    def kill():
        try:
            os.killpg(pr.pid, 9)
        except OSError:
            pass
    t = threading.Timer(timeout, kill)
    t.start()
    if poll:
        def watch():
            hit = None
            while pr.poll() is None:
                time.sleep(2)
                if poll():
                    hit = hit or time.time()
                    if time.time() - hit >= 6:  # files are there; give appinstalld a moment to register the app
                        kill()
                        return
        threading.Thread(target=watch, daemon=True).start()
    try:
        for line in pr.stdout:
            out.append(line)
            if done("".join(out)):
                break
    finally:
        t.cancel()
        kill()
        pr.wait()
    return "".join(out)


def lunapub(uri, payload, n=1, wait_ms=0, timeout=60):
    args = ["luna-send-pub", "-n", str(n)]
    if wait_ms:
        args += ["-w", str(wait_ms)]
    args += [uri, json.dumps(payload)]
    try:
        r = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, universal_newlines=True)
        return r.stdout
    except Exception as e:
        return "error: %r" % (e,)



# ---- TV remote / screen / touch from the phone page (v253) ----
# Manager may stay alive while panel is dark (standby/background). Wake panel is a Luna call;
# true power-off needs Wake-on-LAN (LG setting) and then manager must start again. Private Luna
# services may be denied to a developer app: try luna-send then luna-send-pub, log both, honest UI.
TV_REMOTE_FILE=os.path.join(RUN,"tv-remote.json")
def _luna_try(uri,payload,timeout=8):
    outs=[]
    for exe in ("luna-send","luna-send-pub"):
        try:
            r=subprocess.run([exe,"-n","1",uri,json.dumps(payload)],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout,universal_newlines=True)
            out=(r.stdout or "").strip(); outs.append(exe+": "+out[:300])
            if '"returnValue":true' in out.replace(" ","") or '"returnValue": true' in out:
                log("tv-remote ok",uri,exe,out[:200]); return True,out
        except Exception as e:
            outs.append(exe+": "+repr(e))
    log("tv-remote FAILED",uri," | ".join(outs)[:600])
    return False," | ".join(outs)

def tv_network():
    macs=[]
    try:
        for name in sorted(os.listdir("/sys/class/net")):
            if name=="lo": continue
            try:
                mac=open("/sys/class/net/%s/address"%name).read().strip()
                state=open("/sys/class/net/%s/operstate"%name).read().strip()
            except OSError: continue
            if re.match(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$",mac,re.I) and mac!="00:00:00:00:00:00":
                macs.append((0 if state=="up" else 1,name,mac))
    except OSError: pass
    macs.sort(); mac=macs[0][2] if macs else ""; ip=""
    try: ip=tv_ip()
    except Exception: pass
    data={"mac":mac,"ip":ip,"iface":macs[0][1] if macs else ""}
    try:
        old=json.load(open(TV_REMOTE_FILE))
        if isinstance(old,dict):
            data["mac"]=mac or old.get("mac",""); data["ip"]=ip or old.get("ip","")
    except Exception: pass
    try:
        os.makedirs(RUN,exist_ok=True); _publish(TV_REMOTE_FILE,json.dumps(data),0o600)
    except Exception: pass
    return data

def wol_send(mac,ip=""):
    try: raw=bytes.fromhex(mac.replace(":","").replace("-",""))
    except Exception: return False,"немає MAC телевізора"
    if len(raw)!=6: return False,"поганий MAC телевізора"
    pkt=b"\xff"*6+raw*16; targets=["255.255.255.255"]
    if ip and ip.count(".")==3: targets.append(ip.rsplit(".",1)[0]+".255")
    sent=0
    for host in targets:
        for port in (9,7):
            try:
                so=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); so.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)
                so.sendto(pkt,(host,port)); so.close(); sent+=1
            except OSError as e: log("wol failed",host,port,repr(e))
    log("wol sent",mac,targets,sent)
    return sent>0,("Wake-on-LAN надіслано на %s. У LG має бути увімкнено Wake on LAN / Mobile TV On."%mac if sent else "Wake-on-LAN не надіслано")


# ---- SSAP websocket route (LG remote protocol on the TV itself) ----
# v253 Luna private services are denied to a dev app on this firmware (pointer socket
# PermissionError, nav keys refused, capture no image). SSAP is the route LG phone
# remotes use: ws://127.0.0.1:3000 / wss://127.0.0.1:3001, one pairing prompt on the
# TV screen, client-key kept in run/ssap-client-key (0600). Pointer input then comes
# from ssap getPointerInputSocket (a websocket, not the denied unix socket).
SSAP_KEY_FILE=os.path.join(RUN,"ssap-client-key")
_ssap={"ws":None,"ptr":None,"lock":threading.Lock(),"seq":0}
class _WS:
    def __init__(self,url,timeout=6):
        u=urllib.parse.urlparse(url); self.buf=b""
        host=u.hostname or "127.0.0.1"; port=u.port or (443 if u.scheme=="wss" else 80)
        raw=socket.create_connection((host,port),timeout=timeout)
        if u.scheme=="wss":
            ctx=ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE
            raw=ctx.wrap_socket(raw,server_hostname=host)
        self.sock=raw; self.sock.settimeout(timeout)
        key=base64.b64encode(os.urandom(16)).decode()
        path=u.path or "/"
        if u.query: path+="?"+u.query
        req=("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
             "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"%(path,host,port,key))
        self.sock.sendall(req.encode()); data=b""
        while b"\r\n\r\n" not in data:
            chunk=self.sock.recv(4096)
            if not chunk: raise OSError("websocket handshake closed")
            data+=chunk
            if len(data)>65536: raise OSError("websocket handshake too big")
        head,self.buf=data.split(b"\r\n\r\n",1)
        if b" 101" not in head.split(b"\r\n")[0]: raise OSError("websocket refused: "+head.split(b"\r\n")[0].decode("utf-8","replace"))
    def _read(self,n):
        while len(self.buf)<n:
            chunk=self.sock.recv(65536)
            if not chunk: raise OSError("websocket closed")
            self.buf+=chunk
        out,self.buf=self.buf[:n],self.buf[n:]; return out
    def send_text(self,text):
        data=text.encode(); mask=os.urandom(4); n=len(data)
        head=bytes([0x81,(0x80|n) if n<126 else (0x80|126)])
        if n>=126: head+=struct.pack(">H",n)
        self.sock.sendall(head+mask+bytes(b^mask[i%4] for i,b in enumerate(data)))
    def recv_text(self,timeout=6):
        self.sock.settimeout(timeout); frag=b""
        while True:
            h=self._read(2); fin=h[0]&0x80; op=h[0]&0x0f; n=h[1]&0x7f
            if n==126: n=struct.unpack(">H",self._read(2))[0]
            elif n==127: n=struct.unpack(">Q",self._read(8))[0]
            if h[1]&0x80: self._read(4)
            payload=self._read(n) if n else b""
            if op==9: continue
            if op==8: raise OSError("websocket closed by TV")
            frag+=payload
            if fin: return frag.decode("utf-8","replace")
    def close(self):
        try: self.sock.close()
        except Exception: pass

SSAP_PERMS=["LAUNCH","LAUNCH_WEBAPP","APP_TO_APP","CLOSE","TEST_OPEN","TEST_PROTECTED",
 "CONTROL_AUDIO","CONTROL_DISPLAY","CONTROL_INPUT_JOYSTICK","CONTROL_INPUT_MEDIA_RECORDING",
 "CONTROL_INPUT_MEDIA_PLAYBACK","CONTROL_INPUT_TV","CONTROL_POWER","READ_APP_STATUS",
 "READ_CURRENT_CHANNEL","READ_INPUT_DEVICE_LIST","READ_NETWORK_STATE","READ_RUNNING_APPS",
 "READ_TV_CHANNEL_LIST","WRITE_NOTIFICATION_TOAST","READ_POWER_STATE","READ_COUNTRY_INFO",
 "CONTROL_INPUT_TEXT","CONTROL_MOUSE_AND_KEYBOARD","READ_INSTALLED_APPS","CONTROL_SETTINGS"]
def _ssap_connect():
    if _ssap["ws"]: return _ssap["ws"]
    key=""
    try: key=open(SSAP_KEY_FILE).read().strip()
    except OSError: pass
    errs=[]
    for url in ("ws://127.0.0.1:3000","wss://127.0.0.1:3001"):
        try:
            ws=_WS(url,timeout=5)
            payload={"forcePairing":False,"pairingType":"PROMPT",
                     "manifest":{"manifestVersion":1,"appVersion":"1.0",
                       "signed":{"created":"20261219","appId":"io.github.sarahahzub.webosatl",
                                 "vendorId":"sidebot","localizedAppNames":{"":"ATL WebOS"},
                                 "localizedVendorNames":{"":"Sideb0t"},"permissions":SSAP_PERMS,
                                 "serial":"atl-webos-remote"},
                       "permissions":SSAP_PERMS}}
            if key: payload["client-key"]=key
            ws.send_text(json.dumps({"type":"register","id":"register_0","payload":payload}))
            deadline=time.time()+25
            while time.time()<deadline:
                msg=json.loads(ws.recv_text(timeout=max(1,deadline-time.time())))
                pl=msg.get("payload") or {}
                if msg.get("type")=="registered" or pl.get("client-key"):
                    if pl.get("client-key"):
                        try:
                            os.makedirs(RUN,exist_ok=True); _publish(SSAP_KEY_FILE,pl["client-key"],0o600)
                        except OSError: pass
                    _ssap["ws"]=ws; log("ssap paired",url); return ws
                if msg.get("type")=="error": raise OSError("SSAP pairing refused: "+str(pl)[:160])
                # type=response pairingType PROMPT: waiting for OK on the TV screen
            ws.close(); errs.append(url+": pairing timeout")
        except Exception as e:
            errs.append(url+": "+repr(e))
    raise OSError("SSAP недоступний ("+"; ".join(errs)[:300]+"). На екрані телевізора має з'явитися запит парування ATL WebOS — натисни OK/Дозволити пультом і спробуй ще раз.")
def ssap_request(uri,payload=None,timeout=8):
    with _ssap["lock"]:
        for attempt in (1,2):
            try:
                ws=_ssap_connect(); _ssap["seq"]+=1; rid="req_%d"%_ssap["seq"]
                ws.send_text(json.dumps({"type":"request","id":rid,"uri":uri,"payload":payload or {}}))
                deadline=time.time()+timeout
                while time.time()<deadline:
                    msg=json.loads(ws.recv_text(timeout=max(1,deadline-time.time())))
                    if msg.get("id")!=rid: continue
                    if msg.get("type")=="error": raise OSError(str(msg.get("payload"))[:200])
                    return msg.get("payload") or {}
                raise OSError("SSAP timeout "+uri)
            except Exception:
                if _ssap["ws"]:
                    _ssap["ws"].close(); _ssap["ws"]=None; _ssap["ptr"]=None
                if attempt==2: raise
def _ssap_pointer():
    if _ssap["ptr"]: return _ssap["ptr"]
    pl=ssap_request("ssap://com.webos.service.networkinput/getPointerInputSocket")
    path=pl.get("socketPath") or ""
    if not path: raise OSError("SSAP pointer socketPath empty: "+str(pl)[:160])
    if path.startswith("/"):
        raise PermissionError("pointer socket is a unix path webOS denies: "+path)
    _ssap["ptr"]=_WS(path,timeout=5); log("ssap pointer ok"); return _ssap["ptr"]
def _ssap_button(name):
    ptr=_ssap_pointer(); ptr.send_text("type:button\nname:%s\n\n"%name); return True
def _atl_fifo_key(code):
    """Manager-internal fallback: nav key straight into running ATL apps' ti.in FIFO
    (xdgshim 'k <evdev> <state>'). Works inside ATL apps even when webOS refuses
    every remote route; it cannot drive webOS itself. Returns apps reached."""
    sent=0
    try: names=sorted(os.listdir(APPS))
    except OSError: return 0
    for name in names:
        if not name.startswith(PREFIX): continue
        fifo=os.path.join(APPS,name,"run","ti.in")
        try:
            if not stat.S_ISFIFO(os.stat(fifo).st_mode): continue
            fd=os.open(fifo,os.O_WRONLY|os.O_NONBLOCK)
            try:
                os.write(fd,("k %d 1\nk %d 0\n"%(code,code)).encode()); sent+=1
            finally: os.close(fd)
        except OSError: continue
    if sent: log("atl fifo key",code,"apps",sent)
    return sent

_TV_KEYS={"up":("UP",103),"down":("DOWN",108),"left":("LEFT",105),"right":("RIGHT",106),"ok":("ENTER",28),"back":("BACK",412),"home":("HOME",102),"menu":("MENU",139),"exit":("EXIT",174),"info":("INFO",358),"power":("POWER",116),"volup":("VOLUMEUP",115),"voldown":("VOLUMEDOWN",114),"mute":("MUTE",113)}
def dark_mode():
    try: return open(os.path.join(RUN,"dark-mode.txt")).read().strip() in ("black","clock")
    except OSError: return False
def set_dark(mode):
    try: os.makedirs(RUN,exist_ok=True)
    except OSError: pass
    if mode: _publish(os.path.join(RUN,"dark-mode.txt"),mode,0o644)
    else:
        try: os.remove(os.path.join(RUN,"dark-mode.txt"))
        except OSError: pass
def dark_guard_loop():
    """Dark panel stays dark: apps popping to foreground must not wake it.
    Black: re-darken if panel came on. Clock: keep clock overlay present."""
    while True:
        time.sleep(5)
        try:
            if not dark_mode(): continue
            mode=open(os.path.join(RUN,"dark-mode.txt")).read().strip()
            # screensaver overlay only (black/clock), never panel power off:
            # keep the overlay request present, manager and relay stay alive
            if not os.path.exists(os.path.join(RUN,"clock.req")):
                _publish(os.path.join(RUN,"clock.req"),mode or "black",0o644)
        except Exception as e:
            log("dark guard failed",repr(e)[:160])
def tv_remote(action,body=None):
    body=body or {}; net=tv_network()
    if action=="wol": return wol_send(net.get("mac",""),net.get("ip",""))
    if action=="sleep_panel":
        _mode=""
        try: _mode=open(os.path.join(RUN,"screenoff-mode.txt")).read().strip()
        except OSError: pass
        _mode=_mode if _mode in ("black","clock") else "black"
        set_dark(_mode)
        os.makedirs(RUN,exist_ok=True); _publish(os.path.join(RUN,"clock.req"),_mode,0o644)
        return True,("Годинник-заставка поверх екрана, живлення не вимикаю, менеджер живий. Тап або будь-яка клавіша будить." if _mode=="clock"
                     else "Чорна заставка поверх екрана, живлення не вимикаю, менеджер живий. Тап або будь-яка клавіша будить.")
    if action=="wake_panel":
        set_dark("")
        try: os.remove(os.path.join(RUN,"clock.req"))
        except OSError: pass
        return True,"заставку прибрано, екран увімкнено"
    if action=="launch_atl":
        try:
            ssap_request("ssap://system.launcher/launch",{"id":MANAGER_ID}); return True,"ATL WebOS відкрито на телевізорі (SSAP)"
        except Exception as e: log("ssap launch failed",repr(e))
        ok,out=_luna_try("luna://com.webos.applicationManager/launch",{"id":MANAGER_ID})
        return ok,("ATL WebOS відкрито на телевізорі" if ok else "не вдалося відкрити ATL: "+out[:200])
    if action=="home":
        try:
            _ssap_button("HOME"); return True,"домашній екран телевізора (SSAP)"
        except Exception as e: log("ssap home failed",repr(e))
        ok,out=_luna_try("luna://com.webos.applicationManager/launch",{"id":"com.webos.app.home"})
        if ok: return True,"домашній екран телевізора"
    if action in ("volup","voldown","mute"):
        meth={"volup":"volumeUp","voldown":"volumeDown","mute":"setMute"}[action]
        payload={"mute":True} if action=="mute" else {}
        try:
            ssap_request("ssap://audio/"+meth,payload); return True,"гучність: "+action+" (SSAP)"
        except Exception as e: log("ssap audio failed",repr(e))
        ok,out=_luna_try("luna://com.webos.audio/"+meth,payload)
        if ok: return True,"гучність: "+action
    if action in _TV_KEYS:
        name,code=_TV_KEYS[action]
        try:
            _ssap_button(name); return True,"клавіша "+name+" надіслана (SSAP)"
        except Exception as e:
            log("ssap button failed",name,repr(e)); ssap_err=str(e)
        ok,out=_luna_try("luna://com.webos.service.networkinput/sendSpecialKey",{"key":name})
        if not ok: ok,out=_luna_try("luna://com.webos.service.networkinput/test/sendKeyCode",{"keyCode":code})
        if ok: return True,"клавіша "+name+" надіслана"
        n=_atl_fifo_key(code)
        if n: return True,"клавіша "+name+" пішла всередину ATL-застосунку (webOS пульт не дав; поза ATL ця клавіша не працює)"
        return False,"клавіша "+name+" не пішла. "+ssap_err[:300]+" Відкрий ATL-застосунок — тоді стрілки/OK/Назад працюють напряму всередині нього."
    if action in ("tap","swipe"):
        try:
            x=max(0,min(1919,int(float(body.get("x",0))*1920))); y=max(0,min(1079,int(float(body.get("y",0))*1080)))
            x2=max(0,min(1919,int(float(body.get("x2",body.get("x",0)))*1920))); y2=max(0,min(1079,int(float(body.get("y2",body.get("y",0)))*1080)))
        except Exception: return False,"погані координати дотику"
        try:
            ptr=_ssap_pointer()
            ptr.send_text("type:move\nx:%d\ny:%d\ndown:0\n\n"%(x,y))
            if action=="swipe":
                for i in range(1,9):
                    ptr.send_text("type:move\nx:%d\ny:%d\ndown:1\n\n"%(int(x+(x2-x)*i/8),int(y+(y2-y)*i/8))); time.sleep(0.03)
            ptr.send_text("type:click\nx:%d\ny:%d\ndown:0\n\n"%(x2 if action=="swipe" else x,y2 if action=="swipe" else y))
            log("ssap touch ok",action,x,y,x2,y2)
            return True,("тап %d,%d на телевізорі (SSAP)"%(x,y) if action=="tap" else "свайп на телевізорі (SSAP)")
        except Exception as e:
            log("ssap touch failed",repr(e)); ssap_err=str(e)
        # Luna pointer socket: denied (PermissionError) on this firmware, kept as last try.
        ok,out=_luna_try("luna://com.webos.service.networkinput/getPointerInputSocket",{})
        sock=""
        m=re.search(r'"socketPath"\s*:\s*"([^"]+)"',out or "")
        if m: sock=m.group(1)
        if sock:
            try:
                so=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); so.settimeout(3); so.connect(sock)
                def send(t,xx,yy): so.sendall(("type:%s\nx:%d\ny:%d\n\n"%(t,xx,yy)).encode())
                send("move",x,y); send("button",x,y)
                if action=="swipe":
                    for i in range(1,9): send("move",int(x+(x2-x)*i/8),int(y+(y2-y)*i/8)); time.sleep(0.03)
                so.close(); log("tv touch ok",action,x,y,x2,y2)
                return True,("тап %d,%d на телевізорі"%(x,y) if action=="tap" else "свайп на телевізорі")
            except Exception as e:
                log("tv touch socket failed",repr(e)); out=repr(e)
        return False,"сенсорний ввід не пішов. "+ssap_err[:300]+" Межа чесно: тап/свайп поза ATL працює тільки через SSAP після парування на екрані ТВ."
    return False,"невідома команда пульта"

def tv_screen():
    """(jpeg_bytes,error) low-res capture. Tries SSAP then Luna, several services,
    methods, formats and output paths (capture service may not write into RUN).
    Panel off / denied = honest Ukrainian error with the last service replies."""
    errs=[]
    paths=[os.path.join(RUN,"tv-screen.jpg"),"/tmp/atlnr-tv-screen.jpg",
           "/media/developer/temp/atlnr-tv-screen.jpg"]
    def grab(path):
        try: data=open(path,"rb").read()
        except OSError: return b""
        if data[:2]==b"\xff\xd8" and len(data)>1000: return data
        if data[:8]==b"\x89PNG\r\n\x1a\n" and len(data)>1000: return data
        return b""
    for uri in ("ssap://com.webos.service.capture/executeOneShot",
                "ssap://com.webos.service.tv.capture/executeOneShot",
                "ssap://com.webos.screenshot/executeOneShot"):
        for path in paths:
            try: os.unlink(path)
            except OSError: pass
            try:
                pl=ssap_request(uri,{"path":path,"method":"DISPLAY","format":"JPG","width":960,"height":540},timeout=10)
                data=b""
                for _ in range(30):
                    data=grab(path)
                    if data: break
                    time.sleep(0.1)
                if data: log("tv screen ssap ok",uri,path,len(data)); return data,""
                errs.append(uri.rsplit("/",2)[-2]+": "+str(pl)[:120])
            except Exception as e:
                log("tv screen ssap failed",uri,path,repr(e)); errs.append(uri.rsplit("/",2)[-2]+": "+str(e)[:120])
            break  # other paths only help if service accepted; Luna loop tries them
    for svc in ("com.webos.service.tv.capture","com.webos.service.capture","com.webos.screenshot"):
        for method in ("DISPLAY","SCREEN"):
            for path in paths:
                try: os.unlink(path)
                except OSError: pass
                ok,out=_luna_try("luna://%s/executeOneShot"%svc,{"path":path,"method":method,"format":"JPG","width":960,"height":540},timeout=10)
                data=b""
                for _ in range(30):
                    data=grab(path)
                    if data: break
                    time.sleep(0.1)
                if data: log("tv screen ok",svc,method,path,len(data)); return data,""
                errs.append("%s %s: %s"%(svc,method,(out or "")[:120]))
                if ok: break
    return b"",("Екран на телефоні недоступний: webOS забороняє capture менеджеру і через SSAP, і через Luna. "
        "Натисни будь-яку клавішу пульта тут — якщо на ТВ з'явиться запит парування ATL WebOS, дозволь пультом і спробуй ще раз. "
        "Якщо запиту нема, ця прошивка картинку екрана не віддає взагалі; пульт і тап після парування можуть працювати без картинки. "
        "Відповіді сервісів: "+" | ".join(errs[-4:])[:400])

def diagnostics_state():
    try:
        lights,line=tv_status()
    except Exception as e:
        return {"lights":[],"line":"","explain":"діагностика не прочиталася: %r"%e}
    d={x[1]:x for x in lights}
    gpu=d.get("Screen on GPU",("none","","")); skia=d.get("Skia on GPU",("none","","")); vid=d.get("HW video",("none","","")); av=d.get("A/V pipeline",("none","",""))
    if gpu[0]=="bad":
        expl="Червоний GPU = інтерфейс малюється на CPU (Mali-G52 / webOS 8.4 перевірка вікна не пройшла). Skia-warning — наслідок цього. Відео декодує окремий TV-декодер Starfish/NDL, не GPU: сірий A/V означає, що кадр відео ще не дійшов до декодера, а не що GPU блокує фільм. Старт фільму ламає передача stream/player intent."
    elif gpu[0]=="ok":
        expl="GPU малює інтерфейс. Відео окремо декодує TV-декодер Starfish/NDL; A/V стане зеленим тільки після першого показаного кадру."
    else:
        expl="GPU ще не перевірено реальним застосунком. Відео декодує окремий TV-декодер Starfish/NDL; сірий A/V = кадр ще не показано."
    return {"lights":[{"state":a,"label":b,"detail":c} for a,b,c in lights],"line":line,"explain":expl,
            "gpu":gpu[0],"skia":skia[0],"video":vid[0],"av":av[0]}

# ------------------------------------------------------------------ apps
_GDEPS_CACHE = {}


def google_deps_cached(appid):
    """Google-dependency report for an installed app (apkinfo.google_deps), cached by APK size/mtime."""
    apk = os.path.join(APPS, appid, "app.apk")
    try:
        st = os.stat(apk)
        key = (appid, st.st_size, int(st.st_mtime))
    except OSError:
        return []
    if key not in _GDEPS_CACHE:
        try:
            _GDEPS_CACHE[key] = apkinfo.google_deps(apk)
        except Exception:
            _GDEPS_CACHE[key] = []
    return _GDEPS_CACHE[key]

def app_there(appid):
    """the app is installed. webOS 3 removes only the files that were in the app's package: its folder stays, with the
    run/ of an app that was opened, and often only root may delete that"""
    try:
        names = os.listdir(os.path.join(APPS, appid))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True  # not known
    return any(n in names for n in ("appinfo.json", "apk.conf", "app.apk"))


def _run_afresh(appid):
    """an app installed into the folder of a removed one starts without its state, which may be another user's by now"""
    run = os.path.join(APPS, appid, "run")
    old = "%s.old-%d" % (run, time.time())
    try:
        os.rename(run, old)
        os.mkdir(run)
        os.chmod(run, 0o777)
    except OSError as e:
        log("the removed %s's run folder stays in use:" % appid, repr(e))
        return
    shutil.rmtree(old, ignore_errors=True)  # the rest is the app's own: run.sh


def installed():
    out = []
    for d in sorted(os.listdir(APPS)):
        if not d.startswith(PREFIX) or not app_there(d):
            continue
        conf = {}
        try:
            for line in open(os.path.join(APPS, d, "apk.conf")):
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    conf[k] = v
        except OSError:
            pass
        try:
            title = json.load(open(os.path.join(APPS, d, "appinfo.json"))).get("title", d)
        except (OSError, ValueError):
            title = d
        st = read_settings(d)
        try:
            size = os.path.getsize(os.path.join(APPS, d, "app.apk"))
        except OSError:
            size = 0
        out.append({"id": d, "title": title, "pkg": conf.get("PKG", ""), "leanback": conf.get("LEANBACK") == "1",
                    "dpad": st.get("DPAD") or conf.get("DPAD") or "keys",
                    "startup": startup_mode(d),
                    "uhd": "on" if st.get("ENV_ATL_HWDEC_4K") == "1" else "off",
                    "mic": "on" if "ENV_ATL_UGLY_ENABLE_MICROPHONE" in st else "off",
                    "buffers": "small" if st.get("ENV_ATL_SKIA_MALLOC") == "0" else "auto",
                    "cursor": st.get("SOFTCURSOR", "1") != "0", "hw": st.get("HWDEC", "1") != "0", "skia": "off" if st.get("SKIA") == "0" else "gpu",
                    "av": "old" if st.get("ENV_ATL_AV_MODE", "B").upper() != "B" else "new",
                    "mb": round(size / 1048576.0, 1),
                    "ver": app_version(d) or "",
                    "xl": extra_requested(d),
                    "xl_once": not launcher_keeps_extra(d),
                    "gdeps": google_deps_cached(d), "sizes": app_sizes(d),
                    "usb": app_usb_state(d),
                    "usb_cache_bad": storage_files.usb_cache_has_zero_bytes(os.path.join(APPS, d))})
    return out


# ---------------------------------------------------------------- installed-apps registry (external players)
# run/installed-apps.json: every installed ATL app's package, webOS id, exported activities and intent
# filters, parsed from its APK by apkinfo.intent_info. Each app's launcher exports its path as
# ATL_INSTALLED_REGISTRY; the runtime answers queryIntentActivities/getPackageInfo for peer apps from it
# (an app jail cannot read another app's app.apk), and the launch bridge resolves package -> webOS id
# through it. Rebuilt when the app set or an APK's size/mtime changes (cache in run/registry-cache.json).
REGISTRY = os.path.join(RUN, "installed-apps.json")
_registry_lock = threading.Lock()


def write_installed_registry():
    with _registry_lock:
        try:
            cache = json.load(open(os.path.join(RUN, "registry-cache.json")))
        except (OSError, ValueError):
            cache = {}
        apps, new_cache = [], {}
        for a in installed():
            apk = os.path.join(APPS, a["id"], "app.apk")
            try:
                st = os.stat(apk)
                key = "%d:%d" % (st.st_size, int(st.st_mtime))
            except OSError:
                continue
            ent = cache.get(a["id"])
            if not ent or ent.get("key") != key:
                try:
                    ent = {"key": key, "info": apkinfo.intent_info(apk)}
                except Exception as e:
                    log("registry: cannot parse", a["id"], repr(e))
                    continue
            new_cache[a["id"]] = ent
            info = ent["info"]
            apps.append({"package": info.get("package") or a["pkg"], "appid": a["id"], "label": a["title"],
                         "activities": info.get("activities", []), "queries": info.get("queries", [])})
        data = json.dumps({"version": 1, "apps": apps}, ensure_ascii=False)
        # ATL_PEER_APPS: the runtime's peer list ("<package>\t<apk path>" per line, patch zz95123).
        # Without it queryIntentActivities/getPackageInfo see only the app itself on webOS, so an
        # external-player list stays empty. App folders are 0777 and app.apk 0644, so a peer app
        # can parse the manifest; its private data stays 0700.
        peers = "".join("%s\t%s\n" % (a["package"], os.path.join(APPS, a["appid"], "app.apk"))
                        for a in apps if a["package"])
        def _current(path):
            try:
                return open(path).read()
            except OSError:
                return None  # first run: no registry/cache/peer file yet, publish them below
        try:
            if _current(REGISTRY) != data:
                _publish(REGISTRY, data, 0o644)
            _publish(os.path.join(RUN, "registry-cache.json"), json.dumps(new_cache), 0o600)
            peer_path = os.path.join(RUN, "peer-apps.txt")
            if _current(peer_path) != peers:
                _publish(peer_path, peers, 0o644)
        except OSError as e:
            log("registry not written:", repr(e))
        return apps


def registry_app(package):
    """the registry entry for an Android package, or None"""
    for a in write_installed_registry():
        if a["package"] == package:
            return a
    return None


# ---------------------------------------------------------------- developer mode (not ADB)
# Off by default. When the General-settings switch is on, the PIN-authenticated page API gains /api/dev/*:
# log tail, launch/stop of an installed app, and a shell as the manager user in the app's folder. This is
# NOT the ADB protocol: ATL has no adbd and no Android system to attach one to, and an app jail cannot be
# entered from the manager. The CLI client is atldev.py next to this file. Nothing here listens anywhere
# new: same port 8792, same PIN session, and every endpoint refuses while the switch is off.
DEV_LOG_FILES = ("app.log", "nr.log", "shim.log", "vdec.log", "runs.log")


def dev_enabled():
    return read_general().get("devmode") == "on"


def dev_log(appid, name, tail=200):
    if not appid.startswith(PREFIX) or "/" in appid or name not in DEV_LOG_FILES:
        return False, "unknown app or log"
    p = os.path.join(APPS, appid, "run", name)
    try:
        lines = open(p, errors="replace").read().splitlines()
    except OSError as e:
        return False, "cannot read %s: %s" % (name, e)
    return True, "\n".join(lines[-max(1, min(int(tail or 200), 2000)):]) + "\n"


def dev_launch(appid, params=None):
    if "/" in appid or not re.match(r"^[A-Za-z0-9_.-]+$",appid or ""):
        return False, "unknown app"
    if appid.startswith(PREFIX) and not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    # SSAP launcher brings the app to the foreground; Luna launch can start it hidden.
    try:
        pl=ssap_request("ssap://system.launcher/launch",{"id":appid,"params":params or {}},timeout=8)
        log("dev_launch ssap foreground",appid,pl)
        # verify it actually rose; retry once via Luna if foreground is something else
        for _ in range(10):
            time.sleep(1)
            fg=foreground_app()
            if fg.get("appId")==appid:
                return True,json.dumps({"foreground":appid,"reply":pl},ensure_ascii=False)[:500]
        log("dev_launch not foreground yet, luna retry",appid,fg)
        r=lunapub("luna://com.webos.applicationManager/launch",{"id":appid,"params":params or {}},wait_ms=5000)
        time.sleep(3); fg=foreground_app()
        return fg.get("appId")==appid,json.dumps({"foreground":fg.get("appId"),"want":appid,
            "msg":"застосунок піднімається довго після оновлення (компіляція), зачекай і перевір екран" if fg.get("appId")!=appid else "на екрані"},
            ensure_ascii=False)[:500]
    except Exception as e:
        log("dev_launch ssap failed, luna fallback",appid,repr(e))
    r = lunapub("luna://com.webos.applicationManager/launch", {"id": appid, "params": params or {}}, wait_ms=5000)
    return bool(r and r.get("returnValue")), json.dumps(r)[:500]
def foreground_app():
    for uri in ("ssap://com.webos.applicationManager/getForegroundAppInfo",
                "ssap://system.launcher/getForegroundAppInfo"):
        try:
            pl=ssap_request(uri,timeout=5); log("foreground",uri,pl); return pl
        except Exception as e: log("foreground failed",uri,repr(e))
    return {}

def tv_apps():
    """All TV apps (not only ATL): SSAP launch points / app list, Luna fallback."""
    seen={}
    for uri in ("ssap://com.webos.applicationManager/listLaunchPoints",
                "ssap://com.webos.applicationManager/listApps",
                "ssap://system.launcher/getAppList"):
        try:
            pl=ssap_request(uri,timeout=6)
            items=pl.get("launchPoints") or pl.get("apps") or pl.get("appList") or []
            for a in items:
                aid=a.get("id") or a.get("appId") or ""
                if aid and aid not in seen:
                    seen[aid]={"title":a.get("title") or aid,"id":aid}
            if seen: log("tv_apps",uri,len(seen)); break
        except Exception as e: log("tv_apps failed",uri,repr(e))
    if not seen:
        try:
            r=lunapub("luna://com.webos.applicationManager/listApps",{},wait_ms=5000)
            for a in (r.get("apps") or []):
                aid=a.get("id") or ""
                if aid: seen[aid]={"title":a.get("title") or aid,"id":aid}
            log("tv_apps luna",len(seen))
        except Exception as e: log("tv_apps luna failed",repr(e))
    return sorted(seen.values(),key=lambda a:a["title"].lower())

def arm_autostart():
    """Wake the two watchdog services; each owner service creates its own
    Activity Manager activities itself.

    285 root cause: the manager used to create both services' activities
    itself through luna-send-pub. An activity's creator/parent is then the
    luna-send-pub caller, not the service named in the callback, so Activity
    Manager could reject it, attribute it to a short-lived parent, or never
    deliver it to the owner service - the watchdog tick simply did not run
    and the manager was not revived after a self-update. Now the manager only
    wakes the owner services via their arm/watchdog methods (which also
    starts the new code after an update); each service self-arms on start
    and on its arm call: a precise 1m activity plus a valid smart 5m
    fallback (284 schedules, kept), foreground+persist (285)."""
    # 283 permanent access: watchdog services revive the manager unless an
    # explicit off flag exists (their jail may not read run/*.json, which
    # silently disabled the 282 watchdog). Flag only when both relay and
    # own remote are off. Written before waking anyone, so a wake can never
    # revive against a stale flag.
    try:
        on=bool(relay_state()["enabled"] or own_remote_state()["enabled"])
        for fp in (os.path.join(RUN,"watchdog-off"),"/tmp/atl-watchdog-off"):
            try:
                if on: os.unlink(fp)
                else: _publish(fp,"off",0o644)
            except OSError: pass
        log("watchdog permanent access", "on" if on else "off (relay+remote disabled)")
    except Exception as e: log("watchdog flag failed",repr(e)[:200])
    # Wake the manager's own service: its arm handler (and its start) creates
    # its autostart activities as their owner.
    try:
        r=lunapub("luna://%s.service/arm"%MANAGER_ID,{},wait_ms=15000,timeout=20)
        log("autostart service arm wake",str(r)[:500])
    except Exception as e: log("autostart service arm wake failed",repr(e)[:200])
    # Wake the second, independent watchdog in the clean helper: starting it
    # makes it create its own watchdog activities as their owner, and the
    # watchdog pass itself is a no-op while our heartbeat is fresh.
    try:
        r=lunapub("luna://%s.clean.service/watchdog"%MANAGER_ID,{},wait_ms=8000,timeout=15)
        log("clean watchdog wake",str(r)[:500])
    except Exception as e: log("clean watchdog wake failed",repr(e)[:200])

def dev_stop(appid):
    if not appid.startswith(PREFIX) or "/" in appid:
        return False, "unknown app"
    r = lunapub("luna://com.webos.applicationManager/closeByAppId", {"id": appid}, wait_ms=5000)
    return bool(r and r.get("returnValue")), json.dumps(r)[:500]


def dev_shell(appid, cmd):
    """one shell command as the manager user, cwd = the app folder (or the manager folder for id="").
    Developer mode + PIN session only; output capped, 20 s timeout."""
    if appid and (not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid))):
        return False, "unknown app"
    if not cmd or len(cmd) > 2000:
        return False, "empty or too long command"
    cwd = os.path.join(APPS, appid) if appid else D
    try:
        p = subprocess.run(["/bin/sh", "-c", cmd], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=20, universal_newlines=True, errors="replace")
        return p.returncode == 0, (p.stdout or "")[-65536:] + "\n[exit %d]" % p.returncode
    except subprocess.TimeoutExpired as e:
        return False, ((e.stdout or "")[-65536:] if isinstance(e.stdout, str) else "") + "\n[timeout 20s]"
    except OSError as e:
        return False, "cannot run: %s" % e


# ---------------------------------------------------------------- backup / restore (ADB-style, not ADB)
# Developer mode + PIN only. FULL backup by default: the whole app folder -- app.apk, appinfo/icon,
# launcher (bin/), run/home (private data, shared prefs, databases, files, cache), run/data,
# run/settings.conf. Cache (run/home/.cache, run/data/app.apk_) is excluded only with cache=0.
# Anything the manager user cannot read (app private data is 0700, another uid) is listed in the
# manifest as excluded with the reason -- never silently partial. NOT redacted: it is the user's
# own data and may contain tokens/accounts -- keep the file local, never upload it.
CACHE_DIRS = (os.path.join("run", "home", ".cache"), os.path.join("run", "data", "app.apk_"))


def dev_backup(appid, include_cache=False, include_apk=False):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return None, "unknown app"
    base = os.path.join(APPS, appid)
    # Owner-directed backup of his own data: android:allowBackup is recorded in the manifest
    # for information only and does not block capture (Helium greys those apps out; here the
    # owner explicitly wants his data regardless). Data only by default; APK only with apk=1.
    allow_backup = True
    try:
        allow_backup = apkinfo.intent_info(os.path.join(base, "app.apk")).get("allow_backup", True)
    except Exception:
        pass
    entries, excluded = [], []
    for root, dirs, files in os.walk(base):
        rel_root = os.path.relpath(root, base)
        if not include_cache and any(rel_root == c or rel_root.startswith(c + os.sep) for c in CACHE_DIRS):
            excluded.append({"path": rel_root, "reason": "cache excluded by flag"})
            dirs[:] = []
            continue
        if rel_root == "bin" or rel_root.startswith("bin" + os.sep):
            dirs[:] = []
            continue
        for fn in files:
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, base)
            if rel in ("appinfo.json", "icon.png"):
                continue
            if rel == "app.apk" and not include_apk:
                continue
            if not (rel.startswith("run" + os.sep) or rel == "app.apk"):
                continue
            if os.path.islink(full):
                excluded.append({"path": rel, "reason": "symlink -> %s" % os.readlink(full)})
                continue
            try:
                with open(full, "rb") as f:
                    f.read(1)
            except OSError as e:
                excluded.append({"path": rel, "reason": "unreadable by manager: %s" % e.strerror})
                continue
            entries.append(rel)
    manifest = {"package": appid[len(PREFIX):], "appid": appid, "date": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "full": True, "data_only": not include_apk, "allow_backup": allow_backup, "include_cache": bool(include_cache), "files": {}, "excluded": excluded}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in sorted(entries):
            full = os.path.join(base, rel)
            data = open(full, "rb").read()
            manifest["files"][rel] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            tar.add(full, arcname=rel)
        data = json.dumps(manifest, indent=1).encode()
        ti = tarfile.TarInfo("manifest.json"); ti.size = len(data); ti.mtime = int(time.time())
        tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue(), "full backup: %d files, %d excluded, %d bytes" % (len(entries), len(excluded), len(buf.getvalue()))


def dev_restore(appid, data):
    if not appid.startswith(PREFIX) or "/" in appid:
        return False, "unknown app"
    base = os.path.join(APPS, appid)
    try:
        tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
        manifest = json.loads(tar.extractfile("manifest.json").read().decode())
    except Exception as e:
        return False, "corrupt archive: %s" % e
    if manifest.get("package") != appid[len(PREFIX):]:
        return False, "manifest package %r does not match %r; refused" % (manifest.get("package"), appid[len(PREFIX):])
    members = {m.name: m for m in tar.getmembers() if m.isfile() and m.name != "manifest.json"}
    for name in members:
        if name.startswith("/") or ".." in name.split("/"):
            return False, "unsafe path in archive: %s; refused" % name
    for name, meta in manifest.get("files", {}).items():
        want = meta["sha256"] if isinstance(meta, dict) else meta
        if name not in members:
            return False, "archive is missing %s; refused" % name
        if hashlib.sha256(tar.extractfile(members[name]).read()).hexdigest() != want:
            return False, "hash mismatch for %s; refused" % name
    if not os.path.isdir(base):
        # clean install: install the APK from the archive through the normal manager path first,
        # which regenerates launcher/registry; then data+config are restored over it.
        if "app.apk" not in members:
            return False, "app not installed and archive has no app.apk; refused"
        os.makedirs(WORK, exist_ok=True)
        tmp = os.path.join(WORK, "restore-%d.apk" % threading.get_ident())
        with open(tmp, "wb") as f:
            f.write(tar.extractfile(members["app.apk"]).read())
        ok, msg = work(from_upload, tmp, "restore.apk")
        if not ok or not os.path.isdir(base):
            return False, "clean install from archive failed: %s" % msg
    try:
        dev_stop(appid)
    except Exception:
        pass
    n = 0
    for name, m in members.items():
        if name in ("app.apk",) or name.startswith("bin/") or name in ("appinfo.json", "icon.png"):
            continue  # regenerated by install; the archive copies stay as record
        dest = os.path.join(base, name)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(tar.extractfile(m).read())
        try:
            os.chmod(dest, m.mode or 0o644)
        except OSError:
            pass
        n += 1
    write_installed_registry()
    return True, "restored %d data/config files from full backup of %s (%d excluded at backup time)" % (
        n, manifest.get("date", "?"), len(manifest.get("excluded", [])))

# ---------------------------------------------------------------- Android Backup (.ab) import/export
# Unencrypted .ab: header lines (ANDROID BACKUP / version / compressed / encryption) + zlib tar
# with apps/<package>/... paths. Encrypted .ab (AES+password) is refused clearly -- password
# decryption is not built. Export writes the same unencrypted format (Helium/adb-style tools can
# read it; keystore-bound secrets may not be usable after restore anywhere).
AB_MAP = {"db": "databases", "shared_prefs": "shared_prefs", "files": "files", "cache": "cache",
          "no_backup": "no_backup", "r": "r", "sp": "shared_prefs", "f": "files", "c": "cache"}


def parse_ab(data):
    lines = data.split(b"\n", 4)
    if len(lines) < 5 or lines[0].strip() != b"ANDROID BACKUP":
        return None, "not an Android Backup (.ab) file"
    compressed, encryption = lines[2].strip(), lines[3].strip()
    if encryption != b"none":
        return None, "encrypted .ab (%s): password decryption is not built; export unencrypted from Helium/adb" % encryption.decode(errors="replace")
    payload = lines[4]
    if compressed == b"1":
        try:
            payload = zlib.decompress(payload)
        except zlib.error as e:
            return None, "corrupt .ab payload: %s" % e
    try:
        tar = tarfile.open(fileobj=io.BytesIO(payload), mode="r:")
    except Exception as e:
        return None, "corrupt .ab tar: %s" % e
    pkgs = {}
    for m in tar.getmembers():
        parts = m.name.split("/")
        if len(parts) >= 3 and parts[0] == "apps" and m.isfile():
            pkgs.setdefault(parts[1], []).append(m)
    if not pkgs:
        return None, "no apps/<package> data in .ab"
    return (tar, pkgs), ""


def dev_restore_ab(data):
    parsed, err = parse_ab(data)
    if parsed is None:
        return False, err
    tar, pkgs = parsed
    done, missing = [], []
    for pkg, members in sorted(pkgs.items()):
        appid = PREFIX + pkg
        base = os.path.join(APPS, appid)
        if not os.path.isdir(base):
            missing.append(pkg)
            continue
        try:
            dev_stop(appid)
        except Exception:
            pass
        n = 0
        for m in members:
            parts = m.name.split("/")
            if ".." in parts or len(parts) < 4:
                continue
            sub = AB_MAP.get(parts[2], parts[2])
            dest = os.path.join(base, "run", "home", sub, *parts[3:])
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(tar.extractfile(m).read())
            n += 1
        done.append("%s: %d files" % (pkg, n))
    if not done:
        return False, "no matching installed app for: %s -- install the app first, then restore" % ", ".join(missing)
    msg = "restored " + "; ".join(done)
    if missing:
        msg += "; not installed, skipped: " + ", ".join(missing)
    return True, msg


def dev_backup_ab(appid):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return None, "unknown app"
    pkg = appid[len(PREFIX):]
    base = os.path.join(APPS, appid, "run", "home")
    rev = {"databases": "db", "shared_prefs": "shared_prefs", "files": "files", "cache": "cache"}
    buf = io.BytesIO()
    n = 0
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for sub in ("databases", "shared_prefs", "files", "no_backup"):
            for root, dirs, files in os.walk(os.path.join(base, sub)):
                for fn in files:
                    full = os.path.join(root, fn)
                    if os.path.islink(full):
                        continue
                    try:
                        tar.add(full, arcname="apps/%s/%s/%s" % (pkg, rev.get(sub, sub),
                                  os.path.relpath(full, os.path.join(base, sub))))
                        n += 1
                    except OSError:
                        pass
    return b"ANDROID BACKUP\n5\n1\nnone\n" + zlib.compress(buf.getvalue()), "ab backup: %d files" % n


def app_version(appid):
    try:
        return json.load(open(os.path.join(APPS, appid, "appinfo.json"))).get("version")
    except (OSError, ValueError):
        return None


# Some TVs do not let the manager write into an app's folder (seen on webOS 4.10). What the page sets for the app then
# waits in run/apps/<app>/, and the app's launcher takes it over at its next start: settings.conf, extra-logging-on or
# -off, gpu-again. A write that works again removes what waited.
def _waiting(appid, name=""):
    return os.path.join(RUN, "apps", appid, name)


def _refused(e):
    return e.errno in (errno.EACCES, errno.EPERM, errno.EROFS)


def folder_facts(path):
    """owner and mode of a folder, for the log and the report"""
    try:
        st = os.stat(path)
        return "%o uid %d gid %d" % (st.st_mode & 0o7777, st.st_uid, st.st_gid)
    except OSError as e:
        return e.strerror or str(e)


def app_folder_facts(appid):
    d = os.path.join(APPS, appid)
    return "%s; run %s; bin %s; manager uid %d" % (folder_facts(d), folder_facts(os.path.join(d, "run")),
                                                   folder_facts(os.path.join(d, "bin")), os.getuid())


def _wait(appid, name, data, e):
    """keep what the app's folder refused (e)"""
    log("%s: %s not written (%s), it waits for the app's next start. Folder: %s" % (appid, name, e, app_folder_facts(appid)))
    d = _waiting(appid)
    if not os.path.isdir(d):
        os.makedirs(d)
        os.chmod(d, 0o777)  # the app, another uid, removes gpu-again
    _publish(_waiting(appid, name), data, 0o644)


def _waited(appid, *names):
    """these no longer wait; without names: nothing does"""
    if not names:
        shutil.rmtree(_waiting(appid), ignore_errors=True)
    for name in names:
        try:
            os.remove(_waiting(appid, name))
            os.rmdir(_waiting(appid))
        except OSError:  # it did not wait, or something else still does
            pass


def _saved(appid, text):
    """the page's message for something saved. An app whose launcher does not look into run/apps needs a new one"""
    if os.path.isdir(_waiting(appid)) and not launcher_takes_over(appid):
        upgrade_launcher_stamp(appid)
        if not launcher_takes_over(appid):
            return "saved. This TV does not let ATL WebOS change the app's files: tap Reinstall on the app once, then it applies"
    return text


def read_settings(appid):
    st = {}
    p = _waiting(appid, "settings.conf")
    try:
        for line in open(p if os.path.exists(p) else os.path.join(APPS, appid, "run", "settings.conf")):
            if "=" in line:
                k, v = line.rstrip("\n").split("=", 1)
                st[k] = v
    except OSError:
        pass
    return st


_settings_lock = threading.RLock()  # the page's requests and an install's preparation write the same file


def set_settings(*args, **changes):
    with _settings_lock:
        return _set_settings(*args, **changes)


def _set_settings(appid, dpad=None, cursor=None, hw=None, skia=None, av=None, startup=None, buffers=None, mic=None, uhd=None):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    st = read_settings(appid)
    if startup in ("normal", "speed"):
        st["STARTUP"] = startup
    if uhd == "on":  # sizes above 1080p on the TV's decoder: more memory, too much for some 1.2 GB TVs (AtlHwCaps)
        st["ENV_ATL_HWDEC_4K"] = "1"
    elif uhd == "off":
        st.pop("ENV_ATL_HWDEC_4K", None)
    if mic == "on":  # a USB or the TV's microphone, through the TV's sound server: off unless the user turns it on here
        st["ENV_ATL_UGLY_ENABLE_MICROPHONE"] = "1"
    elif mic == "off":
        st.pop("ENV_ATL_UGLY_ENABLE_MICROPHONE", None)
    if buffers == "small":
        st["ENV_ATL_SKIA_MALLOC"] = "0"
    elif buffers == "auto":
        st.pop("ENV_ATL_SKIA_MALLOC", None)
    if dpad in ("keys", "mouse"):
        st["DPAD"] = dpad
    if cursor is not None:
        st["SOFTCURSOR"] = "1" if cursor else "0"
    if hw is not None:
        st["HWDEC"] = "1" if hw else "0"
    if skia is not None:  # "off", "on" (Skia on the CPU), "gpu" (Skia on the GPU when GTK renders with GL); a bool from older pages
        st["SKIA"] = "gpu" if skia in (True, "on", "gpu") else "0"  # one Skia choice: GPU when possible, else CPU
    # the A/V pipeline: "new" sends the app's sound into the hardware video's pipeline, one clock for both
    # (ATL_AV_MODE=B, atlvdec's Mode B); "old" plays it through PulseAudio beside the video (Mode A). New is the
    # default (general.conf); both are written out, so an app whose launcher predates general.conf gets its choice
    if av == "new":
        st["ENV_ATL_AV_MODE"] = "B"
    elif av == "old":
        st["ENV_ATL_AV_MODE"] = "A"
    st.pop("WEBVIEW", None)  # the old per-app WebView setting: WebViews always run on the TV's engine now
    text = "".join("%s=%s\n" % kv for kv in sorted(st.items()))
    try:
        try:
            _publish(os.path.join(APPS, appid, "run", "settings.conf"), text, 0o644)
            _waited(appid, "settings.conf")
        except OSError as e:
            if not _refused(e):
                raise
            _wait(appid, "settings.conf", text, e)
    except OSError as e:
        return False, "cannot save (%s)" % e
    if skia == "gpu":
        # An explicit GPU selection retries a previous per-app crash fallback.
        try:
            if gpu_again(appid):
                return True, _saved(appid, "GPU drawing will retry on the next launch")
        except OSError:
            return False, "Cannot clear the previous GPU failure"
    return True, _saved(appid, "saved: applies the next time the app starts")


# ---------------------------------------------------------------- general settings (all apps)
# run/general.conf: the page's General settings. Every app's launcher reads its ENV_ lines before those of the app's
# apk.conf and settings.conf, so an app's own setting wins. Written at the manager's start (defaults) and by the page.
GENERAL = os.path.join(RUN, "general.conf")
# memguard: ATLMemoryGuard closes an app when the TV is about to run out of memory (below 10 MB free, or falling fast
# towards it), before webOS restarts the TV. On by default, at 10 MB (the runtime's own level is 20 MB): low enough
# that an app with a burst of memory (4K video) keeps running, still a margin before the TV restarts.
MEMGUARD_MB = 10
GENERAL_DEFAULTS = {"memguard": "on", "devmode": "off", "pinmode": "off", "locale": "uk_UA", "autobackup": "off", "remote": "standard", "uilang": "uk", "logsend": "off", "inputtrace": "on"}


def read_general():
    g = dict(GENERAL_DEFAULTS)
    try:
        for line in open(GENERAL):
            if line.startswith("MEMGUARD="):
                g["memguard"] = "on" if line.strip().endswith("=1") else "off"
            if line.startswith("DEVMODE="):
                g["devmode"] = "on" if line.strip().endswith("=1") else "off"
            if line.startswith("PINMODE="):
                g["pinmode"] = "on" if line.strip().endswith("=1") else "off"
            if line.startswith("LOCALE="):
                g["locale"] = line.strip().split("=",1)[1] or "uk_UA"
            if line.startswith("REMOTE="):
                g["remote"] = line.strip().split("=",1)[1] or "standard"
            if line.startswith("AUTOBACKUP="):
                g["autobackup"] = line.strip().split("=",1)[1] or "off"
            if line.startswith("UILANG="):
                g["uilang"] = "en" if line.strip().endswith("=en") else "uk"
            if line.startswith("LOGSEND="):
                g["logsend"] = "on" if line.strip().endswith("=1") else "off"
            if line.startswith("INPUTTRACE="):
                g["inputtrace"] = "on" if line.strip().endswith("=1") else "off"
    except OSError:
        pass
    return g


def _general_text(g):
    on = g.get("memguard") == "on"
    itrace = g.get("inputtrace", "on") == "on"
    return ("# written by the ATL WebOS manager (General settings); every app's launcher reads the ENV_ lines\n"
            "# before the app's own settings, so a setting made on an app wins\n"
            "MEMGUARD=%d\n"
            "# the new A/V pipeline (Mode B) for every app; an app set to Old has ENV_ATL_AV_MODE=A of its own\n"
            "ENV_ATL_AV_MODE=B\n"
            "# memory guard: close an app below this many MB free on the TV (0 = never)\n"
            "ENV_ATL_LOWMEM_EXIT_MB=%d\n"
            "# developer mode (page /api/dev/*, atldev.py; not ADB): off unless the General switch is on\n"
            "DEVMODE=%d\n"
            "# PIN code for the manager page: off by default (owner choice 2026-12-18); toggle in General settings\n"
            "PINMODE=%d\n"
            "# app locale (General settings): launchers export it as LANG/LC_ALL and ATL_LOCALE\n"
            "LOCALE=%s\nENV_LANG=%s.UTF-8\nENV_LC_ALL=%s.UTF-8\nENV_ATL_LOCALE=%s\n"
            "# scheduled backup of all app data while the manager is alive: off|daily|weekly\n"
            "AUTOBACKUP=%s\nREMOTE=%s\nENV_ATL_REMOTE_MAP=%s\n# manager page language: uk|en (owner choice, General settings / header)\nUILANG=%s\n# auto-send redacted crash log on crash (owner toggle, default off)\nLOGSEND=%d\n"
            "# InputTrace: one line per click/OK/scroll/key in the app log (tag InputTrace), masked BEFORE it is\n"
            "# written (password/PIN/OTP fields ***, e-mails/tokens redacted), 4000 lines per run; on by default\n"
            "INPUTTRACE=%d\nENV_ATL_INPUT_TRACE=%d\n" % (1 if on else 0, MEMGUARD_MB if on else 0, 1 if g.get("devmode") == "on" else 0,
                              1 if g.get("pinmode", "off") == "on" else 0,
                              g.get("locale","uk_UA"), g.get("locale","uk_UA"), g.get("locale","uk_UA"),
                              g.get("locale","uk_UA"), g.get("autobackup","off"), g.get("remote","standard"), g.get("remote","standard"), g.get("uilang","uk"), 1 if g.get("logsend","off") == "on" else 0,
                              1 if itrace else 0, 4000 if itrace else 0))


def write_general(g):
    text = _general_text(g)
    try:
        if open(GENERAL).read() == text:
            return True
    except OSError:
        pass
    try:
        _publish(GENERAL, text, 0o644)
        return True
    except OSError as e:
        log("general settings not saved:", repr(e))
        return False


def set_general(memguard=None, devmode=None, pinmode=None, locale=None, autobackup=None, remote=None, uilang=None, logsend=None, inputtrace=None):
    g = read_general()
    if memguard in ("on", "off"):
        g["memguard"] = memguard
    if devmode in ("on", "off"):
        g["devmode"] = devmode
    if pinmode in ("on", "off"):
        g["pinmode"] = pinmode
    if locale in ("uk_UA", "en_US", "de_DE", "ru_RU"):
        g["locale"] = locale
    if remote in ("standard", "media", "game"):
        g["remote"] = remote
    if autobackup in ("off", "daily", "weekly"):
        g["autobackup"] = autobackup
    if uilang in ("uk", "en"):
        g["uilang"] = uilang
    if logsend in ("on", "off"):
        g["logsend"] = logsend
    if inputtrace in ("on", "off"):
        g["inputtrace"] = inputtrace
    if not write_general(g):
        return False, "cannot save the general settings"
    return True, "saved: applies the next time each app starts"


def installed_density_split(appid):
    """the density split installed with the app (density.apk, apk.conf DENSITY_SPLIT=1) as bytes, or None, so a
    reinstall builds it into the new IPK again: without it the app loses the drawables only that split has"""
    d = os.path.join(APPS, appid)
    try:
        with open(os.path.join(d, "apk.conf")) as f:
            if "DENSITY_SPLIT=1" not in f.read().splitlines():
                return None
        p = os.path.join(d, "density.apk")
        if os.path.islink(p) or not os.path.isfile(p) or os.path.getsize(p) > (64 << 20):
            return None
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return None


def rebuild_app(appid):
    """build the app's IPK again from its installed APK (new launcher script, icon, splash). The APK is read in
    place: it is in the IPK before the install replaces the app folder. A rebuild invalidates the ART cache
    (new APK), so an app on USB moves home first (rule 2): ART would otherwise recompile onto the USB drive
    and write 0-byte cache files. After the rebuild, launch once and offer the move again."""
    apk = os.path.join(APPS, appid, "app.apk")
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.exists(apk):
        return False, "unknown app"
    on_usb, ok, drive = app_usb_state(appid)
    on_usb = on_usb and os.path.islink(apk)  # only a link of the ART cache left: install_apk drops it
    if on_usb and not ok:
        return False, "this app's data is on the USB drive %s, which is not connected — reconnect it to reinstall" % (drive or "?")
    if on_usb and not helper_moved(appid):
        good, msg = move_app_to_internal(appid)
        if not good:
            return False, "cannot rebuild: the app's data could not be moved back from USB (%s)" % msg
    os.makedirs(WORK, exist_ok=True)
    return install_apk(apk, appid, installed_density_split(appid))


def free_mb():
    try:
        st = os.statvfs(RUN)
        return st.f_bavail * st.f_frsize >> 20
    except OSError:
        return None


def _need_mb(apk, resource_size, nlib, compiled, stored_dex):
    """MB to install and prepare an app. Counted: the IPK in run/work and the app folder (twice the APK; dex stored in it
    is at least two fifths smaller in the IPK), the native libraries and the verified dex the preparation writes
    (prepare_app: what the first start used to add), the shared runtime cache once, and a margin."""
    shared = 0 if _shared_dir_ok(os.path.join(SHARED, _stamp_key(prep_stamp()))) else 10 << 20
    return ((2 * (apk + resource_size) - stored_dex * 2 // 5 + nlib + compiled + shared) >> 20) + 20


def room_for(apk_path, resource_size=0):
    """None if the TV has room to build, install and prepare this APK, else the message for the page"""
    apk = os.path.getsize(apk_path)
    try:
        _libs, nlib, ndex = _apk_parts(apk_path)
        stored = bundleapk.stored_dex(apk_path)
    except Exception:
        nlib, ndex, stored = 0, apk, 0
    need = _need_mb(apk, resource_size, nlib, ndex, stored)
    free = free_mb()
    if free is not None and free < need:
        return ("not enough free space on the TV: this app needs about %d MB once installed and prepared, %d MB free. "
                "Uninstall an app first" % (need, free))
    return None


# ------------------------------------------------------------------ install-time preparation
# An app's first start used to add about its APK's size again: the native libraries unpacked from the APK
# (run/data/app.apk_/lib) and ART's verified dex (run/home/.cache/art/arm: the app's classes.vdex and one copy of the
# runtime's own api-impl/ghax/gstub per app; SimpMusic 53 -> 105 MB). A full flash then failed the start, and a
# library cut short by it (SmartTube libj2v8.so) crashed every later start with SIGBUS. The install now does this
# work, so the space check above sees the real size: the libraries are written under a temporary name and renamed,
# the app's dex is compiled with the same dex2oat-nr call ART makes, and the runtime's jars are compiled once into
# run/artshared/<stamp> and linked from each app's cache. The cache keeps the runtime it was made for in .atl-prep;
# the app's run.sh drops prepared files of another runtime (after a manager update), and ART compiles them again
# as before. Apps installed by an older manager keep their own caches.
RT_JARS = ("api-impl.jar", "ghax.jar", "gstub.jar")
ATLNR = "/tmp/atlnr/atl"
RT_DEX_DIR = ATLNR + "/lib/art/../java/dex/android_translation_layer"
DEX2OAT_ARGS = ["--instruction-set=arm", "--instruction-set-features=-div,-atomic_ldrd_strd,-armv8a", "--host",
                "--boot-image=" + ATLNR + "/lib/art/../java/dex/art/oat/boot.art"]
SHARED = os.path.join(RUN, "artshared")
# run/data/app.apk_/.atl-libs: "<app.apk size> <app.apk mtime> <libraries>", written once every native library is
# unpacked. While it matches, the app's run.sh sets ATL_SKIP_NATIVES_EXTRACTION=1 (ATL otherwise opens the APK and
# walks all of its entries at every start to find libraries to copy).
LIBS_MARKER = ".atl-libs"


def prep_stamp():
    """the runtime a prepared cache belongs to, as the app's run.sh computes it: IMAGE name and boot image sizes"""
    def sz(rel):
        try:
            return str(os.path.getsize(os.path.join(D, "rt", "atl", "lib", "java", "dex", "art", "oat", "arm", rel)))
        except OSError:
            return ""
    try:
        name = open(os.path.join(D, "rt", "IMAGE")).read().strip()
    except OSError:
        name = ""
    # boot image sizes only: IMAGE name changes on every manager build and made every
    # app recompile after every update even when the runtime itself was unchanged.
    sizes="%s %s" % (sz("boot.art"), sz("boot.oat"))
    return sizes if sizes.strip() else name  # no boot image readable: fall back to IMAGE


def _stamp_key(stamp):
    return hashlib.sha256(stamp.encode()).hexdigest()[:16]


def _art_name(dex_path, ext):
    """ART's cache file name for a dex location: the path without the leading /, / -> @, then @classes.<ext>"""
    return dex_path.lstrip("/").replace("/", "@") + "@classes." + ext


def _apk_parts(apk_path):
    """the native libraries ATL unpacks from the APK as (zip entry, target under the data dir) - armeabi-v7a, then
    armeabi ones not already there, as main.c's two extract_from_apk calls - and the bytes of those libraries and
    of the compiled code: a verify-only vdex holds the APK's dex, or a small part of that for dex ART maps from the APK"""
    import zipfile
    libs, seen, nlib = [], set(), 0
    with zipfile.ZipFile(apk_path) as z:
        infos = z.infolist()
        for pre in ("lib/armeabi-v7a/", "lib/armeabi/"):
            for i in infos:
                if i.filename.startswith(pre) and not i.filename.endswith("/"):
                    if "/" in i.filename[len(pre):] or i.filename[len(pre):] in (".", ".."):
                        continue
                    t = "lib/" + i.filename[len(pre):]
                    if t not in seen:
                        seen.add(t)
                        libs.append((i.filename, t))
                        nlib += i.file_size
        ndex = sum(i.file_size for i in infos if re.match(r"classes\d*\.dex$", i.filename))
    stored = bundleapk.stored_dex(apk_path)
    return libs, nlib, ndex - stored + stored // 20


def _mkdirs_world(path):
    """create path and its missing parents 0777: the app (another uid) adds its own files in them"""
    todo = []
    p = path
    while p and not os.path.isdir(p):
        todo.append(p)
        p = os.path.dirname(p)
    for p in reversed(todo):
        os.mkdir(p)
        os.chmod(p, 0o777)


def _atlnr_ours():
    """True if /tmp/atlnr/atl is (or now is) this manager's runtime: dex2oat-nr and the boot image are found there"""
    rt = os.path.realpath(os.path.join(D, "rt", "atl"))
    try:
        if not os.path.lexists(ATLNR):
            os.makedirs(os.path.dirname(ATLNR), exist_ok=True)
            os.symlink(os.path.join(D, "rt", "atl"), ATLNR)
    except OSError:
        pass
    return os.path.realpath(ATLNR) == rt


def _profile_for_app(data, apk):
    """Translate bare DEX names in an Android P (010) profile for ATL's app.apk.
    Leave other formats and already qualified names unchanged. Reject partial rewrites."""
    import re
    import struct
    import zlib
    if not data.startswith(b"pro\x00010\x00") or len(data) < 17:
        return data
    count, size, compressed = struct.unpack_from("<BII", data, 8)
    if not count or not 0 < size <= 16 << 20 or compressed != len(data) - 17:
        return data
    try:
        stream = zlib.decompressobj()
        body = stream.decompress(data[17:], size + 1)
        if len(body) != size or not stream.eof or stream.unused_data:
            return data
        out = bytearray()
        pos = 0
        seen = set()
        for _ in range(count):
            length, _, _, crc, _ = struct.unpack_from("<HHIII", body, pos)
            end = pos + 16 + length
            key = body[pos + 16:end]
            if end > size or not re.fullmatch(rb"classes(?:[2-9]|[1-9][0-9]+)?\.dex", key):
                return data
            if key in seen or apk.getinfo(key.decode("ascii")).CRC != crc:
                return data
            seen.add(key)
            qualified = b"app.apk" if key == b"classes.dex" else b"app.apk!" + key
            out.extend(struct.pack("<H", len(qualified)))
            out.extend(body[pos + 2:pos + 16])
            out.extend(qualified)
            pos = end
        out.extend(body[pos:])
        packed = zlib.compress(out)
        return data[:9] + struct.pack("<II", len(out), len(packed)) + packed
    except (KeyError, struct.error, zlib.error):
        return data


def _baseline_profile(apk_path, speed=False):
    """the APK's baseline profile (assets/dexopt/baseline.prof, AGP 7+: the classes and methods its start runs)
    unpacked into WORK, or None"""
    import zipfile
    try:
        with zipfile.ZipFile(apk_path) as z:
            info = z.getinfo("assets/dexopt/baseline.prof")
            if info.file_size > (16 << 20):
                return None
            data = z.read(info)
            if speed:
                renamed = _profile_for_app(data, z)
                if renamed == data:
                    return None
                data = renamed
    except (KeyError, OSError, zipfile.BadZipFile):
        return None
    if not data.startswith(b"pro\0") or len(data) > (16 << 20):
        return None
    os.makedirs(WORK, exist_ok=True)
    p = os.path.join(WORK, "baseline-%d.prof" % threading.get_ident())
    with open(p, "wb") as f:
        f.write(data)
    return p


def startup_mode(appid):
    """what the user chose; else "speed" on a TV with 2 GB of RAM or more: the profile's methods compiled ahead (13 MB for
    a 42 MB APK). Without it they run in the interpreter first, a late frame here and there in the first half minute"""
    mode = read_settings(appid).get("STARTUP")
    if mode in ("normal", "speed"):
        return mode
    try:
        with open("/proc/meminfo") as f:
            return "speed" if int(f.readline().split()[1]) >= 1800000 else "normal"
    except (OSError, ValueError, IndexError):
        return "normal"


def set_startup(appid, mode):
    """Prepare an alternate cache before replacing anything. Keep the old one on failure."""
    import tempfile
    if not re.fullmatch(re.escape(PREFIX) + r"[A-Za-z0-9._-]+", appid) or mode not in ("normal", "speed"):
        return False, "Invalid app or mode"
    d = os.path.join(APPS, appid)
    apk = os.path.join(d, "app.apk")
    cache = os.path.join(d, ART_CACHE)
    if not os.path.isfile(apk) or os.path.islink(apk) or os.path.islink(cache):
        return False, "Move this app to internal storage first"
    if _app_running(appid) or not _atlnr_ours():
        return False, "Close the app before changing startup"
    if _cache_stale(appid, prep_stamp()):
        return False, "Leave the manager open to finish preparing this app, then retry"
    _, _, dex = _apk_parts(apk)
    need = (dex >> 20) + 64
    if (free_mb() or 0) < need:
        return False, "Need %d MB free to prepare the new cache" % need
    prof = _baseline_profile(apk, mode == "speed")
    if not prof and mode == "speed":
        return False, "No compatible baseline profile in this APK"
    try:
        status("Preparing startup code for " + appid)
        with tempfile.TemporaryDirectory(dir=WORK) as temp:
            if not _dex2oat(apk, temp, prof) or (free_mb() or 0) < 20:
                return False, "Compilation failed or space is low. Previous cache kept"
            if _app_running(appid) or not _atlnr_ours():
                return False, "App started during preparation. Previous cache kept"
            names = [_art_name(apk, ext) for ext in ("vdex", "dex")]
            # Existing cache files may be mapped by an app. Replace inodes, never truncate.
            for name in names:
                dst = os.path.join(cache, name)
                if os.path.isfile(dst):
                    os.link(dst, os.path.join(temp, name + ".old"), follow_symlinks=False)
            installed = []
            try:
                for name in names:
                    os.replace(os.path.join(temp, name), os.path.join(cache, name))
                    installed.append(name)
                ok, msg = set_settings(appid, startup=mode)
                if not ok:
                    raise OSError(msg)
            except OSError:
                for name in installed:
                    old = os.path.join(temp, name + ".old")
                    dst = os.path.join(cache, name)
                    if os.path.lexists(old):
                        os.replace(old, dst)
                    else:
                        os.remove(dst)
                raise
        return True, "Startup code ready for the next launch"
    finally:
        if prof:
            os.remove(prof)
        status("Startup preparation finished")


def _dex2oat(dex_path, out_dir, profile=None):
    """compile one dex location into out_dir the way ART does at the first start (dex2oat-nr: verify filter; with
    a profile, speed-profile: the profile's methods are compiled to machine code, the rest is verified);
    True when both files are there, else nothing is left behind"""
    oat = os.path.join(out_dir, _art_name(dex_path, "dex"))
    vdex = os.path.join(out_dir, _art_name(dex_path, "vdex"))
    try:
        r = subprocess.run(["sh", ATLNR + "/bin/dex2oat-nr", "--dex-file=" + dex_path, "--oat-file=" + oat] + DEX2OAT_ARGS +
                           (["--profile-file=" + profile] if profile else []),
                           env={"PATH": "/usr/bin:/bin", "HOME": WORK}, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=600)
        ok = r.returncode == 0 and os.path.getsize(oat) > 0 and os.path.getsize(vdex) > 0
        if not ok:
            log("dex2oat", dex_path, "rc", r.returncode, r.stdout.decode("utf-8", "replace")[-400:])
    except (OSError, subprocess.SubprocessError) as e:
        log("dex2oat", dex_path, repr(e))
        ok = False
    if not ok:
        for f in (oat, vdex):
            try:
                os.remove(f)
            except OSError:
                pass
        return False
    for f in (oat, vdex):
        os.chmod(f, 0o644)
    return True


def _shared_dir_ok(d):
    try:
        return all(os.path.getsize(os.path.join(d, _art_name(RT_DEX_DIR + "/" + j, e))) > 0
                   for j in RT_JARS for e in ("dex", "vdex"))
    except OSError:
        return False


def _shared_rt(stamp):
    """run/artshared/<stamp key>: the runtime's jars compiled once for every app prepared under this runtime (older
    stamps are removed: their apps' run.sh drops the links and ART compiles again). None if it cannot be made."""
    key = _stamp_key(stamp)
    d = os.path.join(SHARED, key)
    if _shared_dir_ok(d):
        return d
    try:
        os.makedirs(SHARED, exist_ok=True)
        for n in os.listdir(SHARED):
            if n != key:
                storage_files.remove_tree(os.path.join(SHARED, n))
        tmp = d + ".tmp"
        storage_files.remove_tree(tmp)
        os.makedirs(tmp)
        for j in RT_JARS:
            if not _dex2oat(RT_DEX_DIR + "/" + j, tmp):
                storage_files.remove_tree(tmp)
                return None
        os.chmod(tmp, 0o755)
        os.rename(tmp, d)
        return d
    except OSError as e:
        log("shared runtime cache:", repr(e))
        return None


def _drop_stale_cache(cache):
    """prepare_app runs right after an install wrote app.apk, so a cache already there belongs to the previous
    app.apk (or runtime): ART would compile it again at the next start, verify-only. It goes now and is compiled
    here (with the baseline profile). A cache on USB (a symlink) is left alone. True if it was removed."""
    if os.path.islink(cache) or not os.path.isdir(cache):
        return False
    try:
        for n in os.listdir(cache):
            p = os.path.join(cache, n)
            if os.path.islink(p) or os.path.isfile(p):
                os.remove(p)
        os.rmdir(cache)
    except OSError as e:
        log("prepare: stale ART cache", cache, repr(e))
    return not os.path.lexists(cache)


def prepare_app(appid):
    """do the first start's disk work at install: native libraries, the app's verified dex, links to the shared
    runtime cache. Returns a short report; best effort (whatever is left, ART does at the first start as before)."""
    d = os.path.join(APPS, appid)
    apk = os.path.join(d, "app.apk")
    if os.path.islink(apk) or not os.path.isfile(apk):
        return "skipped (app.apk is not in the app folder)"
    t0 = time.time()
    done = []
    _ndex = 0
    try:
        libs, nlib, _ndex = _apk_parts(apk)
        # After migration the manager must not recreate public staging
        # directories. ATL extracts changed libraries under the app UID.
        if os.path.lexists(os.path.join(d, "run", "private")):
            done.append("native libraries managed by the app")
        else:
            data = os.path.join(d, "run", "data", "app.apk_")
            marker = os.path.join(data, LIBS_MARKER)
            try:
                os.remove(marker)
            except OSError:
                pass
            n = 0
            if libs:
                import zipfile
                with zipfile.ZipFile(apk) as z:
                    for name, target in libs:
                        dst = os.path.join(data, target)
                        # a library of an earlier version of the app (same folder, new app.apk) is written again
                        if os.path.isfile(dst) and not os.path.islink(dst) and os.path.getsize(dst) == z.getinfo(name).file_size:
                            continue
                        _mkdirs_world(os.path.dirname(dst))
                        with z.open(name) as src:
                            _publish(dst, src, 0o755)
                        n += 1
            # every library is there: run.sh then starts ATL with ATL_SKIP_NATIVES_EXTRACTION=1 while app.apk is this one
            _mkdirs_world(data)
            st = os.stat(apk)
            _publish(marker, "%d %d %d\n" % (st.st_size, int(st.st_mtime), len(libs)), 0o644)
            done.append("%d libraries (%d MB)" % (n, nlib >> 20))
    except Exception as e:
        log("prepare", appid, "libraries:", repr(e))
        done.append("libraries failed (%s)" % e)
    cache = os.path.join(d, ART_CACHE)
    if _drop_stale_cache(cache):
        done.append("ART cache of another runtime removed")
    if os.path.lexists(cache):
        done.append("ART cache already there")
    elif not _atlnr_ours():
        done.append("ART cache left to the first start (/tmp/atlnr/atl is another runtime)")
    else:
        try:
            stamp = prep_stamp()
            _mkdirs_world(cache)
            # the start's code compiled ahead (baseline profile): Flow's main thread ran its start 12 s in the
            # interpreter on a 1.2 GB TV. Without a profile, or if dex2oat rejects it, verify-only as before.
            speed = startup_mode(appid) == "speed"
            prof = _baseline_profile(apk, True) if speed and (free_mb() or 0) >= (_ndex >> 20) + 64 else None
            if not prof:
                if speed:
                    set_settings(appid, startup="normal")
                prof = _baseline_profile(apk)
            try:
                if prof and _dex2oat(apk, cache, prof):
                    done.append("app dex compiled (start code from its baseline profile)")
                else:
                    if speed:
                        set_settings(appid, startup="normal")
                    if _dex2oat(apk, cache):
                        done.append("app dex compiled")
            finally:
                if prof:
                    try:
                        os.remove(prof)
                    except OSError:
                        pass
            shared = _shared_rt(stamp)
            if shared:
                for j in RT_JARS:
                    for e in ("dex", "vdex"):
                        n = _art_name(RT_DEX_DIR + "/" + j, e)
                        os.symlink(os.path.join(shared, n), os.path.join(cache, n))
                done.append("runtime cache shared")
            with open(os.path.join(cache, ".atl-prep"), "w") as f:
                f.write(stamp)
            os.chmod(os.path.join(cache, ".atl-prep"), 0o644)
        except Exception as e:
            log("prepare", appid, "ART cache:", repr(e))
            done.append("ART cache failed (%s)" % e)
    msg = ", ".join(done) + " in %.0f s" % (time.time() - t0)
    log("prepare", appid, msg)
    return msg


def _app_running(appid):
    """True while the app's last start in run/runs.log has no end line (the launcher writes both)"""
    try:
        with open(os.path.join(APPS, appid, "run", "runs.log")) as f:
            last = json.loads([l for l in f.read().splitlines() if l.strip()][-1])
        # a start from before the TV was restarted (power cut) never got its end line
        boot = time.time() - report._uptime()
        return last.get("ev") == "start" and last.get("t", boot) > boot - 600
    except (OSError, IndexError, ValueError, AttributeError, TypeError):
        return False


def _cache_stale(appid, stamp):
    """an app's ART cache that is not the manager's prepared one for this runtime: missing, made by ART itself at a
    start (no .atl-prep: verify-only, its own copy of the runtime's jars), or prepared for another runtime"""
    cache = os.path.join(APPS, appid, ART_CACHE)
    if os.path.islink(cache):
        return False  # on USB: moved as it is
    try:
        old=open(os.path.join(cache, ".atl-prep")).read().strip()
        return old != stamp and not old.endswith(" "+stamp)  # old "<IMAGE> sizes" stamp
    except OSError:
        return True


def refresh_stale_caches():
    """after a manager update (a new runtime) every app's compiled code is stale: ART compiled it again at the app's
    next start, verify-only, 10-15 s more on that start (SmartTube 20.5 s instead of 7.4 s on a 1.2 GB TV). The
    manager does that work instead, one app at a time while it is open and idle, the way an install does (start
    code from the baseline profile, the runtime's jars shared). Apps that are running are left for later."""
    try:
        # 285: every installed app, USB-moved ones included (only their
        # internal bin/run.sh is rewritten; app data is preserved), so a
        # launcher without the current version marker is regenerated whole.
        up = [a["id"] for a in installed() if upgrade_launcher_stamp(a["id"])]
        if up:
            log("launchers updated (version marker / boot image size check, decoder capabilities, general settings):", " ".join(up))
    except Exception as e:  # noqa: BLE001 - never stops the cache refresh
        log("launchers:", repr(e))
    time.sleep(20)  # delay heavy work, never the launcher privacy update
    try:
        up = ["%s (%s)" % (a["id"], ", ".join(h)) for a in installed() for h in [upgrade_app_helpers(a["id"])] if h]
        if up:
            log("helpers updated from the manager:", " ".join(up))
    except Exception as e:  # noqa: BLE001 - never stops the cache refresh
        log("helpers:", repr(e))
    if not _atlnr_ours():
        log("refresh: /tmp/atlnr/atl is another runtime; compiled code left to the apps' starts")
        return
    stamp = prep_stamp()
    attempts_path=os.path.join(RUN,"prep-attempts.json")
    try: attempts=json.load(open(attempts_path))
    except Exception: attempts={}
    if attempts.get("stamp")!=stamp: attempts={"stamp":stamp,"done":{}}
    todo=[a for a in installed() if _cache_stale(a["id"],stamp) and not _app_running(a["id"])
          and a["id"] not in attempts["done"]]
    if todo:
        status("оновлення застосунків після оновлення менеджера: %d, кожен один раз"%len(todo))
    for idx,a in enumerate(todo,1):
        appid = a["id"]
        # The launcher checks the runtime stamp and ART validates dex checksums.
        # With a companion link prepare_app cannot rebuild what we delete here.
        if helper_moved(appid) or not _cache_stale(appid, stamp) or _app_running(appid):
            continue
        if not lock.acquire(timeout=600):
            return
        try:
            busy["what"] = "оновлюю %s (%d/%d)" % (a.get("title", appid),idx,len(todo))
            status("оновлюю застосунок %d/%d: %s — компілюю код один раз, далі повтору не буде"%(idx,len(todo),a.get("title",appid)))
            cache = os.path.join(APPS, appid, ART_CACHE)
            if os.path.isdir(cache) and not os.path.islink(cache):
                for n in os.listdir(cache):
                    p = os.path.join(cache, n)
                    try:
                        if os.path.islink(p) or os.path.isfile(p):
                            os.remove(p)
                    except OSError:
                        pass
                try:
                    os.rmdir(cache)
                except OSError:
                    pass
            if os.path.lexists(cache):
                log("refresh", appid, "old ART cache could not be removed; left to the app's start")
                attempts["done"][appid]="cache-remove-failed"
                continue
            msg = prepare_app(appid)
            attempts["done"][appid]=msg[:120]
            status("оновлено %d/%d: %s"%(idx,len(todo),a.get("title",appid)))
        except Exception as e:
            log("refresh", appid, repr(e))
        finally:
            busy["what"] = ""
            try: _publish(attempts_path,json.dumps(attempts),0o600)
            except OSError: pass
            lock.release()
    if todo: status("оновлення застосунків завершено: %d, повтору до наступної зміни runtime не буде"%len(todo))
    status("ready: %d apps installed" % len(installed()))


# ------------------------------------------------------------------ USB storage
# A FAT32/exFAT/NTFS USB stick that webOS mounts itself under USB_ROOT (<dev>/<part>, default
# /tmp/usb) is visible inside a dev-app jail only when the app ships LG's signed jail config
# (jail_app.conf + jail_app.conf.sig, with mountusbdir on) in its own folder — see jail_files()
# below. Only app.apk and the built ART cache (run/home/.cache/art/arm) move: plain files, read
# only once built. run/private (the app's data and home) and the runtime rt/ stay internal — they need symlinks,
# FIFOs and permissions these filesystems cannot hold, and ART writing straight onto USB makes
# 0-byte cache files. Data lives in <drive>/webosatl/<appid>/, identified by
# webosatl/.webosatl-id. The manager can't mount anything itself (no CAP_SYS_ADMIN in the jail).
# If the drive is missing the links dangle, and the manager refuses to start or rebuild the app
# rather than run it on an empty data dir.
USB_ROOT = "/tmp/usb"
USB_DIR = "webosatl"
USB_ID_FILE = ".webosatl-id"
USB_CONF = os.path.join(RUN, "usb.conf")
_usb_cache = {"at": 0, "drives": []}


def _usb_probe(mount):
    """True if plain files can be written here (write, read back, rename, delete). FAT32/exFAT/NTFS
    hold no symlinks or FIFOs, so those are not probed — only app.apk and the built ART cache move,
    and both are plain files. Probes in a temp dir and cleans up."""
    probe = os.path.join(mount, ".webosatl-probe-%d" % os.getpid())
    try:
        os.mkdir(probe)
        p = os.path.join(probe, "w")
        with open(p, "w") as f:
            f.write("webosatl")
        if open(p).read() != "webosatl":
            return False
        q = os.path.join(probe, "r")
        os.rename(p, q)
        if open(q).read() != "webosatl":
            return False
        os.remove(q)
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(probe, ignore_errors=True)


def _usb_fstype(mount):
    """filesystem type of a mount point, from /proc/mounts (best effort)"""
    try:
        for line in open("/proc/mounts"):
            parts = line.split()
            if len(parts) >= 3 and parts[1] == mount:
                return parts[2]
    except OSError:
        pass
    return None


def _usb_free_mb(path):
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize >> 20
    except OSError:
        return None


def detect_usb_drives(fresh=False):
    """partitions under USB_ROOT, with writability, fs, free MB and marker id.
    Cached 30 s (the page polls every 3 s); move actions call with fresh=True."""
    if not fresh and time.time() - _usb_cache["at"] < 30:
        return _usb_cache["drives"]
    drives = []
    try:
        devs = sorted(os.listdir(USB_ROOT))
    except OSError:
        devs = []
    for dev in devs:
        devpath = os.path.join(USB_ROOT, dev)
        if not os.path.isdir(devpath):
            continue
        try:
            parts = sorted(os.listdir(devpath))
        except OSError:
            continue
        for part in parts:
            mount = os.path.join(devpath, part)
            if not os.path.isdir(mount):
                continue
            fstype = _usb_fstype(mount)
            free = _usb_free_mb(mount)
            try:
                mounted = os.stat(mount).st_dev != os.stat(os.path.dirname(mount)).st_dev
            except OSError:
                mounted = False
            try:
                marker = open(os.path.join(mount, USB_DIR, USB_ID_FILE)).read().strip()
            except OSError:
                marker = None
            usable, reason = False, ""
            if free is None:
                reason = "not a mount / not readable"
            elif _usb_probe(mount):
                usable = True
            else:
                reason = "cannot write here (is the drive mounted?)"
            drives.append({"dev": dev, "part": part, "mount": mount, "fstype": fstype or "?",
                           "free_mb": free, "usable": usable, "reason": reason, "id": marker,
                           "mounted": mounted})
    _usb_cache.update({"at": time.time(), "drives": drives})
    return drives


def _usb_conf_id():
    try:
        for line in open(USB_CONF):
            if line.startswith("ID="):
                return line.strip()[3:]
    except OSError:
        pass
    return None


def _usb_write_conf(drive_id):
    _publish(USB_CONF, "ID=%s\n" % drive_id, 0o644)


def atl_usb_drive(fresh=False):
    """the USB drive the manager uses for app data: the one whose marker id is in run/usb.conf, else the only
    usable drive, else the first usable drive that already has a marker. None if there is no usable drive or the
    claimed drive is not connected (several usable drives with no claim need the user to pick one)."""
    drives = detect_usb_drives(fresh=fresh)
    usable = [d for d in drives if d["usable"]]
    if not usable:
        return None
    want = _usb_conf_id()
    if want:
        for d in usable:
            if d["id"] == want:
                return d
        return None
    if len(usable) == 1:
        return usable[0]
    for d in usable:
        if d["id"]:
            return d
    return None


def _chmod_best_effort(path, mode):
    """chmod a path on a USB drive, best-effort (D2): FAT32/exFAT/NTFS have no permission
    bits to set, and the unprivileged manager (uid 6107) gets EPERM trying — so try it,
    log at debug level when the filesystem refuses it, and CONTINUE. Never fail a move
    or a claim because a chmod failed. Harmless where the filesystem supports chmod."""
    try:
        os.chmod(path, mode)
    except OSError as e:
        log("usb: chmod %s %o not supported (%s) — continuing" % (path, mode, e))


def claim_usb_drive(mount):
    """make a drive the ATL drive: write the marker (a random id) under <mount>/webosatl/ and record it in
    run/usb.conf, so the drive is found again under any USB_ROOT path."""
    drives = detect_usb_drives(fresh=True)
    d = next((x for x in drives if x["mount"] == mount), None)
    if not d:
        return False, "no such USB drive"
    if not d["usable"]:
        return False, "that drive cannot be used: %s" % (d["reason"] or "not usable")
    udir = os.path.join(mount, USB_DIR)
    try:
        os.makedirs(udir, exist_ok=True)
    except OSError as e:
        return False, "cannot use %s (%s)" % (mount, e)
    _chmod_best_effort(udir, 0o777)
    drive_id = d["id"]
    if not drive_id:
        drive_id = secrets.token_hex(8)
        try:
            with open(os.path.join(udir, USB_ID_FILE), "w") as f:
                f.write(drive_id + "\n")
            _chmod_best_effort(os.path.join(udir, USB_ID_FILE), 0o644)
        except OSError as e:
            return False, "cannot write the marker (%s)" % e
    try:
        _usb_write_conf(drive_id)
    except OSError as e:
        return False, "cannot save (%s)" % e
    status("USB drive %s is now the app-data drive" % mount)
    cleanup_helper_sync()  # the uninstall helper now expects USB data
    return True, "USB drive %s is now used for app data" % mount


def jail_files():
    return jail_config.jail_files(D, RUN, log)


def _usb_app_dir(drive, appid):
    return os.path.join(drive["mount"], USB_DIR, appid)


def _relink_usb(d):
    """a stick plugged in again can get another device name (sda1 -> sdb1): the app's links follow it when the
    claimed drive holds the same path"""
    root = USB_ROOT.rstrip("/") + "/"
    for p in (os.path.join(d, "app.apk"), os.path.join(d, ART_CACHE)):
        try:
            if not os.path.islink(p) or os.path.exists(p):
                continue
            rest = os.readlink(p)
            if not rest.startswith(root):
                continue
            drive = atl_usb_drive()
            new = drive and os.path.join(drive["mount"], *rest[len(root):].split("/")[2:])
            if not new or not os.path.exists(new):
                continue
            tmp = "%s.relink-%d" % (p, threading.get_ident())
            os.symlink(new, tmp)
            os.replace(tmp, p)
            log("USB drive has a new name:", p, "->", new)
        except OSError as e:
            log("relink", p, repr(e))


def app_usb_state(appid):
    """(on_usb, ok, drive) for one app: on_usb if its APK or its ART cache is a symlink under USB_ROOT,
    ok if every such symlink still resolves (the drive is connected), drive is the
    <USB_ROOT>/<dev>/<part> mount or None."""
    d = os.path.join(APPS, appid)
    _relink_usb(d)
    on_usb, ok, drive = False, True, None
    root_parts = [p for p in USB_ROOT.split(os.sep) if p]
    for p in (os.path.join(d, "app.apk"), os.path.join(d, ART_CACHE)):
        if os.path.islink(p):
            on_usb = True
            target = os.path.realpath(p)
            if not os.path.exists(target):
                ok = False
            parts = target.split(os.sep)
            if len(parts) >= len(root_parts) + 3 and parts[1:1 + len(root_parts)] == root_parts:
                drive = "/" + "/".join(parts[1:1 + len(root_parts) + 2])
    return on_usb, ok, drive


def move_app_to_usb(appid):
    """move a wrapper app's APK and its built ART cache (run/home/.cache/art/arm) to the USB drive,
    leaving symlinks. Only a complete cache moves (rule 1): the app must have launched at least once
    since its last install or rebuild, and classes.vdex must exist and not be empty. The APK is the
    big one; the cache is read-only once built. run/private and the runtime stay internal."""
    if helper_moved(appid):
        return False, "Use ATL USB Storage to restore this app"
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    drive = atl_usb_drive(fresh=True)
    if not drive:
        return False, "no USB drive is connected (plug in a USB stick and pick it in Storage)"
    _jail, jail_reason = jail_files()
    if not _jail:
        return False, "cannot move to USB: %s" % jail_reason
    d = os.path.join(APPS, appid)
    if not os.access(d, os.W_OK):
        # apps installed by old managers have a root-owned 0755 folder, so app.apk can't be renamed into
        # place. Rebuilding the app (Rebuild on its card) fixes the folder. Refuse now rather than fail
        # halfway through the move.
        return False, ("cannot move: this app's folder is not writable by the manager (installed before "
                       "0.1.9) — rebuild the app from its card first, then retry the move")
    if not storage_files.art_cache_complete(d):
        return False, ("cannot move yet: launch the app once first so its ART cache is built on internal "
                       "storage (the cache must hold a non-empty classes.vdex)")
    udir = _usb_app_dir(drive, appid)
    try:
        os.makedirs(udir, exist_ok=True)
    except OSError as e:
        return False, "cannot use the USB drive (%s)" % e
    _chmod_best_effort(udir, 0o777)
    need = 0
    apk = os.path.join(d, "app.apk")
    if os.path.isfile(apk) and not os.path.islink(apk):
        need += os.path.getsize(apk)
    cache = os.path.join(d, ART_CACHE)
    if os.path.isdir(cache) and not os.path.islink(cache):
        need += storage_files.tree_stats(cache)[1]
    free = _usb_free_mb(drive["mount"])
    if free is not None and (need >> 20) + 5 > free:
        return False, "not enough room on the USB drive (needs about %d MB, %d MB free)" % ((need >> 20) + 5, free)
    msgs, staged = [], []
    try:
        for label, srcp, dst in (("app.apk", apk, os.path.join(udir, "app.apk")),
                                 ("ART cache", cache, os.path.join(udir, "art-arm"))):
            good, msg = storage_files.stage_move(srcp, dst, staged, log)
            msgs.append("%s: %s" % (label, msg))
            if not good:
                return False, "; ".join(msgs)
        ok, reason = storage_files.switch_moves(staged)
        if not ok:
            msgs.append(reason)
            cleanup_helper_sync()
    finally:
        for original, copy in staged:
            if not os.path.islink(original) and os.path.exists(original):
                storage_files.remove_tree(copy)
    if ok:
        # record which runtime this cache was built against: a manager update replaces rt/ and
        # invalidates it, and the startup check moves the app home first (rule 2)
        try:
            ident = storage_files.runtime_identity(D)
            if ident:
                with open(os.path.join(d, "run", "usb-rt-identity"), "w") as f:
                    f.write(ident + "\n")
        except OSError:
            pass
        status("moved %s to the USB drive" % appid)
        cleanup_helper_sync()
        return True, "moved to the USB drive (%s)" % "; ".join(msgs)
    return False, "; ".join(msgs)


def _app_uid(d):
    """the uid the wrapper app runs as, read off a file the app itself created: ART's cache parent
    (run/home/.cache/art), its start log (run/runs.log, written by the launcher as the app uid), or
    its home/data dirs (created by the launcher). The manager does NOT know the app uid from the
    install path — build_ipk only records the manager's own uid — so these app-created files are
    the only in-tree evidence. None when no such file exists, or every candidate is owned by the
    manager itself or root (an installer-owned tree the app never wrote to): the caller must then
    say so loudly instead of chowning blind."""
    mgr_uid = os.getuid()
    for rel in (os.path.join("run", "home", ".cache", "art"),
                os.path.join("run", "runs.log"),
                os.path.join("run", "home"),
                os.path.join("run", "data")):
        try:
            uid = os.stat(os.path.join(d, rel)).st_uid
        except OSError:
            continue
        if uid not in (0, mgr_uid):
            return uid
    return None


def _chown_app_tree(path, uid, appid):
    """chown a file restored by move-back (or a dir tree, recursively) to the app's uid, so ART
    running as the app can chmod and recompile its own cache afterwards. True on success. On
    failure logs LOUDLY and returns False (the manager is unprivileged, so this can EPERM — the
    files stay manager-owned). move_app_to_internal then repairs the restored ART cache
    instead (see _repair_restored_cache): the old delete-and-relaunch remedy does NOT
    work as stated, because the app cannot create files in a 0755
    manager-owned directory (C2 proved it live, 3/3 compiles failing either way).
    Never raises."""
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            for root, _dirs, files in os.walk(path):
                os.chown(root, uid, -1)
                for name in files:
                    os.chown(os.path.join(root, name), uid, -1)
        else:
            os.chown(path, uid, -1)
        return True
    except OSError as e:
        log("move-back: WARNING cannot chown %s to the app uid %d for %s (%s) — restored files stay "
            "owned by the manager (uid %d); move-back repairs the restored ART cache instead "
            "(recompile outputs removed, cache directories made writable — see _repair_restored_cache)"
            % (path, uid, appid, e, os.getuid()))
        return False


def _repair_restored_cache(cache_dir, appid):
    """Repair a restored ART cache the manager could not chown to the app uid (7b): the
    manager-owned cache can never recompile as-is — dex2oat fails on chmod of an existing
    manager-owned .dex (EPERM, leaving 0-byte files), and fails on create once they are
    deleted (the cache dir is 0755 manager-owned, the app is a different uid). So:
    (a) delete any 0-byte files in the restored cache; (b) delete the regenerable *.dex
    outputs — NOT *.vdex, which are inputs dex2oat reuses (deleting them would force full
    re-verification); only a fresh file created by the app itself can be chmodded by
    dex2oat, proven by C1's privileged-chown recovery (3 compiles, 0 fails, exact sizes)
    and by first-launch cache builds as the app uid; (c) chmod the restored cache
    DIRECTORIES 0777 via the tolerant _chmod_tree_world so the app uid can create the
    fresh files. Returns (n_zero, n_dex) removed. Never raises."""
    n_zero = n_dex = 0
    for root, _dirs, files in os.walk(cache_dir):
        for name in files:
            p = os.path.join(root, name)
            try:
                if os.path.getsize(p) == 0:
                    os.remove(p)
                    n_zero += 1
                    continue
                if name.endswith(".dex"):
                    os.remove(p)
                    n_dex += 1
            except OSError:
                pass
    storage_files.chmod_tree_world(cache_dir)
    log("move-back: repaired restored ART cache %s for %s (removed %d 0-byte files and %d .dex "
        "outputs; .vdex files kept; cache directories made world-writable so ART rebuilds the "
        "outputs as the app on next launch)" % (cache_dir, appid, n_zero, n_dex))
    return n_zero, n_dex


def move_app_to_internal(appid):
    """move a wrapper app's APK and ART cache back from the USB drive to flash, then hand the
    restored files to the app's uid (see _app_uid/_chown_app_tree): a move-back that leaves
    manager-owned files makes the app's next ART recompile fail with EPERM (C's stale-cache
    finding (c)). When the chown fails (or the app uid is unknown, so no chown was
    attempted), the restored ART cache is repaired instead (_repair_restored_cache):
    its regenerable .dex outputs are removed and its directories made writable, so ART
    rebuilds them as the app on next launch. When the chown succeeds the .dex files are
    kept — no deletion, no forced recompile. app.apk is never touched by the repair
    (world-readable; ART maps it read-only)."""
    if helper_moved(appid):
        return False, "Use ATL USB Storage to restore this app"
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    d = os.path.join(APPS, appid)
    app_uid = _app_uid(d)
    if app_uid is None:
        log("move-back: cannot tell %s's uid (no file the app itself created under run/) — restored "
            "files stay owned by the manager; the restored ART cache is repaired on move-back "
            "instead (recompile outputs removed, cache directories made writable — see "
            "_repair_restored_cache)" % appid)
    msgs, ok = [], True
    for label, srcp in (("app.apk", os.path.join(d, "app.apk")),
                        ("ART cache", os.path.join(d, ART_CACHE))):
        if not os.path.islink(srcp):
            msgs.append("%s: already internal" % label)
            continue
        target = os.path.realpath(srcp)
        if not os.path.exists(target) and label == "ART cache" and ok:  # the APK is here: ART makes the cache again
            os.unlink(srcp)
            msgs.append("ART cache: the USB copy is gone, made again at the next start")
            continue
        if not os.path.exists(target):
            msgs.append("%s: the USB copy is gone (is the drive connected?)" % label)
            ok = False
            continue
        good, msg = storage_files.move_back(srcp, target, log)
        msgs.append("%s: %s" % (label, msg))
        if not good:
            ok = False
            break
        # the manager copied the files back as itself; ART runs as the app, so hand the restored
        # files to the app's uid or the next recompile fails with EPERM (C's stale-cache finding (c))
        if app_uid is None:
            if label == "ART cache":
                n_zero, n_dex = _repair_restored_cache(srcp, appid)
                msgs.append("%s: restored but the app uid is unknown (no chown attempted) — "
                            "recompile outputs removed (%d .dex + %d 0-byte files); ART will "
                            "rebuild them as the app on next launch" % (label, n_dex, n_zero))
            else:
                msgs.append("%s: restored but the app uid is unknown (no chown attempted) — "
                            "see nrmgr.log" % label)
        elif not _chown_app_tree(srcp, app_uid, appid):
            if label == "ART cache":
                n_zero, n_dex = _repair_restored_cache(srcp, appid)
                msgs.append("%s: restored but could not be chowned to the app uid %d — "
                            "recompile outputs removed (%d .dex + %d 0-byte files); ART will "
                            "rebuild them as the app on next launch (see nrmgr.log)"
                            % (label, app_uid, n_dex, n_zero))
            else:
                msgs.append("%s: restored but could not be chowned to the app uid %d — see "
                            "nrmgr.log; the restored ART cache is repaired instead (recompile "
                            "outputs removed, cache directories made world-writable) and ART "
                            "rebuilds them as the app on next launch"
                            % (label, app_uid))
    if ok:
        # the app is fully back on flash: drop its (now empty) folder on the drive, if it is empty
        try:
            _on, _okk, _drv = app_usb_state(appid)
            if not _on:
                drive = atl_usb_drive()
                if drive:
                    os.rmdir(_usb_app_dir(drive, appid))
        except OSError:
            pass
        try:
            os.remove(os.path.join(d, "run", "usb-rt-identity"))
        except OSError:
            pass
        status("moved %s back to internal storage" % appid)
        return True, "moved back to internal storage (%s)" % "; ".join(msgs)
    return False, "; ".join(msgs)


def runtime_on_usb():
    """(on_usb, target) for the shared runtime: rt/ is a symlink (target is the resolved path, or None)"""
    rt = os.path.join(D, "rt")
    if os.path.islink(rt):
        return True, os.path.realpath(rt)
    return False, None


def runtime_available():
    """True if the runtime can start (rt/AppRun is executable through any symlink)"""
    p = os.path.join(D, "rt", "AppRun")
    return os.path.isfile(p) and os.access(p, os.X_OK)



def storage_move(appid, to):
    """the /api/storage/move handler: appid is a wrapper id, to is "usb" or "internal". The shared
    runtime rt/ can never move: it holds symlinks these filesystems cannot host."""
    if to not in ("usb", "internal"):
        return False, "need to=usb|internal"
    if appid == "runtime":
        return False, "the shared runtime cannot move to a USB drive (it holds symlinks)"
    return move_app_to_usb(appid) if to == "usb" else move_app_to_internal(appid)


def storage_status():
    """everything the Storage card needs: internal free, the USB drives, which drive is the ATL drive,
    the jail files (the move feature is off without them), and per-app USB state (also the
    absent-drive guard's view, and whether the USB ART cache holds 0-byte files)"""
    drives = detect_usb_drives()
    drive = atl_usb_drive()
    jail_conf, jail_reason = jail_files()
    apps = []
    for a in installed():
        on_usb, ok, drv = app_usb_state(a["id"])
        apps.append({"id": a["id"], "title": a["title"], "on_usb": on_usb, "usb_ok": ok, "usb_drive": drv,
                     "usb_cache_bad": storage_files.usb_cache_has_zero_bytes(os.path.join(APPS, a["id"]))})
    return {"internal_free_mb": free_mb(), "drives": drives,
            "atl_drive": drive["mount"] if drive else None,
            "jail": {"ok": jail_conf is not None, "reason": jail_reason or ""},
            "apps": apps}


def _log_tail(path, n):
    """the last n bytes of a file (from a line start), or None"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n))
            data = f.read()
    except OSError:
        return None
    if size > n and b"\n" in data:
        data = b"[... start left out ...]\n" + data.split(b"\n", 1)[1]
    return data


def problem_report(appid):
    """(zip, summary, file name) for one app, or for the manager and all apps (appid "all")"""
    try:
        mv = json.load(open(os.path.join(D, "appinfo.json"))).get("version", "?")
    except (OSError, ValueError):
        mv = "?"
    try:
        rtv = open(os.path.join(D, "rt", "IMAGE")).read().strip()
    except OSError:
        rtv = "?"
    fields = [("Build", "ATL WebOS Non-Rooted, manager %s" % mv), ("Runtime", rtv)] + gpu_fields()
    if appid == "all":
        apps = [(a["id"], os.path.join(APPS, a["id"])) for a in installed()]
        fields += [("App folder", "%s: %s" % (i, app_folder_facts(i))) for i, _d in apps]
        files = [("manager/%s" % n, os.path.join(RUN, n))
                 for n in ("manager.log", "nrmgr.log", "nrmgr.out", "nrui.log", "shim.log")]
        files.append(("manager/gpu.txt", gpu_check().get("_raw", "").encode()))
        # each app's last run too (the start and end of each log), so one report covers every app
        listed = installed()
        titles = [report.safe_name(a["title"]) for a in listed]  # two apps can have the same title: then its id too
        names = {a["id"]: t if titles.count(t) == 1 else "%s-%s" % (t, a["id"][len(PREFIX):]) for a, t in zip(listed, titles)}
        for a in listed:
            r = os.path.join(APPS, a["id"], "run")
            for n in ("nr.log", "app.log", "shim.log", "vdec.log"):
                data = report.read_log(os.path.join(r, n), 393216)
                if data:
                    files.append(("apps/%s/%s" % (names[a["id"]], n), data))
            files += webview_files(r, "apps/%s/" % names[a["id"]])
        lay = engine_layout() if os.path.isfile("/usr/lib/libcbe.so") else None
        if lay:
            files.append(("webview-engine-layout.txt", lay))
        return report.tv_report(apps, fields, files)
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        raise LookupError("unknown app")
    d = os.path.join(APPS, appid)
    r = os.path.join(d, "run")
    logs = [("app.log", r + "/app.log"), ("shim.log", r + "/shim.log"), ("vdec.log", r + "/vdec.log"),
            ("launcher.log", r + "/nr.log")]
    # the TV web engine of the app's WebViews: the helper's own log (steps, crash report), the engine's output and,
    # once the app has used it, the engine's class layouts read from this TV's libraries (engdump.py)
    files = [("manager-activity.log", report.lines_about(LOG, appid))] + webview_files(r)
    # the manager's own last two starts: how its window ended ("ATL closed" while the app kept running)
    files += [("manager/%s.log%s" % (n, prev), os.path.join(RUN, "%s.log%s" % (n, prev)))
              for n in ("manager", "nrui", "shim") for prev in ("", ".prev")]
    fields.append(("App folder", app_folder_facts(appid)))
    return report.app_report(appid, d, logs, fields, files, settings=read_settings(appid))


def engine_layout():
    """this TV's web engine vtables (engdump.py, cached in run/), or None; never raises"""
    try:
        import engdump
        return engdump.cached(RUN)
    except Exception as e:
        return ("# engdump failed: %r\n" % e).encode()


def webview_files(rundir, prefix=""):
    """[(name in the report, bytes)] of an app's TV web engine files, when it used the engine"""
    c = os.path.join(rundir, "cbe")
    if not os.path.isdir(c):
        return []
    out = [(prefix + "webview-helper.log", _log_tail(os.path.join(c, "atlcbe.log"), 131072)),
           (prefix + "webview-engine.log", _log_tail(os.path.join(c, "cbe.log"), 131072)),
           (prefix + "webview-window-test.txt", _log_tail(os.path.join(c, "autotry.txt"), 16384))]
    if not prefix:
        out.append(("webview-engine-layout.txt", engine_layout()))
    return [(n, b) for n, b in out if b]


# the extra logging lines of the app launcher (RUN_SH) before 0.2.180, and since: the switch file keeps it on
XL_RUN_OLD = b'''if [ -f "$R/extra-logging-next" ]; then
	mv -f "$R/extra-logging-next" "$R/extra-logging"; LIM=2097152; XL=true
'''
XL_RUN_NEW = b'''if [ -f "$R/extra-logging-on" ] || [ -f "$R/extra-logging-next" ]; then
	rm -f "$R/extra-logging-next"; : > "$R/extra-logging"; LIM=2097152; XL=true
'''


def _launcher(appid):
    """path and text of the app's launcher script (bin/run.sh; bin/run when it is the script, not the video helper)"""
    for name in ("bin/run.sh", "bin/run"):
        p = os.path.join(APPS, appid, name)
        try:
            with open(p, "rb") as f:
                data = f.read(1 << 20)
        except OSError:
            continue
        if not data.startswith(b"\x7fELF"):
            return p, data
    return None, b""


def launcher_keeps_extra(appid):
    """the app's launcher knows the extra logging switch (made from 0.2.180 on, or updated by upgrade_launcher_extra)"""
    return report.EXTRA_KEEP.encode() in _launcher(appid)[1]


def upgrade_launcher_extra(appid):
    """apps installed before 0.2.180: their launcher logged more only at the start after the request. Where the
    app's files are writable (webOS installed them so on the test TV; elsewhere the page asks for Reinstall), its
    extra logging lines are replaced by those of RUN_SH and the rest of the script stays as it is. A new file
    replaces the old one, so a launcher that is running keeps reading the old one."""
    p, data = _launcher(appid)
    if not p or XL_RUN_NEW in data or XL_RUN_OLD not in data or XL_RUN_NEW.decode() not in RUN_SH:
        return False
    try:
        _publish(p, data.replace(XL_RUN_OLD, XL_RUN_NEW, 1), 0o755)
        return True
    except OSError:
        return False


# launchers made before 0.2.188 read the boot image's sizes with busybox wc -c, which reads the whole files (boot.oat
# is 19 MB): 0.39 s of every start on a 1.2 GB TV. The manager's start rewrites that expression where the app's
# files are writable (the stamp it gives is the same); elsewhere a Reinstall brings the new launcher.
STAMP_RUN_OLD = b'$(wc -c < "$B/boot.art" 2>/dev/null | tr -d \' \') $(wc -c < "$B/boot.oat" 2>/dev/null | tr -d \' \')"'
STAMP_RUN_NEW = b'$(stat -c %s "$B/boot.art" 2>/dev/null) $(stat -c %s "$B/boot.oat" 2>/dev/null)"'


# launchers made before 0.2.191 start the hardware video helper without ATLVDEC_CAPS and ATL without
# ATL_HWDEC_CAPS: ATL then advertises what it did before (AVC, HEVC, VP9 at 1080p). Rewritten like the stamp.
CAPS_RUN = [
    (b'ATLVDEC_WINID_FILE="$V.winid" \\\n', b'ATLVDEC_WINID_FILE="$V.winid" ATLVDEC_CAPS="$R/hwcaps.json" \\\n'),
    (b'HWENV="ATL_HWDEC=1 ATL_HWDEC_SOCK=$V"\n', b'HWENV="ATL_HWDEC=1 ATL_HWDEC_SOCK=$V ATL_HWDEC_CAPS=$R/hwcaps.json"\n'),
]


# launchers made before 0.2.222 do not read the manager's General settings (run/general.conf): the line that collects
# the app's ENV_ settings reads that file first. The current launcher reads the DRM plugin activation before both.
GENERAL_RUN = (b"""EXTRA=$( (sed -n 's/^ENV_//p' "$D/apk.conf"; """,
               b"""EXTRA=$( (sed -n 's/^ENV_//p' "$M/run/drm/active.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$M/run/general.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$D/apk.conf"; """)
GENERAL_RUN_PREV = b"""EXTRA=$( (sed -n 's/^ENV_//p' "$M/run/general.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$D/apk.conf"; """
DRM_STORAGE_RUN = b"""# per-app private storage for DRM provider persistent data (licences/certificates); no /tmp paths
mkdir -p "$P/data/drm" 2>/dev/null
chmod 700 "$P/data/drm" 2>/dev/null
DRMENV="ATL_DRM_STORAGE_DIR=$P/data/drm"
"""
DRM_GMP_RUN = b"""# webOS 4's Widevine CDM (libwvcdm_shared) needs libgmp.so.3, which asks for an executable
# stack. When the app starts without the GPU path (ATL_GL=sw, run/gpu-off), the loader has
# not made the stack executable early and dlopen(libwvcdm) fails (EINVAL). Preload it with
# the app whenever a DRM provider is configured.
case " $EXTRA " in
*" ATL_DRM_PROVIDER="*)
	[ -f /usr/lib/libgmp.so.3 ] && PRELOAD="${PRELOAD:+$PRELOAD:}/usr/lib/libgmp.so.3" ;;
esac
"""
DRM_ENV_RUN = ((b'GIO_EXTRA_MODULES= $HWENV $SKIAENV $CBEENV $SPENV $LIBENV $EXTRA $LOCENV \\\n',
                b'GIO_EXTRA_MODULES= $HWENV $SKIAENV $CBEENV $SPENV $LIBENV $DRMENV $EXTRA $LOCENV \\\n'),)


INPUT_RUN = (
    (b'ATL_KEY_TRACE=4000 ', b'ATL_KEY_TRACE=4000 ATL_DPAD_DEBUG=1 ATL_SKIA_ROOT_STATS=1 '),
    (b'ATL_IS_TELEVISION=1 ATL_DENSITY=320 ', b'ATL_INPUT_FIFO="$R/ti.in" ATL_IS_TELEVISION=1 ATL_DENSITY=320 '),
    (b'DP=$(cv DPAD); [ "$DP" = mouse ]', b'DP=$(cv DPAD); [ -n "$DP" ] || DP=keys; [ "$DP" = mouse ]'),
)
SOCKET_RUN = ((b'''S=/tmp/xdg/wayland-$(echo "$ID" | tr . -)
''', b'''S=/tmp/xdg/wayland-$(echo "$ID" | tr . -)
rm -f "$S"  # the last run's: it stays, and the wait below would take it for the new bridge's (app without a display)
'''),)
# when an app draws on the CPU instead of the GPU: the choice at the start, the minute after which a failure is
# forgotten, and the rule at the end (the rest of the script). They only work together, so all are replaced or none
GPU_PARTS = (rb'(?s)(?<=\nGPUENV=ATL_GPU_WL=1\n).*?(?=# ATL accepts multiple APKs)',
             rb'(?m)^\( while sleep 60; do .*$',
             rb'(?s)(?<=\n)# a crash or failure within a minute on the GPU.*')


# launchers made before 0.2.255 do not look for what waits in run/apps/<app>/: RUN_SH's lines for it go before the same
# line of theirs
UP_RUN = b"up() { cut -d' ' -f1 /proc/uptime; }\n"
WAIT_DIR = b"W=$M/run/apps/$ID\n"
WAIT_RUN = RUN_SH.encode()[RUN_SH.encode().index(b"# Some TVs do not let the manager write"):RUN_SH.encode().index(UP_RUN)]


def launcher_takes_over(appid):
    return WAIT_DIR in _launcher(appid)[1]


def _gpu_rule(script):
    """an app's launcher with the GPU rule of RUN_SH"""
    now = [re.findall(part, RUN_SH.encode()) for part in GPU_PARTS]
    if any(len(n) != 1 or len(re.findall(part, script)) != 1 for part, n in zip(GPU_PARTS, now)):
        return script
    for part, (text,) in zip(GPU_PARTS, now):
        script = re.sub(part, lambda _m: text, script)
    return script


def gpu_again(appid):
    """forget that an app failed on the GPU; True if it was off"""
    off = False
    for name in ("gpu-failed", "gpu-off"):
        try:
            os.remove(os.path.join(APPS, appid, "run", name))
            off = name == "gpu-off"
        except FileNotFoundError:
            pass
        except OSError as e:
            if not _refused(e):
                raise
            _wait(appid, "gpu-again", "", e)
            off = name == "gpu-off"
    return off


# 285: every launcher carries a version marker. upgrade_launcher_stamp
# regenerates the launcher whole from the current RUN_SH whenever the marker
# is missing or different - for every app, not only pre-machine-id ones.
# Before, whole blocks added to RUN_SH after an app was installed (the
# prefs-snapshot/session block of 283 among them) never reached that app's
# launcher unless it also happened to be pre-0.2.248, so e.g. HD VideoBox
# kept forgetting its session on a launcher without the snapshot block.
# Bump this marker whenever RUN_SH changes in a way installed apps need.
LAUNCHER_MARKER = b"# atl-launcher-version: 289"


def upgrade_launcher_stamp(appid):
    """Regenerate the app's launcher whole from RUN_SH when its version marker
    differs (285, every app); otherwise apply the piecemeal replacements
    (old size check, decoder capabilities, general settings, input). Only
    bin/run.sh is rewritten (atomically, via _publish): app data under run/
    is preserved. True if it was rewritten"""
    p, data = _launcher(appid)
    if not p:
        return False
    new = data
    if STAMP_RUN_OLD in new and STAMP_RUN_NEW.decode() in RUN_SH:
        new = new.replace(STAMP_RUN_OLD, STAMP_RUN_NEW, 1)
    if all(o in new for o, _n in CAPS_RUN) and all(n.decode() in RUN_SH for _o, n in CAPS_RUN):
        for o, n in CAPS_RUN:
            new = new.replace(o, n, 1)
    if GENERAL_RUN[0] in new:
        new = new.replace(GENERAL_RUN[0], GENERAL_RUN[1], 1)
    elif GENERAL_RUN_PREV in new:
        new = new.replace(GENERAL_RUN_PREV, GENERAL_RUN[1], 1)
    if GENERAL_RUN[1] in new:
        new = new.replace(b") | tr '\\n' ' ')\n", b") | tr '\\n' ' ' )\n", 1)
    if DRM_STORAGE_RUN not in new and GENERAL_RUN[1] in new:
        at = new.find(GENERAL_RUN[1])
        end = new.find(b'\n', at)
        if end >= 0:
            new = new[:end + 1] + DRM_STORAGE_RUN + new[end + 1:]
    if DRM_GMP_RUN not in new:
        at = new.find(b"# sound goes to the TV's PulseAudio;")
        if at >= 0:
            new = new[:at] + DRM_GMP_RUN + new[at:]
    for old, changed in DRM_ENV_RUN:
        if old in new and changed not in new:
            new = new.replace(old, changed, 1)
    for old, changed in INPUT_RUN + SOCKET_RUN:
        if old in new and changed not in new and changed.decode() in RUN_SH:
            new = new.replace(old, changed, 1)
    if WAIT_DIR not in new and new.count(UP_RUN) == 1:
        new = new.replace(UP_RUN, WAIT_RUN + UP_RUN)
    new = _gpu_rule(new)
    # Upgrade both the legacy launcher and the first private launcher,
    # which refused to start after the developer-mode boot permission reset.
    # 285: a missing/different version marker regenerates the launcher whole
    # from the current RUN_SH, for every app - crucially including launchers
    # that have machine-id but predate a later block such as the 283
    # prefs-snapshot/session block: piecemeal replacements cannot add whole
    # blocks. The older special cases stay as extra triggers (legacy and
    # first-private launchers, and pre-machine-id ones made before 0.2.248,
    # which never got the machine-id/locale/launch-bridge blocks - HD
    # AlfaBox on 0.2.263, log No36). The M= guard keeps a foreign script in
    # bin/run.sh untouched.
    legacy = (b'fixperm() { for t in home data;' in new and
              b'HOME="$R/home" ANDROID_APP_DATA_DIR="$R/data"' in new)
    first_private = b'private_state() (' in new and b' = "$(id -u):700" ] || exit 1' in new
    pre_machine_id = b'ATL_MACHINE_ID_FILE' not in new
    if ((LAUNCHER_MARKER not in new or legacy or first_private or pre_machine_id)
            and b'@MANAGER@' not in new and
            b'M=$(dirname "$D")/' + MANAGER_ID.encode() + b'\n' in new):
        new = RUN_SH.replace("@MANAGER@", MANAGER_ID).encode()
        log("launcher regenerated whole (version marker mismatch, app data preserved):", appid)
    if new == data:
        return False
    try:
        _publish(p, new, 0o755)
        return True
    except OSError:
        return False


def upgrade_app_helpers(appid):
    """an app's bin/run (the hardware video helper, atlvdec) and bin/libatlcbe.so are copies the manager put in when it
    made the app, so a manager update never reached them: apps made earlier ran the helper of 10 Dec, which
    ignored Mode B's audio (2026-12-11), while their settings asked for it. Replaced here with the manager's copies
    where they differ and the app's files are writable (a new file: a helper that is running keeps the old one); an
    app whose bin/run is the script (made by a manager without the helper) is left as it is. Names of the files
    replaced."""
    done = []
    b = os.path.join(APPS, appid, "bin")
    for src, name, mode in ((os.path.join(D, "bin", "atlvdec"), "run", 0o755),
                            (os.path.join(D, "bin", "libatlcbe.so"), "libatlcbe.so", 0o644)):
        dst = os.path.join(b, name)
        try:
            with open(src, "rb") as f:
                new = f.read()
            with open(dst, "rb") as f:
                old = f.read()
        except OSError:
            continue  # the manager or the app has no such file
        if old == new or (name == "run" and not old.startswith(b"\x7fELF")):
            continue
        try:
            _publish(dst, new, mode)
            done.append(name)
        except OSError as e:
            # an app made by 0.2.203's manager or older: its bin/ is root's 0755. Said, not skipped in silence
            log("helper of %s not updated (%s): Rebuild the app on the manager page" % (appid, e.strerror or e))
            try:
                title = json.load(open(os.path.join(APPS, appid, "appinfo.json"))).get("title", appid)
            except (OSError, ValueError):
                title = appid
            status("%s has an old video helper: press Rebuild on it in the manager page" % title)
    return done


def extra_requested(appid):
    for name, on in (("extra-logging-on", True), ("extra-logging-off", False)):
        if os.path.exists(_waiting(appid, name)):
            return on
    return report.extra_requested(os.path.join(APPS, appid, "run"))


def extra_logging(appid, on=True):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid, "run")):
        return False, "unknown app"
    names = ("extra-logging-on", "extra-logging-off")
    try:
        try:
            report.request_extra(os.path.join(APPS, appid, "run"), on)
            _waited(appid, *names)
        except OSError as e:
            if not _refused(e):
                raise
            _waited(appid, names[on])
            _wait(appid, names[not on], "", e)
    except OSError as e:
        return False, "cannot save (%s)" % e
    if not on:
        return True, _saved(appid, "extra logging is off from the next start of the app")
    if not helper_moved(appid) and not launcher_keeps_extra(appid):
        upgrade_launcher_extra(appid)
    if os.path.exists(_waiting(appid, names[0])) and not launcher_takes_over(appid):
        return True, _saved(appid, "")
    if not launcher_keeps_extra(appid):
        return True, ("extra logging is on for the next start only: this app was installed by an older ATL WebOS, "
                      "tap Reinstall once so it stays on. Open the app on the TV, make the problem happen, then tap Get report")
    return True, ("extra logging is on for every start of the app until you turn it off: open the app on the TV, make "
                  "the problem happen, then tap Get report")


def app_id_for(pkg):
    """Preserve existing wrapper IDs even after another colliding app is removed."""
    slug = re.sub(r"[^a-z0-9]", "", (pkg or "app").lower())[-40:] or "app"
    primary = PREFIX + slug
    suffix = hashlib.sha256(pkg.encode()).hexdigest()[:16]
    alternate = PREFIX + slug[:24] + suffix
    available = None
    for name in (primary, alternate):
        folder = os.path.join(APPS, name)
        if not os.path.lexists(folder) or not app_there(name):
            available = available or name
            continue
        try:
            with open(os.path.join(folder, "apk.conf")) as conf:
                if next((line[4:].strip() for line in conf if line.startswith("PKG=")), None) == pkg:
                    return name
        except (OSError, UnicodeError):
            continue  # Unreadable wrappers are occupied.
    if available is None:
        raise ValueError("Cannot safely identify the existing app")
    return available


def build_ipk(appid, title, apk_path, icon_png, pkg, leanback, out_path, splash_png=None, gl=None, resources=None):
    jail = jail_files()
    if not jail[0]:
        log("build_ipk: no verified jail files (%s) — built without them, USB move stays off" % jail[1])
    return wrapper_ipk.write_ipk(
        appid, title, apk_path, icon_png, pkg, leanback, out_path, splash_png, gl, resources,
        manager=D, launcher=RUN_SH.replace("@MANAGER@", MANAGER_ID).encode(),
        previous_version=app_version(appid), jail=jail)


# The TV's GL driver as rt/AppRun checks it before each app (bin/atlglprobe): its key=value result, run once per
# manager start. "result=ok" means a GLES context worked; AppRun starts apps without the driver when it is missing,
# does not load or crashes.
_gpu_lock = threading.Lock()
_gpu = None


def gpu_check(fresh=False):
    """fresh: run the driver check again now (the TV screen's "Check again"), not AppRun's result cached since boot"""
    global _gpu
    with _gpu_lock:
        if fresh:
            try:  # AppRun's cache of the probe, per user: the manager's own, apps keep theirs
                os.unlink("/tmp/atlnr-lg-gl-%d/probe.txt" % os.getuid())
            except OSError:
                pass
            _gpu = None
        if _gpu is None:
            res = {}
            try:
                # ATL_GL_PROBE_PIXEL: the probe also draws red and reads it back (pixel=, the status light's test)
                env = dict(os.environ, ATL_GL_PROBE_ONLY="1", ATL_GL_PROBE_PIXEL="1")
                for k in ("ATL_GL", "ATL_GL_PROBE", "WAYLAND_DISPLAY"):
                    env.pop(k, None)
                # as apps get it: a driver without a surfaceless display (Mali) opens its default display, LG's
                # compositor at $XDG_RUNTIME_DIR/wayland-0; without the variable it found none ("no-display")
                env["XDG_RUNTIME_DIR"] = "/tmp/xdg"
                env["ATL_GPU_WL"] = "1"  # the decision an app (a current launcher) gets
                # No window check here: on Mali TVs (no display without a window) the check opens a test window,
                # and when it closed while the manager's own window was up, webOS closed the manager at once (issue
                # report 15 Dec 2026, webOS 10.3.2, Mali-G57). Apps run that check at their own start, before their
                # window; the status light takes its result from their logs (tv_status).
                env["ATL_GL_PROBE_WINDOW"] = "0"
                out = subprocess.run(["sh", os.path.join(D, "rt", "AppRun")], env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, timeout=30).stdout.decode("utf-8", "replace")
                for line in out.splitlines():
                    k, sep, v = line.partition("=")
                    if sep and k.strip() and not k.startswith("stderr"):
                        res[k.strip()] = v.strip()
                res["_raw"] = out
            except Exception as e:
                res = {"result": "error", "error": repr(e)}
            _gpu = res
            log("gpu check", json.dumps({k: v for k, v in res.items() if not k.startswith("_")})[:600])
        return _gpu


# ---- the TV screen's status lights: what works on this TV, from real tests only ----
# Each light is green only when a test or an app's own run on this TV showed it working: the GPU light after the
# probe drew a red pixel and read it back, the others from what apps logged while they ran (Skia's GPU start, a
# video frame the TV's decoder showed, sound the app played, the pipeline the sound went into). Never from what the
# TV claims to support. Grey: nothing has tried it yet. The lines go to run/tvstatus.txt for nrui:
#   <ok|warn|bad|none>\t<label>\t<detail>   (six lights)   and   line\t<summary>
TVSTATUS = os.path.join(RUN, "tvstatus.txt")
RECHECK = os.path.join(RUN, "recheck")  # nrui's "Check again" makes it; removed when the check is done


def tv_status():
    return tv_lights.read(APPS, PREFIX, gpu_check())


def tv_status_loop():
    """run/tvstatus.txt, every 10 s from the logs (cached), the GPU test once per start and on Check again"""
    first = True
    while True:
        try:
            again = os.path.exists(RECHECK)
            if first or again:
                gpu_check(fresh=True)
            lights, line = tv_status()
            body = "".join("%s\t%s\t%s\n" % x for x in lights) + "line\t%s\n" % line
            tmp = TVSTATUS + ".tmp"
            with open(tmp, "w") as f:
                f.write(body)
            os.replace(tmp, TVSTATUS)
            if first or again:
                log("tv status", json.dumps([x[:2] for x in lights]), line)
            if again:
                os.unlink(RECHECK)
        except Exception as e:
            log("tv status failed:", repr(e))
            try:
                os.unlink(RECHECK)
            except OSError:
                pass
        first = False
        for _ in range(10):
            time.sleep(1)
            if os.path.exists(RECHECK):
                break


def soc_name():
    """the TV's chip as the kernel names it (/proc/cpuinfo Hardware, or the device tree model), or "" """
    try:
        for line in open("/proc/cpuinfo"):
            if line.lower().startswith("hardware") and ":" in line:
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    for p in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
        try:
            return open(p, "rb").read().decode("utf-8", "replace").strip("\x00 \n")
        except OSError:
            pass
    return ""


def gpu_fields():
    """report lines about the TV's chip and GPU driver (what the GL check found), for GPU-specific problems"""
    g = gpu_check()
    gpu = ", ".join(x for x in (g.get("gl_renderer"), g.get("gl_version")) if x) or "not identified"
    egl = "EGL %s %s, %s display, surfaceless/image/dmabuf %s/%s/%s" % (
        g.get("egl_vendor", "?"), g.get("egl_version", "?"), g.get("platform", "?"), g.get("ext_surfaceless", "?"),
        g.get("ext_image", "?"), g.get("ext_dmabuf", "?"))
    out = [("Chip", soc_name() or "?"), ("GPU", "%s (check: %s)" % (gpu, g.get("result", "?"))), ("GPU EGL", egl)]
    if "wl_result" in g:  # the window check (drivers without a surfaceless display, e.g. Mali)
        out.append(("GPU window", "%s: %s, %s, EGL %s %s via %s display" % (
            g.get("wl_result"), g.get("wl_gl_renderer", "?"), g.get("wl_gl_version", "?"), g.get("wl_egl_vendor", "?"),
            g.get("wl_egl_version", "?"), g.get("wl_display", "?"))))
    out.append(("GPU decision", g.get("decision", "?")))
    return out


def gpu_problem():
    """why the TV's GL driver cannot run GL-only apps (a short text), or None when it passed the check"""
    g = gpu_check()
    r = g.get("result", "")
    if r in ("ok", "skipped"):
        return None
    return {"no-driver": "no GL driver found in /usr/lib",
            "no-display": "the driver has no display", "no-config": "the driver has no usable config",
            "no-context": "the driver could not create a GLES context",
            "no-current": "the driver could not use a GLES context",
            "timeout": "the driver hung"}.get(r, "the driver failed to load (exit %s)" % g.get("rc", "?"))


# apps whose 32-bit libraries draw only with OpenGL: their apk.conf gets ENV_ATL_GL=lg (LG's GPU driver)
GL_LIBS = {"libflutter.so": "Flutter", "libunity.so": "Unity", "libgodot_android.so": "Godot", "libgdx.so": "libGDX"}


def needs_gl(apk_path):
    """the engine name if the APK's 32-bit libraries draw only with OpenGL (none of them run without a GL driver)"""
    try:
        import zipfile
        with zipfile.ZipFile(apk_path) as z:
            for n in z.namelist():
                if n.startswith("lib/armeabi") and os.path.basename(n) in GL_LIBS:
                    return GL_LIBS[os.path.basename(n)]
    except (OSError, ValueError, zipfile.BadZipFile):
        pass
    return None


COMPANION = "/tmp/usb/atl-store"
COMPANION_ID = "io.github.sarahahzub.atlstorage"


def helper_moved(appid):
    # Only the optional companion owns these links, even if the drive is absent.
    apk = os.path.join(APPS, appid, "app.apk")
    try:
        return os.readlink(apk) == COMPANION + "/apps/" + appid + "/payload/app.apk"
    except OSError:
        return False


def queue_usb_apk(appid, apk_path, resources):
    # Never replace a moved wrapper through webOS. Publish only a complete APK.
    inbox = COMPANION + "/updates"
    if resources or os.path.lexists(os.path.join(APPS, appid, "density.apk")):
        return False, "Restore this split app internally before updating it"
    try:
        live = os.path.join(APPS, appid, "app.apk")
        if not os.path.isfile(live) or not os.path.isdir(inbox):
            return False, "Connect USB and enable updates in ATL USB Storage first"
        if bundleapk.is_compact(live):  # the helper would refuse it at every sync, before the other apps' updates
            return False, "Restore this app to internal storage in ATL USB Storage before updating it"
        with tempfile.NamedTemporaryFile(dir=inbox, delete=False) as tmp:
            try:
                with open(apk_path, "rb") as source:
                    shutil.copyfileobj(source, tmp, 256 * 1024)
                tmp.flush()
                os.fchmod(tmp.fileno(), 0o644)
                os.fsync(tmp.fileno())
                os.replace(tmp.name, os.path.join(inbox, appid))
            finally:
                if os.path.exists(tmp.name):
                    os.unlink(tmp.name)
    except OSError as e:
        return False, "USB staging failed: " + str(e)
    return True, "Queued on USB. Close ATL and open ATL USB Storage to verify and apply."


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return -1


def _unlink_usb_cache(appid):
    """an install over an app on USB: its ART cache there belongs to the old APK, and the install puts app.apk back on
    internal storage. The link goes (also a dangling one: the drive can be gone for good), so the cache is made again
    internally. Returns the app's folder on the drive, to remove once the new APK is installed, or None."""
    on_usb, _ok, drive = app_usb_state(appid)
    if not on_usb:
        return None
    cache = os.path.join(APPS, appid, ART_CACHE)
    try:
        if os.path.islink(cache):
            os.unlink(cache)
    except OSError as e:
        log("install over USB: cannot drop the old ART cache link:", repr(e))
    return _usb_app_dir({"mount": drive}, appid) if drive else None


def _compact(apk_path, title, resource_size=0):
    """An APK of our own (an upload, a download, a merged bundle) stores its code once on the TV, if there is room for the
    larger file. ATL USB Storage updates an app it moved only if both APKs have an intact signature, so where it is in
    use the APK stays as it came."""
    if os.path.isdir(COMPANION) or os.path.isdir(os.path.join(APPS, COMPANION_ID)):
        return
    try:
        status("preparing %s" % title)
        free, before, nlib = free_mb(), os.path.getsize(apk_path), _apk_parts(apk_path)[1]

        def fits(size, dex):
            if free is None:
                return True
            need = _need_mb(size, resource_size, nlib, dex // 20, dex)
            return size >> 20 < free - 20 and need << 20 <= (free << 20) + before - size
        if bundleapk.compact_apk(apk_path, fits):
            log("install: %s stored once: APK %d -> %d bytes" % (title, before, os.path.getsize(apk_path)))
    except Exception as e:  # installed as it came
        log("install: APK kept as it came:", repr(e))


def install_apk(apk_path, src, resources=None, compact=False):
    """APK file -> webOS app; returns (ok, message). compact: the file may be rewritten"""
    if not runtime_available():
        _on, target = runtime_on_usb()
        return False, ("the shared runtime is on the USB drive %s, which is not connected — reconnect it to install apps"
                       % (target or "?")) if _on else "the shared runtime is missing (rt/AppRun is not executable)"
    status("reading %s" % src)
    try:
        info = apkinfo.info(apk_path)
    except Exception as e:
        return False, "not an APK (%s)" % e
    pkg = info.get("package")
    if not pkg:
        return False, "not an APK (no package name)"
    title = (info.get("label") or pkg).strip()[:40].replace('"', "'").replace("\\", " ")  # run.sh reads it with sed
    icon = info.get("icon_png")
    if not icon:
        icon = open(os.path.join(D, "bin", "default-icon.png"), "rb").read()
    splash = None
    try:
        import atlicon
        ic, splash = atlicon.wrapper_art(icon, True, True, log, title=title)
        if ic:
            icon = ic
    except Exception as e:
        log("badge/splash failed", repr(e))
    appid = app_id_for(pkg)
    # another try for the GPU: run/gpu-off (set when the app ended within a minute on the GPU) stays after an
    # install over the app, and only removing the app (and its data) cleared it (issue #17)
    try:
        if gpu_again(appid):
            log("install %s: GPU on again (run/gpu-off removed)" % appid)
    except OSError:
        pass
    left = os.path.isdir(os.path.join(APPS, appid)) and not app_there(appid)
    if left or not os.path.isdir(os.path.join(APPS, appid)):
        _waited(appid)  # of an earlier install that was removed on the TV's home screen
    if helper_moved(appid):
        return queue_usb_apk(appid, apk_path, resources)
    if compact:
        _compact(apk_path, title, len(resources) if resources else 0)
    full = room_for(apk_path, len(resources) if resources else 0)
    if full:
        status("%s: %s" % (title, full))
        return False, full
    old_usb = _unlink_usb_cache(appid)
    apk_size = os.path.getsize(apk_path)  # now: a rebuild installs over this very file
    ipk = os.path.join(WORK, appid + ".ipk")
    try:  # the IPK goes in any case (also a partial one after an error, e.g. the flash got full)
        status("building %s (%s)" % (title, appid))
        gl = needs_gl(apk_path)
        ver = build_ipk(appid, title, apk_path, icon, pkg, info.get("leanback"), ipk, splash, gl, resources)
        os.chmod(ipk, 0o644)
        os.chmod(WORK, 0o755)
        status("installing %s" % title)
        fin = lambda t: re.search(r'"state"\s*:\s*"(installed|install failed|failed|.*fail.*)"', t) or '"errorText"' in t
        out = lunapub_until("luna://com.webos.appInstallService/dev/install",
                            {"id": appid, "ipkUrl": ipk, "subscribe": True}, fin, timeout=600,
                            poll=lambda: app_version(appid) == ver and _size(os.path.join(APPS, appid, "app.apk")) == apk_size)
    finally:
        try:
            os.remove(ipk)
        except OSError:
            pass
    log("dev/install", appid, out.replace("\n", " ")[-600:])
    failed = re.search(r'"state"\s*:\s*"[^"]*fail[^"]*"|"errorText"\s*:\s*"[^"]+|"returnValue"\s*:\s*false', out, re.I)
    ok = not failed and (app_version(appid) == ver or re.search(r'"state"\s*:\s*"installed"', out))
    if ok:
        if left:
            _run_afresh(appid)
        if old_usb and not os.path.islink(os.path.join(APPS, appid, "app.apk")):
            storage_files.remove_tree(old_usb)
        status("preparing %s (native libraries, compiled code)" % title)
        prepare_app(appid)
        cleanup_helper_sync()
        status("installed %s: open it from the home screen" % title)
        # external-player discovery must see a just-installed player without waiting for the
        # next manager-page state poll (HD VideoBox saw no new players, 2026-12-18)
        write_installed_registry()
        if gl:
            bad = gpu_problem()
            if bad:
                log("install", appid, "is a", gl, "app; GPU check:", bad)
                return True, ("installed %s (%s), but it is a %s app: it draws only with OpenGL, and this TV's GPU "
                              "driver did not pass the check (%s), so it will probably not start" % (title, appid, gl, bad))
            return True, "installed %s (%s; a %s app: it draws on the TV's GPU)" % (title, appid, gl)
        return True, "installed %s (%s)" % (title, appid)
    m = re.search(r'"errorText"\s*:\s*"([^"]*)"', out)
    status("install of %s failed: %s" % (title, m.group(1) if m else "see log"))
    return False, "install failed: %s" % (m.group(1) if m else out[-300:])


# ------------------------------------------------------------------ uninstall cleanup
# Uninstalling the manager removes its Android apps too. webOS runs nothing of a developer app at its uninstall, so:
# the manager's own service (io.github.sarahahzub.webosatl.service) keeps a marker in a private DB8 kind, which
# webOS deletes with the manager (not on updates), and a separate helper app (bin/clean.ipk) has a persistent
# Activity Manager watch on it. The kind's deletion starts the helper, which removes the apps listed here and then
# itself (manager/clean/service.js). The helper is (re)installed when missing or older, and gets the current app
# list after every install and removal.
CLEAN_ID = "io.github.sarahahzub.webosatl.clean"
_clean_lock = threading.Lock()


def cleanup_helper_sync():
    threading.Thread(target=_cleanup_helper_sync, daemon=True).start()


def _arm_ok(reply):
    # luna-send-pub can print diagnostics alongside the single JSON reply.
    # Nested operations (e.g. putKind) can succeed even when the watch fails.
    for line in reply.splitlines():
        try:
            result = json.loads(line)
        except ValueError:
            continue
        if isinstance(result, dict) and "returnValue" in result:
            return result["returnValue"] is True
    return False


def _cleanup_helper_sync():
    with _clean_lock:
        try:
            ipk = os.path.join(D, "bin", "clean.ipk")
            try:
                want = open(os.path.join(D, "bin", "clean.version")).read().strip()
            except OSError:
                want = None
            # the marker first: without it the helper must not be armed (it would read a missing marker as an
            # uninstalled manager)
            for delay in (0, 2, 5):
                if delay:
                    time.sleep(delay)
                r1 = lunapub("luna://%s.service/arm" % MANAGER_ID, {}, wait_ms=30000, timeout=40)
                if _arm_ok(r1):
                    break
            else:
                log("cleanup helper: the manager's marker service did not answer (%s): uninstall cleanup is off" % r1.strip()[-200:])
                return
            if want and os.path.isfile(ipk) and app_version(CLEAN_ID) != want:
                fin = lambda t: re.search(r'"state"\s*:\s*"(installed|install failed|failed|.*fail.*)"', t) or '"errorText"' in t
                out = lunapub_until("luna://com.webos.appInstallService/dev/install",
                                    {"id": CLEAN_ID, "ipkUrl": ipk, "subscribe": True}, fin, timeout=180,
                                    poll=lambda: app_version(CLEAN_ID) == want)
                log("cleanup helper install:", app_version(CLEAN_ID), out.replace("\n", " ")[-300:])
            if app_version(CLEAN_ID) is None:
                log("cleanup helper: not installed, uninstall cleanup is off")
                return
            apps = sorted(a["id"] for a in installed())
            # USB data to clean up too: a drive was set up for ATL (its apps' files are on it, or may be)
            usb = bool(_usb_conf_id())
            # the helper keeps the list it last saved: a failed save is tried again (here, then at the next start)
            for attempt in range(5):
                r2 = lunapub("luna://%s.service/arm" % CLEAN_ID, {"apps": apps, "usb": usb}, wait_ms=30000, timeout=40)
                if _arm_ok(r2):
                    log("cleanup helper armed, %d apps: marker %s | helper %s" % (len(apps), r1.strip()[-200:], r2.strip()[-300:]))
                    return
                log("cleanup helper: saving the app list failed (try %d): %s" % (attempt + 1, r2.strip()[-200:]))
                if attempt < 4:
                    time.sleep(30)
                    apps = sorted(a["id"] for a in installed())
                    usb = bool(_usb_conf_id())
            log("cleanup helper: unable to confirm the current uninstall watch")
        except Exception as e:
            log("cleanup helper:", repr(e))


def remove_app(appid, allow_legacy=False):
    if "/" in appid or not (appid.startswith(PREFIX) or (allow_legacy and (appid in LEGACY_MANAGER_IDS or appid.startswith(LEGACY_PREFIXES)))):
        return False, "not a ATL WebOS app"
    if helper_moved(appid):
        return False, "Restore the app in ATL USB Storage before uninstalling"
    _on_usb, _usb_ok, _usb_drive = app_usb_state(appid)
    status("removing %s" % appid)
    lunapub("luna://com.webos.applicationManager/dev/closeByAppId", {"id": appid}, timeout=20)
    fin = lambda t: re.search(r'"state"\s*:\s*"(removed|.*fail.*)"', t) or '"errorText"' in t
    out = lunapub_until("luna://com.webos.appInstallService/dev/remove", {"id": appid, "subscribe": True}, fin,
                        timeout=180, poll=lambda: not app_there(appid))
    log("dev/remove", appid, out.replace("\n", " ")[-400:])
    for _ in range(20):
        if not app_there(appid):
            shutil.rmtree(os.path.join(APPS, appid), ignore_errors=True)  # what webOS 3 leaves, as far as it may
            _waited(appid)
            _rm, left = _remove_usb_trees(appid)
            cleanup_helper_sync()
            status("removed %s" % appid)
            if left:
                return True, "removed, but its USB copy could not be deleted — it is listed under leftovers"
            if _on_usb and not _usb_ok:
                return True, "removed (its data stays on the disconnected USB drive — reconnect the drive and it will show up under leftovers)"
            return True, "removed"
        time.sleep(1)
    return False, "remove failed: " + out[-300:]


def _usb_tree_paths(appid):
    """USB trees belonging to one app: <drive>/webosatl/<appid> on every detected drive"""
    out = []
    try:
        drives = detect_usb_drives()
    except Exception:
        return out
    for d in drives:
        p = os.path.join(d["mount"], USB_DIR, appid)
        if os.path.lexists(p):
            out.append(p)
    return out


def _remove_usb_trees(appid):
    """delete an app's USB trees (they survive dev/remove of the wrapper dir); returns (removed, left)"""
    removed, left = [], []
    for p in _usb_tree_paths(appid):
        try:
            storage_files.remove_tree(p)
            if os.path.lexists(p):
                left.append(p)
            else:
                removed.append(p)
        except OSError as e:
            log("USB tree not removed:", p, e)
            left.append(p)
    return removed, left


def remove_all_apps():
    """remove every installed app (the manager itself stays): one call for the page's Remove-all button"""
    apps = [a["id"] for a in installed()]
    if not apps:
        return True, "no apps installed"
    done, failed = [], []
    for appid in apps:
        ok, _msg = remove_app(appid)
        (done if ok else failed).append(appid)
    _legacy_cache["t"] = 0
    status("removed all apps: %d ok, %d failed" % (len(done), len(failed)))
    if failed:
        return False, "removed %d apps; failed: %s" % (len(done), ", ".join(failed))
    return True, "removed %d apps" % len(done)


_legacy_cache = {"t": 0, "items": []}


def legacy_items():
    """leftovers of the pre-rename manager: old-ID apps/manager, orphaned USB trees, the USB runtime tree.
    Listed only — nothing is removed until the user taps Remove in the page. Cached 60 s (sizes walk trees)."""
    if time.time() - _legacy_cache["t"] < 60:
        return _legacy_cache["items"]
    out = []
    try:
        names = sorted(os.listdir(APPS))
    except OSError:
        names = []
    for d in names:
        if d in LEGACY_MANAGER_IDS or d.startswith(LEGACY_PREFIXES):
            title = d
            try:
                title = json.load(open(os.path.join(APPS, d, "appinfo.json"))).get("title", d)
            except (OSError, ValueError):
                pass
            try:
                mb = round(storage_files.tree_stats(os.path.join(APPS, d))[1] / 1048576.0, 1)
            except OSError:
                mb = 0
            out.append({"id": d, "title": title, "mb": mb, "drive": "",
                        "kind": "manager" if d in LEGACY_MANAGER_IDS else "app"})
    try:
        drives = detect_usb_drives()
    except Exception:
        drives = []
    try:
        rt_on_usb = runtime_on_usb()[0]
    except Exception:
        rt_on_usb = False
    for drv in drives:
        base = os.path.join(drv["mount"], USB_DIR)
        try:
            entries = sorted(os.listdir(base))
        except OSError:
            continue
        for e in entries:
            p = os.path.join(base, e)
            if e == "rt":
                if not rt_on_usb and os.path.isdir(p):
                    try:
                        mb = round(storage_files.tree_stats(p)[1] / 1048576.0, 1)
                    except OSError:
                        mb = 0
                    out.append({"id": "rt", "title": "Shared runtime on USB (%s)" % drv["mount"],
                                "mb": mb, "drive": drv["mount"], "kind": "usb-runtime"})
                continue
            if e.startswith(PREFIX) or e.startswith(LEGACY_PREFIXES):
                if os.path.isdir(os.path.join(APPS, e)):
                    continue  # live app: its wrapper dir exists, the USB tree belongs to it
                if not os.path.lexists(p):
                    continue
                try:
                    mb = round(storage_files.tree_stats(p)[1] / 1048576.0, 1)
                except OSError:
                    mb = 0
                out.append({"id": e, "title": e, "mb": mb, "drive": drv["mount"], "kind": "usb"})
    _legacy_cache["t"] = time.time()
    _legacy_cache["items"] = out
    return out


def remove_legacy(appid, drive, kind):
    """remove one leftover listed by legacy_items(): an old-ID app/manager, an orphaned USB tree, or the USB
    runtime tree. Only ever runs when the user taps Remove — never automatic, never a silent wipe."""
    if kind in ("app", "manager"):
        if not (appid in LEGACY_MANAGER_IDS or appid.startswith(LEGACY_PREFIXES)):
            return False, "not a leftover"
        ok, msg = remove_app(appid, allow_legacy=True)
        if ok:
            _legacy_cache["t"] = 0
        return ok, msg
    if kind in ("usb", "usb-runtime"):
        if not appid or "/" in appid or not drive:
            return False, "bad leftover"
        if kind == "usb" and not (appid.startswith(PREFIX) or appid.startswith(LEGACY_PREFIXES)):
            return False, "not a leftover"
        try:
            mounts = [d["mount"] for d in detect_usb_drives()]
        except Exception:
            return False, "no USB drive found"
        if drive not in mounts:
            return False, "that USB drive is not connected"
        if kind == "usb-runtime":
            try:
                _on_usb = runtime_on_usb()[0]
            except Exception:
                _on_usb = False
            if _on_usb:
                return False, "the runtime is on that USB drive — it is in use"
        p = os.path.join(drive, USB_DIR, "rt" if kind == "usb-runtime" else appid)
        if not os.path.lexists(p):
            return False, "already gone"
        try:
            storage_files.remove_tree(p)
        except OSError as e:
            return False, "could not remove (%s)" % e
        if os.path.lexists(p):
            return False, "could not remove (in use or not writable)"
        _legacy_cache["t"] = 0
        status("removed leftover %s" % p)
        return True, "removed"
    return False, "unknown leftover"


def work(fn, *a):
    if not lock.acquire(blocking=False):
        return False, "busy: %s" % busy["what"]
    try:
        busy["what"] = NAMES.get(fn.__name__, fn.__name__)
        return fn(*a)
    except Exception as e:
        log("failed", fn.__name__, repr(e))
        status("error: %s" % e)
        return False, str(e)
    finally:
        busy["what"] = ""
        lock.release()


def _install_file(path, name):
    """Install path, merging a bundle APK first when it is one."""
    try:
        kind = bundleapk.detect_bundle(path)
    except Exception:
        kind = "unknown"
    if kind in ("apks", "apks-bundletool", "xapk"):
        merged = os.path.join(WORK, "merged.apk")
        try:
            try:
                out, rep = bundleapk.merge_to_apk(path, merged)
                entry, resources = bundleapk.density_apk(path, out)
            except (bundleapk.BundleError, ValueError) as e:
                return False, str(e)
            if entry:
                rep["picked"].append(entry)
            ok, msg = install_apk(out, name, resources, compact=True)
            if ok:
                picked = ", ".join(rep.get("picked") or []) or "base only"
                msg = "%s (bundle: %s)" % (msg, picked)
            return ok, msg
        finally:
            try:
                os.remove(merged)
            except OSError:
                pass
    if kind == "aab":
        return False, ("App Bundle (.aab) cannot be installed directly - convert it "
                       "to .apks with bundletool (bundletool build-apks) on a PC and upload that instead.")
    abis = _apk_abis(path)
    if abis and not abis & {"armeabi-v7a", "armeabi"}:
        return False, ("This APK is for %s only, and the TV needs 32-bit ARM. Download the armeabi-v7a "
                       "(or universal) version of the app." % ", ".join(sorted(abis)))
    return install_apk(path, name, compact=True)


def _apk_abis(path):
    """the ABIs an APK ships native libraries for (lib/<abi>/*.so), empty for an APK without native code"""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            return {n.split("/")[1] for n in z.namelist() if n.startswith("lib/") and n.endswith(".so") and n.count("/") >= 2}
    except (OSError, zipfile.BadZipFile):
        return set()


def _url_label(url):
    """host + full file name for status/errors; never url[:80] (that cut the .apk off the
    VLC catalog URL on the TV, 2026-12-18 23:22, and looked like a broken link)."""
    u = urllib.parse.urlparse(url or "")
    name = urllib.parse.unquote(u.path.rsplit("/", 1)[-1]) or u.netloc
    return "%s (%s)" % (name, u.netloc) if u.netloc else name

def from_url(url, mirrors=(), label=""):
    urls = [url] + [m for m in mirrors if m and m != url]
    if not urls or not all(re.match(r"^https?://", u or "") for u in urls):
        return False, "треба http(s) посилання"
    os.makedirs(WORK, exist_ok=True)
    tmp = os.path.join(WORK, "dl.apk")
    errors = []
    for i, u in enumerate(urls):
        name = label or _url_label(u)
        status("завантажую %s%s" % (name, " (резервне дзеркало)" if i else ""))
        log("download", u)
        try:
            try:
                # shared downloader: browser UA, redirects, progress, DNS/network retries with
                # backoff, resume; catalog entries may name an official fallback mirror
                _download_file(u, tmp, MAX_APK, name)
            except ValueError as e:
                if str(e) == WEB_PAGE:
                    return False, WEB_PAGE
                errors.append(str(e))
                log("download failed", u, str(e))
                if i + 1 < len(urls):
                    status("не вийшло з %s, пробую резервне дзеркало…" % urllib.parse.urlparse(u).netloc)
                continue
            return _install_file(tmp, urllib.parse.unquote(u.rsplit("/", 1)[-1].split("?")[0])[:80])
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return False, "не вдалося завантажити APK: " + " | ".join(errors)


def _receive(source, dest, length):
    """For HTTP uploads read exactly the body, never the following request."""
    if length is not None and not 0 < length <= MAX_APK:
        raise ValueError("file too big or empty")
    received = 0
    while length is None or received < length:
        block = source.read(65536 if length is None else min(65536, length - received))
        if not block:
            if not received or length is not None:
                raise ValueError("incomplete transfer")
            break
        received += len(block)
        if received > MAX_APK:
            raise ValueError("file too big")
        dest.write(block)
    dest.flush()


def _open_url(url, timeout):
    """GET url; spaces and letters outside ASCII in its path are encoded the way a browser does it"""
    parts = urllib.parse.urlsplit(url)
    safe = "%/:=&?~+!$,;'@()*[]"
    url = parts._replace(path=urllib.parse.quote(parts.path, safe), query=urllib.parse.quote(parts.query, safe)).geturl()
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "webosatl-nr/1"}), timeout=timeout)


def code_link(code):
    """(ok, link or message) for a Downloader code: a number in AFTVnews' public link shortener. Its page names the link
    and then goes there. Nothing is downloaded here: the page shows the link first, one wrong digit is another app."""
    if not re.fullmatch(r"[0-9]{1,12}", code):
        return False, "A Downloader code has only numbers"
    try:
        with _open_url(CODE_SITE + code, 20) as response:
            text = response.read(1 << 20).decode("utf-8", "replace")
        link = re.search(r'window\.location\s*=\s*("https?:(?:[^"\\\n]|\\.)+")', text)
        if link:
            return True, json.loads(link.group(1))
    except (OSError, ValueError, http.client.HTTPException) as e:
        return False, "Could not look up code %s: %s" % (code, e)
    if "that you entered" in text:
        return False, "Code %s does not exist. Check the number." % code
    return False, "aftvnews.com gave no link for code %s. Try again later or paste the link." % code

def from_upload(path, name):
    return _install_file(path, name)


# ------------------------------------------------------------------ webOS IPK install
# The manager already installs its Android wrappers and the cleanup helper through
# com.webos.appInstallService/dev/install via luna-send-pub from its sandbox (install_apk,
# _cleanup_helper_sync), so a user IPK takes the same route. It only works while Developer
# Mode is on on the TV; the service refusal text is logged and shown, never hidden.
MAX_IPK = 400 << 20
IPK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,127}$")

def _ar_members(path):
    """[(name, offset, size)] of an ar archive (the IPK container), or raise ValueError."""
    out = []
    with open(path, "rb") as f:
        if f.read(8) != b"!<arch>\n":
            raise ValueError("не IPK: немає ar-заголовка")
        while True:
            h = f.read(60)
            if len(h) < 60:
                break
            try:
                size = int(h[48:58].decode("ascii", "replace").strip() or 0)
            except ValueError:
                raise ValueError("не IPK: битий ar-заголовок")
            out.append((h[0:16].decode("ascii", "replace").strip().rstrip("/"), f.tell(), size))
            f.seek(size + (size % 2), 1)
    return out

def ipk_info(path):
    """{id, version, title, arch, description} from an IPK control.tar.gz (+ appinfo.json
    title from data.tar.gz when cheaply readable). Raises ValueError with a Ukrainian reason."""
    members = _ar_members(path)
    names = [m[0] for m in members]
    if "debian-binary" not in names or not any(n.startswith("control.tar") for n in names) \
            or not any(n.startswith("data.tar") for n in names):
        raise ValueError("не IPK: немає debian-binary/control/data")
    info = {}
    with open(path, "rb") as f:
        for name, off, size in members:
            if name.startswith("control.tar"):
                f.seek(off)
                raw = f.read(min(size, 4 << 20))
                try:
                    t = tarfile.open(fileobj=io.BytesIO(raw), mode="r:*")
                    ctl = None
                    for m in t.getmembers():
                        if os.path.basename(m.name) == "control":
                            ctl = t.extractfile(m).read().decode("utf-8", "replace")
                    if ctl is None:
                        raise ValueError("не IPK: у control.tar немає control")
                except (tarfile.TarError, EOFError, OSError) as e:
                    raise ValueError("не IPK: control не читається (%s)" % e)
                for line in ctl.splitlines():
                    if ":" in line and not line.startswith((" ", "\t")):
                        k, v = line.split(":", 1)
                        info[k.strip().lower()] = v.strip()
                break
    pkg, ver = info.get("package", ""), info.get("version", "")
    if not IPK_ID_RE.match(pkg):
        raise ValueError("не IPK: поганий Package у control (%r)" % pkg[:60])
    if not ver or len(ver) > 64:
        raise ValueError("не IPK: немає Version у control")
    title = pkg
    # appinfo.json title from the data tar (streamed, stops at the first appinfo.json)
    try:
        with open(path, "rb") as f:
            for name, off, size in members:
                if name.startswith("data.tar"):
                    f.seek(off)
                    raw = f.read(size)
                    t = tarfile.open(fileobj=io.BytesIO(raw), mode="r:*")
                    for m in t:
                        if m.name.endswith("/appinfo.json") and m.size < 65536:
                            aj = json.loads(t.extractfile(m).read().decode("utf-8", "replace"))
                            if aj.get("id") == pkg and aj.get("title"):
                                title = str(aj["title"])[:80]
                            break
                    break
    except Exception:
        pass
    return {"id": pkg, "version": ver, "title": title,
            "arch": info.get("architecture", ""), "description": info.get("description", "")[:200]}

def _staged_ipk_path():
    return os.path.join(WORK, "staged.ipk")

def _staged_ipk_meta_path():
    return os.path.join(WORK, "staged-ipk.json")

def staged_ipk():
    try:
        meta = json.load(open(_staged_ipk_meta_path()))
        if os.path.isfile(_staged_ipk_path()):
            return meta
    except (OSError, ValueError):
        pass
    return None

def _stage_ipk(path, source):
    """Validate + park an IPK for the confirmation card. Returns (ok, Ukrainian msg)."""
    try:
        size = os.path.getsize(path)
    except OSError as e:
        return False, "файл не читається: %s" % e
    if size <= 0 or size > MAX_IPK:
        return False, "IPK завеликий або порожній (ліміт %d MB)" % (MAX_IPK >> 20)
    try:
        info = ipk_info(path)
    except ValueError as e:
        return False, str(e)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    os.makedirs(WORK, exist_ok=True)
    if os.path.abspath(path) != os.path.abspath(_staged_ipk_path()):
        shutil.copyfile(path, _staged_ipk_path())
    os.chmod(_staged_ipk_path(), 0o644)
    os.chmod(WORK, 0o755)
    meta = dict(info, size=size, sha256=h.hexdigest(), source=source[:200], ts=int(time.time()),
                installed_version=app_version(info["id"]))
    with open(_staged_ipk_meta_path(), "w") as f:
        json.dump(meta, f)
    status("IPK готовий до підтвердження: %s %s" % (info["title"], info["version"]))
    return True, ("IPK %s (%s) версія %s, %.1f MB — підтвердь встановлення нижче"
                  % (info["title"], info["id"], info["version"], size / 1048576.0))

def ipk_from_upload(path, name):
    try:
        return _stage_ipk(path, "файл з телефона: " + name)
    finally:
        try:
            if os.path.abspath(path) != os.path.abspath(_staged_ipk_path()):
                os.remove(path)
        except OSError:
            pass


# Shared big-file download (IPK by link + self-update use the SAME path, bug 2026-12-18 23:09:
# a GitHub release IPK link pasted into the manager "does not download" - the link itself is live,
# 302 -> release-assets -> 200, 114062868 B). The old code sent a bare UA, showed no progress for
# minutes and returned a generic error, so a slow TV download looked dead. This helper: browser UA,
# explicit redirect following incl. 308 (signed release-assets URL, query never logged), TLS with
# SNI via a default context, progress status in MB/%, stall + total timeouts, size verification,
# one Range resume retry if the connection drops mid-file, Ukrainian errors with the real reason.
class _Redirect308(urllib.request.HTTPRedirectHandler):
    max_redirections = 10
    def http_error_308(self, req, fp, code, msg, headers):
        return self.http_error_302(req, fp, code, msg, headers)
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        log("download redirect", code, "->", urllib.parse.urlparse(newurl).netloc)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def _download_file(url, tmp, max_bytes, label, expect_size=0):
    """Download url to tmp. Returns (bytes, sha256hex). Raises ValueError (Ukrainian) on failure."""
    def _encoded(u):
        parts = urllib.parse.urlsplit(u)
        safe = "%/:=&?~+!$,;'@()*[]"
        return parts._replace(path=urllib.parse.quote(parts.path, safe), query=urllib.parse.quote(parts.query, safe)).geturl()
    n, total, started, last_status = 0, expect_size or 0, time.time(), 0.0
    for attempt in range(4):
        headers = {"User-Agent": "Mozilla/5.0 (SMART-TV; Linux; Tizen) AppleWebKit/537.36 (KHTML, like Gecko) Safari/537.36",
                   "Accept": "application/octet-stream,*/*", "Accept-Encoding": "identity"}
        if n:
            headers["Range"] = "bytes=%d-" % n
        req = urllib.request.Request(_encoded(url), headers=headers)
        try:
            redirects = 0
            while True:
                try:
                    response = urllib.request.urlopen(req, timeout=30)
                    break
                except urllib.error.HTTPError as he:
                    loc = he.headers.get("Location") if he.headers else None
                    if he.code in (301, 302, 303, 307, 308) and loc and redirects < 5:
                        redirects += 1
                        req = urllib.request.Request(urllib.parse.urljoin(req.full_url, loc), headers=headers)
                        continue
                    raise
            with response as r:
                if n and getattr(r, "status", 200) != 206:
                    n = 0  # server ignored Range: start over, do not append a second copy
                rh = getattr(r, "headers", None)
                clen = int(rh.get("Content-Length") or 0) if rh else 0
                if clen:
                    total = n + clen
                if total and total > max_bytes:
                    raise ValueError("%s завеликий: %.0f MB (ліміт %d MB)" % (label, total / 1048576.0, max_bytes >> 20))
                final_url = r.geturl() if hasattr(r, "geturl") else req.full_url
                log("download", label, "host", urllib.parse.urlparse(final_url).netloc,
                    "total", total or "?", "resume-at", n)
                with open(tmp, "ab" if n else "wb") as f:
                    while True:
                        if time.time() - started > 1800:
                            raise ValueError("%s: завантаження триває понад 30 хв, зупинено на %.1f MB" % (label, n / 1048576.0))
                        b = r.read(1 << 16)
                        if not b:
                            break
                        n += len(b)
                        if n > max_bytes:
                            raise ValueError("%s завеликий (ліміт %d MB)" % (label, max_bytes >> 20))
                        f.write(b)
                        if time.time() - last_status >= 3:
                            last_status = time.time()
                            status("качаю %s: %.1f%s MB%s" % (label, n / 1048576.0,
                                   (" з %.1f" % (total / 1048576.0)) if total else "",
                                   (" (%d%%)" % (n * 100 // total)) if total else ""))
            break
        except urllib.error.HTTPError as e:
            raise ValueError("сервер відмовив (HTTP %d) для %s — посилання застаріло або сервер блокує телевізор" % (e.code, label))
        except ValueError:
            raise
        except Exception as e:
            log("download attempt failed", label, attempt, n, repr(e))
            reason = getattr(e, "reason", e)
            dns = isinstance(reason, socket.gaierror) or "Name or service not known" in str(e) \
                or "Temporary failure in name resolution" in str(e)
            if attempt == 3:
                host = urllib.parse.urlparse(url).netloc
                if dns:
                    raise ValueError("телевізор не зміг знайти сервер %s (DNS: тимчасова помилка "
                                     "розпізнавання імені) для %s після 4 спроб; перевір інтернет/DNS "
                                     "телевізора або спробуй ще раз" % (host, label))
                raise ValueError("не скачався %s: %s (мережа/DNS/TLS телевізора або сервер недоступний; скачано %.1f MB)"
                                 % (label, str(e)[:160], n / 1048576.0))
            if dns:
                status("DNS телевізора не відповів для %s, повторюю (%d/4)…" %
                       (urllib.parse.urlparse(url).netloc, attempt + 2))
            else:
                status("зв'язок обірвався на %.1f MB, продовжую %s…" % (n / 1048576.0, label))
            time.sleep(2 + attempt * 3)
    try:
        with open(tmp, "rb") as f:
            head = f.read(512).lstrip(b"\xef\xbb\xbf \t\r\n")
    except OSError:
        head = b""
    if head.startswith(b"<"):
        raise ValueError(WEB_PAGE)
    if n == 0:
        raise ValueError("сервер віддав порожній файл (%d байт) замість %s" % (n, label))
    if total and n != total:
        raise ValueError("%s скачався неповністю: %d з %d байт, спробуй ще раз" % (label, n, total))
    h = hashlib.sha256()
    with open(tmp, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    log("downloaded", label, n, "bytes in", round(time.time() - started, 1), "s")
    status("скачано %s: %.1f MB" % (label, n / 1048576.0))
    return n, h.hexdigest()

def ipk_from_url(url):
    if not re.match(r"^https?://", url or ""):
        return False, "потрібне посилання http(s):// на .ipk"
    os.makedirs(WORK, exist_ok=True)
    tmp = os.path.join(WORK, "dl.ipk")
    status("качаю IPK з %s…" % urllib.parse.urlparse(url).netloc)
    try:
        _download_file(url, tmp, MAX_IPK, "IPK")
    except ValueError as e:
        return False, str(e)
    try:
        return _stage_ipk(tmp, url)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass

def ipk_dismiss():
    for p in (_staged_ipk_path(), _staged_ipk_meta_path()):
        try:
            os.remove(p)
        except OSError:
            pass
    return True, "IPK скасовано, файл видалено з телевізора"

def ipk_install(sha256):
    """Confirmed install of the staged IPK through dev/install (data preserved on update)."""
    meta = staged_ipk()
    if not meta:
        return False, "немає IPK, готового до встановлення — спочатку файл або посилання"
    if sha256 and sha256 != meta.get("sha256"):
        return False, "sha256 не збігається з показаним — встановлення скасовано"
    appid, ver = meta["id"], meta["version"]
    if appid == MANAGER_ID:
        # own update kills the manager and webOS does not relaunch it: arm the
        # service autostart activity first so the relay returns by itself
        try: arm_autostart()
        except Exception as e: log("autostart arm before self-update failed", repr(e)[:160])
    status("встановлюю IPK %s %s" % (meta["title"], ver))
    fin = lambda t: re.search(r'"state"\s*:\s*"(installed|install failed|failed|.*fail.*)"', t) or '"errorText"' in t
    out = lunapub_until("luna://com.webos.appInstallService/dev/install",
                        {"id": appid, "ipkUrl": _staged_ipk_path(), "subscribe": True}, fin, timeout=600,
                        poll=lambda: app_version(appid) == ver)
    log("ipk dev/install", appid, ver, out.replace("\n", " ")[-600:])
    ok = app_version(appid) == ver or re.search(r'"state"\s*:\s*"installed"', out) is not None
    if ok:
        ipk_dismiss()
        status("IPK встановлено: %s %s" % (meta["title"], ver))
        return True, "встановлено %s %s (%s), дані застосунку збережені" % (meta["title"], ver, appid)
    m = re.search(r'"(?:errorText|reason)"\s*:\s*"([^"]*)"', out)
    reason = m.group(1) if m else out.strip()[-300:]
    hint = ""
    low = (reason + out).lower()
    if "extraction" in low:
        hint = " Телевізор не зміг розпакувати пакет: файл битий, не для цієї архітектури або замало місця."
    elif "developer" in low or "dev" in low and "mode" in low:
        hint = " Схоже, Developer Mode вимкнений: увімкни його у застосунку Developer Mode на телевізорі."
    status("IPK не встановився: %s" % reason[:120])
    return False, ("служба встановлення телевізора відмовила: %s.%s IPK лишився готовим до повторної спроби, "
                   "повна відповідь служби — у Activity/логі менеджера" % (reason, hint))


# ---------------------------------------------------------------- catalog, sizes, cache, backup-all, updates, install bridge
# One-tap catalog: official direct APK links only; an entry may name an official fallback
# mirror of the same release (VLC: artifacts DNS failed on the TV, download.videolan.org is
# VideoLAN's own mirror tree). Every URL path must end .apk (test_players_web audits this).
CATALOG = [
    {"id": "vlc", "title": "VLC", "pkg": "org.videolan.vlc", "kind": "player",
     "url": "https://artifacts.videolan.org/vlc-android/release/VLC-Android-3.7.2-armeabi-v7a.apk",
     "mirrors": ["https://download.videolan.org/pub/videolan/vlc-android/3.7.2/VLC-Android-3.7.2-armeabi-v7a.apk"],
     "note": "офіційний плеєр VideoLAN, armeabi-v7a, 45,6 MB (перевірено 2026-12-18)"},
    {"id": "justplayer", "title": "Just Player", "pkg": "com.brouken.player", "kind": "player",
     "url": "https://github.com/moneytoo/Player/releases/download/v0.220/Just.Player.v0.220-legacy.apk",
     "note": "легкий плеєр, GitHub автора"},
    {"id": "mpv", "title": "mpv-android", "pkg": "is.xyz.mpv", "kind": "player",
     "url": "https://github.com/mpv-android/mpv-android/releases/download/2026-09-17/app-default-armeabi-v7a-release.apk",
     "note": "mpv, 32-bit, GitHub проєкту"},
    {"id": "aurora", "title": "Aurora Store", "pkg": "com.aurora.store", "kind": "store",
     "url": "https://f-droid.org/repo/com.aurora.store_77.apk",
     "note": "застосунки з серверів Google без акаунта (F-Droid збірка)"},
    {"id": "fdroid", "title": "F-Droid", "pkg": "org.fdroid.fdroid", "kind": "store",
     "url": "https://f-droid.org/F-Droid.apk",
     "note": "відкриті застосунки, офіційний APK"},
    {"id": "microg", "title": "microG Services", "pkg": "com.google.android.gms", "kind": "experiment",
     "url": "https://microg.org/fdroid/repo/com.google.android.gms-252432036.apk",
     "note": "експеримент: сервісом Google в ATL не стане"},
]

def catalog_state():
    have = {a["pkg"]: a for a in installed() if a.get("pkg")}
    out = []
    for c in CATALOG:
        a = have.get(c["pkg"])
        out.append(dict(c, installed=bool(a), ver=(a or {}).get("ver", ""), appid=(a or {}).get("id", "")))
    return out

def catalog_install(cid):
    for c in CATALOG:
        if c["id"] == cid:
            return from_url(c["url"], c.get("mirrors", ()), c["title"] + " APK")
    return False, "невідомий пункт каталогу"

def _tree_size(path):
    total = 0
    for root, dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total

def app_sizes(appid):
    """APK + data + cache sizes for the card (bytes). Cache = run/home/.cache + private cache dirs."""
    base = os.path.join(APPS, appid)
    def sz(p):
        try:
            return os.path.getsize(p)
        except OSError:
            return 0
    cache = 0
    for rel in (os.path.join("run", "home", ".cache"), os.path.join("run", "private", "home", ".cache"),
                os.path.join("run", "private", "data", "app.apk_")):
        cache += _tree_size(os.path.join(base, rel))
    data = _tree_size(os.path.join(base, "run"))
    return {"apk_mb": round(sz(os.path.join(base, "app.apk")) / 1048576.0, 1),
            "data_mb": round(data / 1048576.0, 1), "cache_mb": round(cache / 1048576.0, 1)}

def clear_cache(appid):
    """One-tap cache clear: removes cache dirs only, never data/databases/shared_prefs."""
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "невідомий застосунок"
    try:
        dev_stop(appid)
    except Exception:
        pass
    freed = 0
    for rel in (os.path.join("run", "home", ".cache"), os.path.join("run", "private", "home", ".cache")):
        p = os.path.join(APPS, appid, rel)
        freed += _tree_size(p)
        shutil.rmtree(p, ignore_errors=True)
        try:
            os.makedirs(p, exist_ok=True)
        except OSError:
            pass
    return True, "кеш очищено: %.1f MB" % (freed / 1048576.0)

def backup_all():
    """One archive with every app data backup (dev_backup per app) + manifest. Data only."""
    buf = io.BytesIO()
    done, failed = [], []
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for a in installed():
            data, msg = dev_backup(a["id"])
            if data is None:
                failed.append({"id": a["id"], "msg": msg})
                continue
            ti = tarfile.TarInfo("apps/%s.tar.gz" % a["id"]); ti.size = len(data); ti.mtime = int(time.time())
            tar.addfile(ti, io.BytesIO(data))
            done.append(a["id"])
        man = json.dumps({"date": time.strftime("%Y-%m-%dT%H:%M:%S"), "apps": done, "failed": failed}, indent=1).encode()
        ti = tarfile.TarInfo("manifest.json"); ti.size = len(man); ti.mtime = int(time.time())
        tar.addfile(ti, io.BytesIO(man))
    return buf.getvalue(), "бекап усіх: %d застосунків, %d помилок, %d байт" % (len(done), len(failed), len(buf.getvalue()))

def autobackup_due(now=None):
    """Scheduled auto-backup runs only while the manager process is alive (TV sleep/background
    limits apply). Returns True when the configured interval passed since run/autobackup.stamp."""
    mode = read_general().get("autobackup", "off")
    if mode not in ("daily", "weekly"):
        return False
    interval = 86400 if mode == "daily" else 604800
    try:
        last = float(open(os.path.join(RUN, "autobackup.stamp")).read().strip())
    except (OSError, ValueError):
        last = 0
    return (now or time.time()) - last >= interval

def autobackup_run():
    """Write backup-all archive to the USB app-data drive if present, else manager run/backups.
    Keeps newest 3. Honest limit: only while manager alive; no wake from TV sleep."""
    if not autobackup_due():
        return False, "автобекап не настав або вимкнений"
    data, msg = backup_all()
    dest_dir = None
    try:
        drive = atl_usb_drive()
        if drive:
            dest_dir = os.path.join(drive, "atl-backups")
    except Exception:
        pass
    if not dest_dir:
        dest_dir = os.path.join(RUN, "backups")
    os.makedirs(dest_dir, exist_ok=True)
    name = "atl-backup-all-%s.tar.gz" % time.strftime("%Y%m%d-%H%M%S")
    with open(os.path.join(dest_dir, name), "wb") as f:
        f.write(data)
    olds = sorted([f for f in os.listdir(dest_dir) if f.startswith("atl-backup-all-")], reverse=True)[3:]
    for f in olds:
        try:
            os.remove(os.path.join(dest_dir, f))
        except OSError:
            pass
    try:
        _publish(os.path.join(RUN, "autobackup.stamp"), str(int(time.time())), 0o600)
    except OSError:
        pass
    return True, "%s -> %s" % (msg, os.path.join(dest_dir, name))

def _ver_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))[:4]) or (0,)

def update_check():
    """Manager-side update check for catalog-known apps: compare installed version with catalog
    version hint parsed from the official URL. Unknown sources are reported as unknown."""
    out = []
    for c in catalog_state():
        if not c["installed"]:
            continue
        m = re.search(r"(\d+\.\d+(?:\.\d+)?)", c["url"])
        latest = m.group(1) if m else ""
        out.append({"id": c["id"], "title": c["title"], "pkg": c["pkg"], "installed_ver": c["ver"],
                    "latest_ver": latest,
                    "update": bool(latest and _ver_tuple(latest) > _ver_tuple(c["ver"]))})
    return out


# HD AlfaBox fresh-version check from a third-party mirror (owner request 2026-12-18).
# NOT an official source: the page only shows the version; downloading/installing happens
# solely after the user confirms on the page, and only if a direct .apk link is on the page.
ALFABOX_PAGE = "https://android-igry.ru/69329-hd-alfabox.html"
ALFABOX_PKG = "com.hd.videoboxalfa"
_alfabox_cache = {"t": 0, "data": None}

def parse_alfabox_page(html):
    """(version, apk_url_or_None) from the mirror page HTML."""
    m = re.search(r"HD\s*AlfaBox\s+(\d+\.\d+(?:\.\d+)?)", html or "")
    ver = m.group(1) if m else ""
    apk = None
    for href in re.findall(r'href=["\']([^"\']+\.apk(?:\?[^"\']*)?)["\']', html or "", re.I):
        u = urllib.parse.urljoin(ALFABOX_PAGE, href)
        if "alfabox" in u.lower() or "hd" in u.lower():
            apk = u
            break
    return ver, apk

def alfabox_state(force=False):
    now = time.time()
    if not force and _alfabox_cache["data"] and now - _alfabox_cache["t"] < 6 * 3600:
        return _alfabox_cache["data"]
    inst = next((a for a in installed() if a.get("pkg") == ALFABOX_PKG), None)
    inst_ver = ""
    if inst:
        try:
            inst_ver = apkinfo.info(os.path.join(APPS, inst["id"], "app.apk")).get("version_name") or ""
        except Exception:
            inst_ver = ""
    data = {"page": ALFABOX_PAGE, "latest": "", "apk_url": None, "installed": bool(inst),
            "installed_ver": inst_ver, "update": False,
            "note": "стороннє дзеркало, не офіційне джерело"}
    try:
        req = urllib.request.Request(ALFABOX_PAGE, headers={"User-Agent": "webosatl-nr/1"})
        with urllib.request.urlopen(req, timeout=20) as r:
            html = r.read(2 << 20).decode("utf-8", "replace")
        ver, apk = parse_alfabox_page(html)
        data["latest"], data["apk_url"] = ver, apk
        data["update"] = bool(ver and inst_ver and _ver_tuple(ver) > _ver_tuple(inst_ver))
    except Exception as e:
        data["error"] = str(e)[:120]
    _alfabox_cache.update(t=now, data=data)
    return data

def alfabox_install(confirm):
    """Download+install the mirror APK over the existing app. Confirmation is mandatory:
    the page asks first (mirror warning), the endpoint refuses without confirm=true."""
    if confirm is not True:
        return False, "потрібне підтвердження: це стороннє дзеркало, не офіційне джерело"
    st = alfabox_state(force=True)
    if not st.get("apk_url"):
        return False, ("прямого посилання на APK на сторінці дзеркала немає — відкрий сторінку "
                       "і скачай вручну: " + ALFABOX_PAGE)
    status("качаю HD AlfaBox %s з дзеркала (підтверджено)" % st.get("latest", ""))
    return from_url(st["apk_url"])

def update_install(cid):
    """Install catalog update over the existing app; manager install preserves run/ data."""
    return catalog_install(cid)


# ---------------------------------------------------------------- self-update + send log
# Owner request 2026-12-18: "update right on the TV, one tap" and "logs sent to Muse right away".
# Self-update: the newest GitHub release of Sideb0t/WebOS-ATL (releases are prereleases, so the
# list endpoint, not /latest) carries the manager IPK + a sha256 digest. The manager downloads it,
# verifies size+digest+package id+version, then installs itself through the same
# appInstallService/dev/install route it already uses for wrappers and user IPKs (Developer Mode
# must be on). Limits, honestly: the check/download need the repo+releases readable without a
# token (public); a private repo answers 404 and the page says so. During the install webOS may
# kill/restart this manager process - the install itself is done by the TV service, and the page
# reconnects to the new version. Nothing downloads or installs without the owner's tap+confirm.
SELF_REPO = "Sideb0t/WebOS-ATL"
SELF_API = "https://api.github.com/repos/%s/releases?per_page=5" % SELF_REPO
_selfupd_cache = {"t": 0, "data": None, "checking": False}

def manager_version():
    try:
        return json.load(open(os.path.join(D, "appinfo.json"))).get("version", "") or ""
    except (OSError, ValueError):
        return ""

def parse_github_releases(data, current):
    """Newest release with a manager IPK asset -> state dict (pure, testable)."""
    for rel in data or []:
        if rel.get("draft"):
            continue
        ver = str(rel.get("tag_name", "")).lstrip("v")
        for a in rel.get("assets") or []:
            name = a.get("name", "")
            if name.endswith(".ipk") and "webosatl" in name:
                digest = str(a.get("digest", ""))
                return {"current": current, "latest": ver,
                        "update": bool(ver and _ver_tuple(ver) > _ver_tuple(current)),
                        "url": a.get("browser_download_url", ""), "size": a.get("size", 0),
                        "sha256": digest[7:] if digest.startswith("sha256:") else "",
                        "name": name, "page": rel.get("html_url", "")}
    return {"current": current, "latest": "", "update": False, "error": "у релізах немає IPK"}

def self_update_state(force=False):
    now = time.time()
    if not force and _selfupd_cache["data"] and now - _selfupd_cache["t"] < 6 * 3600:
        return _selfupd_cache["data"]
    if not force and not _selfupd_cache["data"]:
        # first check runs in a thread so the page never waits on GitHub
        if not _selfupd_cache["checking"]:
            _selfupd_cache["checking"] = True
            threading.Thread(target=lambda: self_update_state(force=True), daemon=True).start()
        return {"current": manager_version(), "latest": "", "update": False, "checking": True}
    data = {"current": manager_version(), "latest": "", "update": False}
    try:
        req = urllib.request.Request(SELF_API, headers={"User-Agent": "webosatl-nr/1",
                                                         "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = parse_github_releases(json.loads(r.read(2 << 20).decode("utf-8", "replace")),
                                         manager_version())
    except urllib.error.HTTPError as e:
        data["error"] = ("GitHub відповів %d: репозиторій/релізи зараз не публічні, "
                         "перевірка без токена неможлива" % e.code) if e.code in (403, 404) else "GitHub HTTP %d" % e.code
    except Exception as e:
        data["error"] = "немає зв'язку з GitHub: %s" % str(e)[:100]
    _selfupd_cache.update(t=now, data=data, checking=False)
    try:  # the TV window (nrui) shows the update banner from this file; OK on the remote writes
        # run/selfupdate-install.req and tv_update_loop below runs the same install as the page
        _publish(os.path.join(RUN, "selfupdate.txt"),
                 "update\t%s\t%s\t%d\n" % (data["latest"], data["current"], data.get("size") or 0)
                 if data.get("update") else "none\t%s\t%s\n" % (data.get("latest") or "", data["current"]))
    except OSError:
        pass
    if data.get("update"):
        status("Доступне оновлення ATL WebOS %s (у тебе %s): натисни OK на пульті на екрані телевізора або «Оновити» на сторінці менеджера"
               % (data["latest"], data["current"]))
        # Owner consent = relay/own-remote enabled: update itself in the
        # background, no popup, relay/dark preserved (ipk_install arms the
        # autostart activity first). Once per version, so a failed install
        # does not loop; the banner stays for a manual retry.
        try:
            relay_on = relay_state().get("enabled") or own_remote_state().get("enabled")
        except Exception:
            relay_on = False
        tried = os.path.join(RUN, "autoupdate-tried")
        already = ""
        try: already = open(tried).read().strip()
        except OSError: pass
        if relay_on and already != data["latest"]:
            try: _publish(tried, data["latest"])
            except OSError: pass
            log("auto-update: relay on, installing", data["latest"], "in background, no popup")
            status("оновлююся сам у фоні до %s, без вікон: доступ і темний режим збережуться" % data["latest"])
            threading.Thread(target=lambda: work(self_update_install, True), daemon=True).start()
    return data

def tv_update_loop():
    """Remote OK on the TV update banner: nrui writes run/selfupdate-install.req."""
    req = os.path.join(RUN, "selfupdate-install.req")
    while True:
        time.sleep(1)
        if not os.path.exists(req):
            continue
        try:
            os.remove(req)
        except OSError:
            continue
        status("оновлення з пульта: починаю, прогрес буде на екрані телевізора")
        ok, msg = work(self_update_install, True)
        status(("оновлення: " if ok else "оновлення не вдалося: ") + str(msg)[:220])

def self_update_install(confirm):
    """One tap: download the release IPK, verify, install over ourselves via dev/install."""
    if confirm is not True:
        return False, "потрібне підтвердження оновлення"
    st = self_update_state(force=True)
    if not st.get("update") or not st.get("url"):
        return False, st.get("error") or "оновлення немає: у тебе %s, остання %s" % (st.get("current"), st.get("latest") or "?")
    os.makedirs(WORK, exist_ok=True)
    tmp = os.path.join(WORK, "self-update.ipk")
    status("качаю оновлення ATL WebOS %s (%.0f MB)" % (st["latest"], (st.get("size") or 0) / 1048576.0))
    try:
        n, digest = _download_file(st["url"], tmp, MAX_IPK, "оновлення ATL WebOS " + st["latest"],
                                   expect_size=st.get("size") or 0)
    except ValueError as e:
        return False, str(e)
    if st.get("size") and n != st["size"]:
        return False, "розмір не збігається (%d != %d), встановлення скасовано" % (n, st["size"])
    if st.get("sha256") and digest != st["sha256"]:
        return False, "sha256 не збігається з релізом GitHub, встановлення скасовано"
    try:
        info = ipk_info(tmp)
    except ValueError as e:
        return False, str(e)
    if info["id"] != MANAGER_ID or _ver_tuple(info["version"]) <= _ver_tuple(manager_version()):
        return False, "це не оновлення менеджера (%s %s), встановлення скасовано" % (info["id"], info["version"])
    ok, msg = _stage_ipk(tmp, "GitHub release " + SELF_REPO + " v" + st["latest"])
    try:
        os.remove(tmp)
    except OSError:
        pass
    if not ok:
        return False, msg
    status("встановлюю оновлення ATL WebOS %s: менеджер може перезапуститися, сторінка повернеться сама" % st["latest"])
    return ipk_install(staged_ipk()["sha256"])

# ---------------------------------------------------------------- signed hot update (291)
# Owner request 2027-01-02 (Pachat seq 543): Ed25519-signed fail-closed hot update of the
# manager Python/UI files, so a small fix ships without a 100 MB IPK. The manifest is signed with
# the private key kept OUTSIDE the repo; only the 32-byte public key is embedded in hotupdate.py.
# Check shows version+notes on the page; nothing is applied without the owner's explicit confirm.
HOTUPD_DIR = os.path.join(D, "bin")
_hotupd_cache = {"t": 0, "state": None, "checking": False}

def hotupdate_check():
    """Check the signed hot-update manifest (fail-closed); never raises."""
    try:
        st = hotupdate.check(manager_dir=HOTUPD_DIR, run_dir=RUN)
    except Exception as e:
        st = {"ok": False, "update": False, "current": hotupdate.current_version(HOTUPD_DIR, RUN),
              "latest": "", "error": "помилка перевірки: %s" % str(e)[:140]}
    _hotupd_cache.update(t=time.time(), state=st, checking=False)
    if st.get("update"):
        status("гаряче оновлення менеджера %s доступне (у тебе %s): відкрий сторінку і підтвердь встановлення"
               % (st.get("latest"), st.get("current")))
    return st

def hotupdate_state(force=False):
    """Cached check result for the page; first call starts a background check so /api/state
    never waits on the network (same pattern as self_update_state)."""
    if not force and _hotupd_cache["state"] is not None:
        return _hotupd_cache["state"]
    if not force:
        if not _hotupd_cache["checking"]:
            _hotupd_cache["checking"] = True
            threading.Thread(target=hotupdate_check, daemon=True).start()
        return {"ok": True, "update": False, "current": hotupdate.current_version(HOTUPD_DIR, RUN),
                "latest": "", "checking": True}
    return hotupdate_check()

def hotupdate_apply(confirm, expected_version=""):
    """Owner-confirmed apply: re-verifies the signed manifest, stages, py_compiles, backs up and
    swaps atomically; a pending healthcheck marker is written for the next start."""
    if confirm is not True:
        return False, "потрібне підтвердження оновлення"
    try:
        res = hotupdate.apply(manager_dir=HOTUPD_DIR, run_dir=RUN,
                              expected_version=str(expected_version or "") or None)
    except hotupdate.HotUpdateError as e:
        log("hotupdate rejected:", str(e)[:200])
        return False, str(e)[:300]
    except Exception as e:
        log("hotupdate apply failed", repr(e)[:200])
        return False, "гаряче оновлення не вдалося: %s" % str(e)[:160]
    _hotupd_cache.update(t=0, state=None, checking=False)
    status("гаряче оновлення %s застосовано: перезапусти ATL WebOS, щоб новий код запрацював" % res.get("version"))
    return True, json.dumps(res, ensure_ascii=False)

# Send log: a redacted crash log Muse can read. There is no token on the TV (embedding one would
# hand it to anyone with the IPK), so a GitHub issue/gist cannot be created silently from here.
# One tap therefore tries anonymous, expiring uploads first (dpaste 7 days, envs.sh ~14 days,
# litterbox 72 h) and always also returns a prefilled GitHub issue link: one tap on the phone +
# Submit there, and the issue is readable in the repo. The log is redacted (report.redact) before
# anything leaves the TV, capped, and nothing is sent without the tap - except the explicit auto
# toggle below, default OFF, which the owner must turn on in General settings.
# 290: the send no longer hangs on a stalled host: each attempt times out in LOG_TIMEOUT s (was
# 30), each host is tried at most LOG_ATTEMPTS times within LOG_PART_DEADLINE, the parts are
# uploaded in parallel and the ntfy index record is published before the uploads start (see
# send_log). On 2027-01-02 (log #151) dpaste closed connections without replying and litterbox
# timed out, all four parts failed and the index only arrived with urls: [].
LOG_UPLOADERS = ("dpaste", "envs.sh", "litterbox")
LOG_TIMEOUT = 10        # seconds per upload attempt
LOG_ATTEMPTS = 2        # bounded retry: each host at most twice per part
LOG_PART_DEADLINE = 28  # seconds for one part over all hosts and attempts
LOG_PARALLEL = 3        # parts uploaded at the same time

def _multipart(fields, filename, data, field="fileToUpload"):
    boundary = "atl" + secrets.token_hex(12)
    out = io.BytesIO()
    for k, v in fields.items():
        out.write(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                   % (boundary, k, v)).encode())
    out.write(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
               "Content-Type: text/plain\r\n\r\n" % (boundary, field, filename)).encode())
    out.write(data)
    out.write(("\r\n--%s--\r\n" % boundary).encode())
    return out.getvalue(), "multipart/form-data; boundary=" + boundary

def _upload_one(svc, text, filename, timeout=LOG_TIMEOUT):
    """Upload to one anonymous host. Returns (url, None) or (None, short error)."""
    data = text.encode("utf-8", "replace")
    if svc == "litterbox":
        body, ctype = _multipart({"reqtype": "fileupload", "time": "72h"}, filename, data)
        req = urllib.request.Request("https://litterbox.catbox.moe/resources/internals/api.php",
                                     data=body, headers={"User-Agent": "webosatl-nr/1",
                                                         "Content-Type": ctype})
    elif svc == "envs.sh":
        body, ctype = _multipart({}, filename, data, field="file")
        req = urllib.request.Request("https://envs.sh", data=body,
                                     headers={"User-Agent": "webosatl-nr/1", "Content-Type": ctype})
    elif svc == "dpaste":
        body = urllib.parse.urlencode({"content": text, "syntax": "text",
                                       "expiry_days": "7"}).encode()
        req = urllib.request.Request("https://dpaste.com/api/v2/", data=body,
                                     headers={"User-Agent": "webosatl-nr/1"})
    else:
        return None, "невідомий сервіс"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            got = r.read(4096).decode("utf-8", "replace").strip()
    except Exception as e:
        return None, str(e)[:80]
    m = re.search(r"https://\S+", got)
    if not m:
        return None, "порожня відповідь"
    return m.group(0).rstrip(").,"), None

def _upload_log_text(text, filename, order=None):
    """Try the anonymous expiring uploaders; return (url, service) or (None, all errors).
    A host that stalls costs at most LOG_TIMEOUT per attempt and the part at most LOG_PART_DEADLINE."""
    errors = []
    hosts = tuple(order or LOG_UPLOADERS)
    end = time.time() + LOG_PART_DEADLINE
    for attempt in range(LOG_ATTEMPTS):
        for svc in hosts:
            left = end - time.time()
            if left < 1:
                break
            try:
                url, err = _upload_one(svc, text, filename, min(LOG_TIMEOUT, left))
            except Exception as e:
                url, err = None, str(e)[:80]
            if url:
                return url, svc
            msg = "%s: %s" % (svc, err)
            if msg not in errors:
                errors.append(msg)
        if time.time() >= end - 1:
            break
    return None, "; ".join(errors) or "час вичерпано"

def _next_log_number():
    """Simple persistent 1,2,3... sequence for GitHub issue titles (ATL code stays in body)."""
    path=os.path.join(RUN,"logsend-counter.json")
    try: n=int(json.load(open(path)).get("next",1))
    except Exception: n=1
    if n<1: n=1
    try:
        os.makedirs(RUN,exist_ok=True)
        _publish(path,json.dumps({"next":n+1}),0o600)
    except OSError:
        pass
    return n

def log_issue_url(code, title, text, url=None, number=None, urls=None):
    """Prefilled GitHub issue: title is the log number only, code in body; all
    full-log part links are in the body. No truncated log excerpt is put in the body."""
    links=list(urls or ([url] if url else []))
    part_lines=["Частина %d/%d: %s"%(i+1,len(links),u) for i,u in enumerate(links)] or ["(автозавантаження не вдалося)"]
    body=("Лог №%s\nКод логу: %s\nЗастосунок: %s\nМенеджер: %s\n"
          "Увага: репозиторій публічний, лог очищено від секретів.\n"
          "Повний лог без обрізання, частин: %d, байтів: %d\n%s"
          %(number if number is not None else "?",code,title,manager_version(),len(links),
            len(text.encode("utf-8","replace")),"\n".join(part_lines)))
    issue_title=str(number) if number is not None else code
    return ("https://github.com/%s/issues/new?title=%s&body=%s"
            %(SELF_REPO,urllib.parse.quote(issue_title),urllib.parse.quote(body)))

def _full_log_file(path,label):
    try:
        data=open(path,"rb").read()
    except OSError as e:
        return "\n== %s ==\n(missing/unreadable: %s)\n"%(label,e)
    return "\n== %s (%d bytes, complete) ==\n%s\n"%(label,len(data),data.decode("utf-8","replace").replace("\x00",""))

def _complete_app_log(a):
    rundir=os.path.join(APPS,a["id"],"run")
    parts=[report.crash_log(a["title"],a["id"],rundir,tail=10**9)]
    found=[]
    for root,dirs,files in os.walk(rundir):
        dirs.sort()
        for name in sorted(files):
            if ".log" in name or name.endswith(".txt"):
                found.append(os.path.join(root,name))
    parts.append("\n== Complete log files for %s: %d ==\n"%(a["title"],len(found)))
    for path in found:
        parts.append(_full_log_file(path,os.path.relpath(path,rundir)))
    if not found:
        parts.append("(no log files)\n")
    return "".join(parts)

def build_send_log(appid):
    """(title, complete redacted text). No tails, filters or size truncation: every
    log file of the selected app (or all apps), plus the complete manager log."""
    if appid and appid.startswith(PREFIX) and "/" not in appid and os.path.isdir(os.path.join(APPS,appid)):
        apps=[a for a in installed() if a["id"]==appid] or [{"id":appid,"title":appid}]
        title=apps[0]["title"]
    else:
        apps=installed(); title="всі застосунки"
    parts=["ATL WebOS complete log","Scope: %s"%title,"Manager: %s"%manager_version(),
           "Made: %s"%time.strftime("%Y-%m-%d %H:%M:%S"),"Apps: %d"%len(apps),""]
    for a in apps:
        parts.append("\n"+"="*80+"\nAPP: %s (%s)\n"%(a["title"],a["id"]))
        parts.append(_complete_app_log(a))
    parts.append("\n"+"="*80+"\nMANAGER\n")
    parts.append(_full_log_file(LOG,"nrmgr.log"))
    parts.append(_full_log_file(os.path.join(RUN,"launch-bridge.log"),"launch-bridge.log"))
    text,_n=report.redact("".join(parts))
    return title,text

def _split_log_parts(text,limit=240000):
    """Split on line boundaries; joining parts restores the complete text."""
    if len(text.encode("utf-8","replace"))<=limit:
        return [text]
    parts=[]; cur=[]; size=0
    for line in text.splitlines(True):
        n=len(line.encode("utf-8","replace"))
        if cur and size+n>limit:
            parts.append("".join(cur)); cur=[]; size=0
        if n>limit:
            for i in range(0,len(line),limit//2):
                chunk=line[i:i+limit//2]
                if cur: parts.append("".join(cur)); cur=[]; size=0
                parts.append(chunk)
        else:
            cur.append(line); size+=n
    if cur: parts.append("".join(cur))
    return parts or [""]


# Relay/log rendezvous transport: ntfy.sh is unreachable from the assistant VM
# (proxy 403) and POST publish times out there; these public ntfy instances
# answered GET publish + poll from the VM (tested 2026-12-19) and are plain
# HTTPS for the TV. Publish via GET /<topic>/publish?message=..., poll all.
NTFY_BASES=("https://ntfy.adminforge.de","https://ntfy.hostux.net","https://ntfy.envs.net")
def _ntfy_post(base,topic,msg):
    u=base+"/"+topic+"/publish?message="+urllib.parse.quote(msg)
    with urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"webosatl-nr/1"}),timeout=12) as r: r.read(256)

def _ntfy_publish_all(items):
    """items: [(topic, message)]. Every (base, topic) pair is one request in one pool, so a stalled
    mirror or a dead topic costs at most one 12 s timeout for the whole call, not one per request.
    Returns {topic: number of mirrors that accepted it}."""
    jobs=[(base,topic,msg) for topic,msg in items for base in NTFY_BASES]
    ok={}; errs=[]
    def one(job):
        base,topic,msg=job
        try:
            _ntfy_post(base,topic,msg); return topic,None
        except Exception as e: return topic,base+": "+repr(e)[:80]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1,min(12,len(jobs)))) as ex:
        for topic,err in ex.map(one,jobs):
            if err: errs.append(err)
            else: ok[topic]=ok.get(topic,0)+1
    if errs: log("ntfy publish partial",len(jobs)-len(errs),"/",len(jobs),"; ".join(errs)[:300])
    return ok

def _ntfy_publish(topic,msg):
    """Publish one message to the topic on every NTFY_BASES at once; returns how many took it."""
    return _ntfy_publish_all([(topic,msg)]).get(topic,0)
def _ntfy_poll(topic,since="all"):
    msgs=[]; errs=[]
    for base in NTFY_BASES:
        try:
            u="%s/%s/json?poll=1&since=%s"%(base,topic,since)
            with urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"webosatl-nr/1"}),timeout=15) as r:
                for line in r.read(262144).decode("utf-8","replace").splitlines():
                    try:
                        m=json.loads(line).get("message")
                        if m: msgs.append(m)
                    except Exception: pass
        except Exception as e: errs.append(base+": "+repr(e)[:80])
    if len(errs)==len(NTFY_BASES): raise OSError("ntfy poll failed all: "+"; ".join(errs)[:300])
    return msgs

def _log_index_topic(number,code):
    return "atl-webos-log-%s-%s"%(number,code.replace("ATL-","").lower())

# ONE fixed topic every log send announces itself on (initial «uploading» + final «done»/«partial»/
# «failed»). The log number jumps (other assistants and the fork's own sends share the counter), so
# finding the newest log by scanning atl-webos-log-<number> meant hundreds of requests and the public
# ntfy mirrors answered HTTP 429 Too Many Requests (2027-01-02). Reading this one topic with
# poll=1&since=all gives the recent logs in a single request. Only the compact index record goes
# here: number, code, app, manager version, status, parts, part URLs, short errors, ts - no log text.
LOG_INDEX_TOPIC = "atl-webos-logs-index"

def _log_index_fields(rec):
    urls=rec.get("urls") or []
    return {"number":rec["number"],"code":rec["code"],"app":rec["app"],
            "manager_version":rec.get("manager_version") or manager_version(),
            "status":rec.get("status") or "done",
            "parts":rec["parts"],"uploaded_parts":rec.get("uploaded_parts",len(urls)),
            "urls":urls,"errors":rec.get("errors") or []}

def _publish_log_index(rec):
    """Find-by-number rendezvous: parts live on anonymous hosts (random URLs, only on
    the TV + in the prefilled issue, so an unsubmitted issue leaves GitHub empty and the
    number finds nothing - log No3 ATL-584E62). Publish code+part links to a deterministic
    ntfy topic derived from number+code; assistant reads <base>/<topic>/json?poll=1 on NTFY_BASES.
    Published twice per send (status uploading at the start, done/partial/failed at the end) and on
    one fixed discovery topic LOG_INDEX_TOPIC. Best-effort, links only (log itself already redacted
    + public by the tap)."""
    topic=_log_index_topic(rec["number"],rec["code"])
    rec["index_topic"]=topic
    rec["index_url"]=NTFY_BASES[0]+"/atl-webos-log-%s/json?poll=1"%rec["number"]
    rec["discovery_topic"]=LOG_INDEX_TOPIC
    try:
        fields=_log_index_fields(rec)
        body=json.dumps(dict(fields,issue_url=rec["issue_url"]),ensure_ascii=False)
        # the discovery record stays compact (no percent-encoded issue_url) and carries ts so several
        # logs on the one topic can be told apart and sorted
        disc=json.dumps(dict(fields,ts=int(rec.get("ts") or time.time())),ensure_ascii=False)
        # Number-only rendezvous too: Vitalii sends just «13» in chat, so Muse must
        # find the index from the number alone (log is already redacted and public
        # by his tap; links only here). Also code-only for older instructions.
        ok=_ntfy_publish_all([(topic,body),
                              ("atl-webos-log-%s"%rec["number"],body),
                              ("atl-webos-log-"+rec["code"].replace("ATL-","").lower(),body),
                              (LOG_INDEX_TOPIC,disc)])
        if not ok.get(topic): raise OSError("ntfy index publish failed all bases")
        rec["indexed"]=True
        rec["discovery_published"]=bool(ok.get(LOG_INDEX_TOPIC))
    except Exception as e:
        rec["indexed"]=False; rec["index_error"]=str(e)[:80]
    return rec

def _save_log_history(rec):
    path=os.path.join(RUN,"logsend-history.json")
    try: hist=json.load(open(path))
    except Exception: hist=[]
    if not isinstance(hist,list): hist=[]
    hist=[h for h in hist if h.get("code")!=rec["code"]]+[rec]
    try:
        os.makedirs(RUN,exist_ok=True)
        _publish(path,json.dumps(hist[-20:]),0o600)
        _publish(os.path.join(RUN,"logsend-last.json"),json.dumps(rec),0o600)
    except OSError:
        pass

def log_history():
    try: hist=json.load(open(os.path.join(RUN,"logsend-history.json")))
    except Exception: return []
    return hist if isinstance(hist,list) else []


def _short_log_errors(errors,limit=320):
    """the errors as they go into the index record and the page message: short and bounded (the ntfy
    message is capped at 4 KB, so a long error per part cannot be sent whole)."""
    out=[]
    for e in errors:
        e=str(e)[:110]
        if len(", ".join(out+[e]))>limit:
            break
        out.append(e)
    if len(out)<len(errors):
        out.append("+ ще %d"%(len(errors)-len(out)))
    return out

def send_log(appid):
    """One tap «Надіслати лог»: complete log in anonymous parts (parallel, bounded time) + numbered issue.
    The index record goes out before the upload starts (status uploading), so the number and code are
    findable while the parts are still going or if every host fails; the final record is done, partial
    or failed with the part links and a short error list."""
    title,text=build_send_log(appid)
    number=_next_log_number()
    code="ATL-"+secrets.token_hex(3).upper()
    text="Лог №%d\nКод логу: %s\n%s"%(number,code,text)
    chunks=_split_log_parts(text)
    rec={"number":number,"code":code,"url":None,"urls":[],"parts":len(chunks),"uploaded_parts":0,
         "issue_url":log_issue_url(code,title,text,number=number,urls=[]),"app":title,
         "manager_version":manager_version(),"bytes":len(text.encode("utf-8","replace")),
         "ts":int(time.time()),"status":"uploading","errors":[]}
    status("надсилаю лог №%d: частин %d…"%(number,len(chunks)))
    _publish_log_index(rec)
    urls=[None]*len(chunks); errors=[None]*len(chunks)
    def one(i):
        part=("Лог №%d, код %s, частина %d/%d\n%s"%(number,code,i+1,len(chunks),chunks[i]))
        return _upload_log_text(part,"atl-log-%d-%s-part%02d.txt"%(number,code,i+1))
    workers=max(1,min(LOG_PARALLEL,len(chunks)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs={ex.submit(one,i):i for i in range(len(chunks))}
        for fut in concurrent.futures.as_completed(futs):
            i=futs[fut]
            try: url,svc_or_err=fut.result()
            except Exception as e: url,svc_or_err=None,str(e)[:120]
            if url:
                urls[i]=url
                status("лог №%d: надіслано частину %d з %d…"%(number,i+1,len(chunks)))
            else:
                errors[i]="частина %d: %s"%(i+1,svc_or_err)
    urls=[u for u in urls if u]; errors=[e for e in errors if e]
    rec["urls"]=urls; rec["url"]=urls[0] if urls else None; rec["uploaded_parts"]=len(urls)
    rec["issue_url"]=log_issue_url(code,title,text,urls[0] if urls else None,number=number,urls=urls)
    rec["errors"]=_short_log_errors(errors)
    rec["status"]=("done" if len(urls)==len(chunks) else ("partial" if urls else "failed"))
    _publish_log_index(rec)
    _save_log_history(rec)
    if rec["status"]=="done":
        status("лог №%d надіслано: код %s, частин %d"%(number,code,len(chunks)))
        return True,json.dumps(dict(rec,msg="Лог №%d готовий повністю, частин: %d. Код: %s. "
            "Автоматично, без Submit і без входу в GitHub. Номер+код знаходять лог самі."
            %(number,len(chunks),code)),ensure_ascii=False)
    if rec["status"]=="partial":
        status("лог №%d: завантажено %d/%d частин, код %s"%(number,len(urls),len(chunks),code))
    else:
        status("лог №%d не завантажено (0/%d частин): %s, код %s"
               %(number,len(chunks),(errors[0][:70] if errors else "сервіси не відповіли"),code))
    return True,json.dumps(dict(rec,msg="Лог №%d: завантажено %d/%d частин (%s). Код: %s — "
        "автоматично, без Submit; номер+код знаходять лог самі."
        %(number,len(urls),len(chunks),"; ".join(errors),code)),ensure_ascii=False)

def _sendlog_done_line(ok,msg):
    """the last line on the TV after «Надіслати лог»: the number and whether the parts really arrived"""
    try: r=json.loads(msg)
    except Exception: r=None
    if not ok or not isinstance(r,dict) or not r.get("number"):
        return "лог не надіслано, спробуй кнопкою на сторінці менеджера"
    number=r["number"]; code=r.get("code") or ""; parts=int(r.get("parts") or 0)
    up=r.get("uploaded_parts"); up=len(r.get("urls") or []) if up is None else int(up)
    st=r.get("status") or ("done" if up==parts else "failed")
    if st=="done" or up==parts: return "лог №%s надіслано"%number
    first=(r.get("errors") or [""])[0]
    if st=="failed" or not up:
        return "лог №%s не завантажено: 0/%d частин — %s"%(number,parts,first[:60] or "сервіси не відповіли")
    return "лог №%s: надіслано %d/%d частин, код %s"%(number,up,parts,code)

def tv_sendlog_loop():
    """«Надіслати лог» button on the TV screen: nrui writes run/sendlog.req.
    TV shows the log number only; code/links stay on the phone page/activity."""
    req=os.path.join(RUN,"sendlog.req")
    while True:
        time.sleep(1)
        if not os.path.exists(req): continue
        try: os.remove(req)
        except OSError: continue
        status("надсилаю лог з телевізора…")
        ok,msg=work(send_log,"all")
        status(_sendlog_done_line(ok,msg))

def _optin_path(): return os.path.join(RUN,"logsend-optin.json")
def autolog_state():
    try: st=json.load(open(_optin_path()))
    except Exception: st={}
    return {"asked":bool(st.get("asked")),"pending":st.get("pending") or "",
            "enabled":read_general().get("logsend","off")=="on",
            "last_version":st.get("last_version") or ""}
def _optin_save(st):
    try:
        os.makedirs(RUN,exist_ok=True); _publish(_optin_path(),json.dumps(st),0o600)
    except OSError: pass
def autolog_optin(accept):
    """One-time opt-in: asked once after first crash/update; answer remembered forever.
    Accept -> auto logs after crashes/updates, number only, no Submit/button."""
    st=autolog_state(); st["asked"]=True; st["pending"]=""
    _optin_save(st); set_general(logsend="on" if accept else "off")
    status("авто-лог увімкнено: після закриття кожного застосунку і оновлень сам, тільки номер" if accept else "авто-лог вимкнено")
    return True,("Авто-лог увімкнено. Після закриття кожного застосунку або оновлення лог піде сам, на екрані тільки номер." if accept else "Добре, авто-лог не надсилаю і більше не питаю.")
AUTO_LOGSEND_MAX_TRIES = 5      # after this many complete upload failures give up (no spam)
AUTO_LOGSEND_BACKOFF = 30       # first retry delay (s), doubles per failure, capped at 1 h

def _auto_log_upload_ok(ok, msg):
    """291: an auto-sent log counts as handled ONLY when every part really went out (status
    done). Partial (some parts uploaded), failed, or ok=False are NOT handled: they stay
    unmarked and retry cleanly with backoff so missing parts still get retried."""
    if ok is False or ok == 0:
        return False
    try:
        r = json.loads(msg)
    except Exception:
        return bool(ok)  # legacy sender returning (True, plain text)
    if not isinstance(r, dict):
        return bool(ok)
    st = r.get("status")
    if st == "done":
        return True
    if st in ("failed", "partial", "uploading"):
        return False
    up = r.get("uploaded_parts")
    if up is not None:
        try:
            return int(up) >= 1
        except (TypeError, ValueError):
            return False
    if r.get("urls"):
        return True
    return bool(ok)

def _auto_send(appid,why,sender):
    r=sender(appid); ok,msg=r if isinstance(r,tuple) else (True,""); number=""
    try: number=str(json.loads(msg).get("number") or "")
    except Exception: pass
    done=bool(_auto_log_upload_ok(ok,msg))
    if done and number: status(_sendlog_done_line(ok,msg)+" (%s)"%why)
    elif not done: log("auto logsend failed (%s), will retry with backoff"%why, str(msg)[:140])
    return 1 if done else 0


# ---- Muse control relay: secure outbound only, TV-OK consent, revocable, no unauthenticated ----
# TV polls a secret ntfy topic outbound (no inbound port). Enabling is the big
# «Підключити помічника» button on the TV screen itself: remote OK is physical consent,
# PIN is shown big on TV, nobody types it. A 256-bit pairing token is shown on the
# manager page for 10 minutes to copy to Muse. Every command must carry HMAC-SHA256(token, canonical json), fresh ts, unique
# nonce; anything else is dropped and audited. Revoke deletes/rotates the token at once.
# Whitelist only: log, launch, stop, screenshot, tap, key, install (catalog id or https .apk/.ipk).
import hmac as _hmac
def _relay_path(): return os.path.join(RUN,"claude-relay.json")
def relay_state():
    try: st=json.load(open(_relay_path()))
    except Exception: st={}
    fresh=bool(st.get("enabled") and st.get("token") and float(st.get("token_until") or 0)>time.time())
    return {"enabled":bool(st.get("enabled") and st.get("token")),"pin":st.get("pin") or "",
            "since":st.get("since") or 0,"last":st.get("last") or "",
            "token":st.get("token") if fresh else ""}
def _relay_save(st):
    os.makedirs(RUN,exist_ok=True); _publish(_relay_path(),json.dumps(st),0o600)
def relay_pin():
    st=relay_state()
    if not st["pin"]:
        st["pin"]="%06d"%(secrets.randbelow(900000)+100000); _relay_save(st)
    return st["pin"]
def _relay_publish_tv():
    st=relay_state()
    try:
        os.makedirs(RUN,exist_ok=True)
        _publish(os.path.join(RUN,"claude-relay.txt"),
                 ("on\t%s\n"%st["pin"]) if st["enabled"] else "off\t\n",0o644)
    except OSError as e: log("claude relay tv state not written",repr(e))
def relay_enable_tv():
    """Big «Підключити помічника» button + remote OK on the TV: consent by physical
    presence, PIN shown big on the TV, no typing anywhere. Pressing again revokes."""
    if relay_state()["enabled"]: return relay_revoke()
    pin="%06d"%(secrets.randbelow(900000)+100000); token=secrets.token_hex(32)
    _relay_save({"enabled":True,"token":token,"pin":pin,"since":int(time.time()),
                 "token_until":int(time.time())+600,"seen":[]})
    _relay_publish_tv()
    status("Помічника підключено. PIN помічника: %s. Токен помічника — на сторінці менеджера 10 хвилин, скопіюй його помічнику. OK на тій самій кнопці відключає."%pin)
    return True,json.dumps({"pin":pin,"token":token,
        "msg":"Помічника підключено. PIN %s великими цифрами на телевізорі. Скопіюй токен помічника один раз."%pin},ensure_ascii=False)
def relay_enable(pin=None):
    # Legacy endpoint name: PIN typing is gone; TV OK / big page button is consent.
    return relay_enable_tv()
def relay_revoke():
    _relay_save({"enabled":False,"token":"","pin":"","since":0,"seen":[]})
    _relay_publish_tv()
    status("керування помічником відкликано")
    return True,"Керування помічником відкликано, токен видалено."
def tv_screenoff_loop():
    """Big «Вимкнути екран» button on TV: panel dark, manager stays alive."""
    req=os.path.join(RUN,"screenoff.req")
    while True:
        time.sleep(0.5)
        if not os.path.exists(req): continue
        try: os.remove(req)
        except OSError: continue
        mode=""
        try: mode=open(os.path.join(RUN,"screenoff-mode.txt")).read().strip()
        except OSError: pass
        ok,msg=tv_remote("sleep_panel")
        log("tv screenoff button",ok,msg[:200]); status(msg)
def tv_claude_loop():
    """nrui big button writes run/claude-connect.req on remote OK/click."""
    req=os.path.join(RUN,"claude-connect.req"); _relay_publish_tv()
    while True:
        time.sleep(0.5)
        if not os.path.exists(req): continue
        try: os.remove(req)
        except OSError: continue
        ok,msg=relay_enable_tv(); log("claude tv button",ok,str(msg)[:120])
def _relay_topic(token,suffix=""):
    return "atl-relay-"+hashlib.sha256(token.encode()).hexdigest()[:40]+suffix
def _relay_canon(env):
    return json.dumps({k:env.get(k) for k in ("cmd","args","ts","nonce")},sort_keys=True,ensure_ascii=False).encode()
def relay_verify(env,token,seen,now=None):
    if not isinstance(env,dict) or env.get("cmd") not in ("log","launch","stop","screenshot","tap","key","install","status"):
        return False,"cmd not allowed"
    ts=env.get("ts"); nonce=str(env.get("nonce") or "")
    if not isinstance(ts,(int,float)) or abs((now or time.time())-ts)>300: return False,"stale ts"
    if not nonce or nonce in seen: return False,"nonce replay"
    sig=str(env.get("sig") or "")
    want=_hmac.new(token.encode(),_relay_canon(env),hashlib.sha256).hexdigest()
    if not _hmac.compare_digest(sig,want): return False,"bad hmac"
    return True,""
def _resolve_app(ref):
    ref=str(ref or "")
    if ref=="all": return ref
    for a in installed():
        if ref in (a["id"],a["title"],a.get("pkg") or ""): return a["id"]
    return ref
def relay_exec(env):
    cmd,args=env["cmd"],env.get("args") or {}
    if cmd=="status": return True,json.dumps({"version":manager_version(),"foreground":foreground_app(),"apps":[{"title":a["title"],"id":a["id"],"pkg":a.get("pkg") or ""} for a in installed()],"tv_apps":tv_apps()},ensure_ascii=False)
    if cmd=="log": return send_log(_resolve_app(args.get("id","all")))
    if cmd=="launch":
        if dark_mode() and not args.get("force"):
            return False,"Темний режим: застосунок не запускаю і екран не буджу. Спочатку «Увімкнути екран»."
        return dev_launch(_resolve_app(args.get("id","")))
    if cmd=="stop": return dev_stop(_resolve_app(args.get("id","")))
    if cmd=="tap":
        if dark_mode(): return tv_remote("wake_panel")
        return tv_remote("swipe" if "x2" in args else "tap",args)
    if cmd=="key":
        k=str(args.get("key",""))
        if dark_mode() and k not in ("wake_panel","power","wol"):
            ok_w,msg_w=tv_remote("wake_panel")
            ok_k,msg_k=tv_remote(k,args)
            if ok_w and not ok_k: return True,msg_w+" ("+msg_k+")"
            return ok_k,msg_k
        return tv_remote(k,args)
    if cmd=="screenshot":
        data,err=tv_screen()
        if not data: return False,err
        url,svc=_upload_log_text(base64.b64encode(data).decode(),"tv-screen.jpg.b64.txt")
        return bool(url),json.dumps({"screenshot_b64_url":url,"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()[:16],"ts":int(time.time()),"foreground":foreground_app()},ensure_ascii=False) if url else svc
    if cmd=="install":
        cid=str(args.get("catalog") or ""); url=str(args.get("url") or "")
        if cid: return catalog_install(cid)
        if url.startswith("https://") and (".apk" in url or ".ipk" in url):
            if ".ipk" in url:
                ok,msg=ipk_from_url(url)
                # Relay token = owner consent: own manager update from our release
                # installs itself, no confirm popup, relay/dark preserved.
                meta=staged_ipk() or {}
                if ok and meta.get("id")==MANAGER_ID and "github.com/Sideb0t/WebOS-ATL/releases/download/" in url:
                    return ipk_install(meta.get("sha256") or "")
                return ok,msg
            return _web_update_install(url,str(args.get("package") or ""))
        return False,"install: catalog id or https .apk/.ipk only"
    return False,"cmd not allowed"
OWN_REMOTE_LINK="https://sideb0t.github.io/WebOS-ATL/remote.html"
def _own_path(): return os.path.join(RUN,"own-remote.json")
def own_remote_state():
    try: st=json.load(open(_own_path()))
    except Exception: st={}
    return {"enabled":bool(st.get("enabled") and st.get("token")),"link":OWN_REMOTE_LINK}
def own_remote_set(password):
    password=str(password or "")
    if len(password)<6: return False,"Пароль мінімум 6 символів."
    token=hashlib.sha256(("atl-own-remote:"+password).encode()).hexdigest()
    os.makedirs(RUN,exist_ok=True)
    _publish(_own_path(),json.dumps({"enabled":True,"token":token,"seen":[]}),0o600)
    return True,"Власний пульт увімкнено. Посилання: "+OWN_REMOTE_LINK+" — відкрий звідусіль і введи свій пароль."
def own_remote_off():
    os.makedirs(RUN,exist_ok=True)
    _publish(_own_path(),json.dumps({"enabled":False,"token":"","seen":[]}),0o600)
    return True,"Власний пульт вимкнено."
def restore_after_update():
    """Update/restart preserves relay access + dark panel, auto-reconnect, no popup.
    Tokens live in run/ (app data, preserved by self-update); never rotate here."""
    try:
        _relay_publish_tv()
        st=relay_state(); own=own_remote_state()
        log("restore after update: relay",st["enabled"],"own remote",own["enabled"],"dark",dark_mode())
        if dark_mode():
            mode=open(os.path.join(RUN,"dark-mode.txt")).read().strip()
            _publish(os.path.join(RUN,"clock.req"),mode or "black",0o644)
    except Exception as e:
        log("restore after update failed",repr(e)[:200])
def relay_loop():
    since="all"
    while True:
        chans=[]
        try:
            st=json.load(open(_relay_path()))
            if st.get("enabled") and st.get("token"): chans.append((st["token"],st,_relay_save))
        except Exception: pass
        try:
            ost=json.load(open(_own_path()))
            if ost.get("enabled") and ost.get("token"):
                chans.append((ost["token"],ost,lambda v:_publish(_own_path(),json.dumps(v),0o600)))
        except Exception: pass
        if not chans:
            time.sleep(5); continue
        for token,st,save in chans:
            seen=list(st.get("seen") or [])
            try:
                lines=_ntfy_poll(_relay_topic(token),since)
                for line in lines:
                    try: env=json.loads(line or "{}")
                    except Exception: continue
                    ok,why=relay_verify(env,token,seen)
                    log("relay cmd",env.get("cmd"),"ok" if ok else "REJECTED "+why)
                    if not ok: continue
                    seen=(seen+[str(env["nonce"])])[-200:]; st["seen"]=seen; st["last"]=env["cmd"]; save(st)
                    def _run(env=env,token=token):
                        try: ok2,msg=relay_exec(env)
                        except Exception as e: ok2,msg=False,"помилка: %r"%e
                        resp={"nonce":env["nonce"],"ok":ok2,"msg":str(msg)[:3500],"ts":int(time.time())}
                        resp["sig"]=_hmac.new(token.encode(),json.dumps({k:resp[k] for k in ("nonce","ok","msg","ts")},sort_keys=True,ensure_ascii=False).encode(),hashlib.sha256).hexdigest()
                        if not _ntfy_publish(_relay_topic(token,"-r"),json.dumps(resp,ensure_ascii=False)):
                            log("relay reply publish failed all bases")
                    threading.Thread(target=_run,daemon=True).start()
            except Exception as e:
                log("relay poll failed",repr(e)[:160]); time.sleep(5)
        since=str(int(time.time()))
        time.sleep(3)


def auto_logsend_once(sender=send_log):
    """Auto log after crashes/updates. One-time opt-in: first event only asks (page banner),
    nothing sent. After accept: sends itself, TV/status shows number only, no Submit/button.
    291: a run/update is marked handled ONLY after the upload succeeded completely
    (status == "done", all parts uploaded). Partial or failed uploads stay unmarked and retry
    with exponential backoff (AUTO_LOGSEND_BACKOFF doubling, max 1 h) up to
    AUTO_LOGSEND_MAX_TRIES attempts."""
    st=autolog_state(); ver=manager_version()
    updated=bool(st["last_version"] and st["last_version"]!=ver)
    if st["last_version"]!=ver:
        st["last_version"]=ver; _optin_save(st)
    stamp_path = os.path.join(RUN, "logsend-auto.json")
    try:
        seen = json.load(open(stamp_path))
    except (OSError, ValueError):
        seen = {}
    retry_path = os.path.join(RUN, "logsend-auto-retry.json")
    try:
        retry = json.load(open(retry_path))
    except (OSError, ValueError):
        retry = {}
    if not isinstance(retry, dict):
        retry = {}
    now = time.time()
    sent = 0
    def attempt(rk, mark_key, mark_val, appid, why):
        nonlocal sent
        rs = retry.get(rk) if isinstance(retry.get(rk), dict) else {}
        tries = int(rs.get("tries") or 0)
        if now < float(rs.get("next") or 0):
            return False  # still in backoff: leave unmarked, do not hammer hosts
        if _auto_send(appid, why, sender):
            seen[mark_key] = mark_val
            retry.pop(rk, None)
            sent += 1
            return True
        tries += 1
        if tries >= AUTO_LOGSEND_MAX_TRIES:
            seen[mark_key] = mark_val
            retry.pop(rk, None)
            log("auto logsend: giving up after %d failed tries (%s)" % (tries, why))
        else:
            delay = min(3600, AUTO_LOGSEND_BACKOFF * (2 ** (tries - 1)))
            retry[rk] = {"tries": tries, "next": now + delay, "why": why}
        return False
    for a in installed():
        pairs = report.last_runs(os.path.join(APPS, a["id"], "run"), n=1)
        if not pairs or not pairs[0][1]:
            continue
        end = pairs[0][1]
        how = str(end.get("how", ""))
        crashed = ("signal" in how or "crashed" in how or
                   (isinstance(end.get("rc"), int) and end["rc"] not in (0,)))
        key = "%s:%s" % (a["id"], end.get("t") or end.get("up") or "")
        # immediately after closing each app (any close, crash or normal): per-app log, number only.
        # First sight of an old run is baseline only, so enabling does not flood old logs.
        if a["id"] not in seen and not crashed:
            seen[a["id"]] = key; continue
        if seen.get(a["id"]) != key:
            if st["enabled"]: attempt("app:" + key, a["id"], key, a["id"], ("збій " if crashed else "закрито ")+a["title"])
            elif not st["asked"] and not st["pending"]:
                st["pending"]=("збій: " if crashed else "закрито: ")+a["title"]; _optin_save(st)
                status("застосунок закрито. Увімкнути авто-лог? Один раз на сторінці менеджера.")
    if updated:
        if st["enabled"] and seen.get("_update")!=ver:
            attempt("update:" + ver, "_update", ver, "all", "оновлення "+ver)
        elif not st["asked"] and not st["pending"]:
            st["pending"]="оновлення: "+ver; _optin_save(st)
            status("було оновлення. Увімкнути авто-лог? Один раз на сторінці менеджера.")
    try:
        os.makedirs(RUN,exist_ok=True); _publish(stamp_path, json.dumps(seen), 0o600)
        if retry: _publish(retry_path, json.dumps(retry), 0o600)
        elif os.path.exists(retry_path):
            try: os.unlink(retry_path)
            except OSError: pass
    except OSError:
        pass
    return sent


# In-app install bridge: an app that wants to install an APK (mod self-update, Aurora/F-Droid
# installer intent) cannot install inside ATL. The runtime patch writes run/install.req
# (key=value: action, data=file path or url, package) and the launcher watcher copies it to
# /tmp/atlnr/install-<appid>.req; the manager polls that folder, lists pending requests on the
# page, and only installs after the owner taps confirm. Data is preserved by normal install.
INSTALL_REQ_DIR = "/tmp/atlnr"
_pending_seen=set()
def pending_installs_watch():
    """New in-app install/web-update request must be visible even if phone page is closed:
    TV toast + status + log once per file. Install still only after owner confirm."""
    while True:
        try:
            for p in pending_installs():
                if p["file"] in _pending_seen: continue
                _pending_seen.add(p["file"])
                what=("сторінка оновлення" if p.get("kind")=="web" else "запит встановлення")
                msg="ATL: %s від %s — відкрий менеджер на телефоні і підтвердь встановлення" % (what,p.get("from") or p.get("package") or "застосунку")
                log("pending install visible:",p); status(msg)
                out=lunapub("luna://com.webos.notification/createToast",{"message":msg[:180]},timeout=10)
                log("pending install toast reply:",out[:200])
            _pending_seen.intersection_update({p["file"] for p in pending_installs()})
        except Exception as e:
            log("pending install watch failed:",repr(e))
        time.sleep(2)

def pending_installs():
    out = []
    try:
        names = os.listdir(INSTALL_REQ_DIR)
    except OSError:
        return out
    for n in sorted(names):
        if not (n.startswith("install-") and n.endswith(".req")):
            continue
        req = {}
        try:
            for line in open(os.path.join(INSTALL_REQ_DIR, n)):
                if "=" in line:
                    k, v = line.rstrip("\n").split("=", 1)
                    req[k.strip()] = v.strip()
        except OSError:
            continue
        out.append({"file": n, "from": n[len("install-"):-len(".req")],
                    "kind": req.get("kind", ""), "action": req.get("action", ""), "data": req.get("data", ""),
                    "package": req.get("package", ""),
                    "hint": ("Натисни підтвердження: менеджер сам відкриє сторінку, знайде .apk, скачає і встановить зі збереженням даних. Без підтвердження нічого не качається." if req.get("kind")=="web" else "Встановлення тільки після твого підтвердження, дані збережуться.")})
    return out

def _web_update_install(url, package):
    """Owner-confirmed web update page (YouTube Pro -> https://9mod.com/youtube-revanced.html):
    fetch the page, find .apk links, install the best match preserving data; no .apk link ->
    open the page in the TV browser instead. Every decision is logged."""
    log("web update: fetching", url, "for", package or "?")
    status("оновлення застосунку: відкриваю сторінку оновлення %s" % url[:120])
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (SMART-TV; Linux; Tizen) AppleWebKit/537.36"})
        with urllib.request.urlopen(req, timeout=60) as r:
            final = r.geturl()
            ctype = r.headers.get_content_type()
            body = r.read(4 << 20)
    except Exception as e:
        log("web update: fetch failed", repr(e))
        status("оновлення застосунку не вдалося: сторінку не завантажено (%s)" % str(e)[:140])
        return False, "сторінку оновлення не вдалося завантажити: %s" % e
    if final.lower().split("?")[0].endswith((".apk", ".apks", ".xapk", ".apkm")) or ctype == "application/vnd.android.package-archive":
        log("web update: page redirected straight to an APK:", final)
        return from_url(final)
    html = body.decode("utf-8", "replace")
    if "Just a moment" in html or "challenges.cloudflare.com" in html or "_cf_chl" in html:
        # Do NOT auto-open the TV browser here: on this TV it hangs on a grey
        # screen (white D logo, no content, 2026-12-19) and strands the user.
        # Stay in the manager with an honest status; a direct .apk link pasted
        # into the manager installs preserving data.
        log("web update: Cloudflare challenge on", final, "- manager cannot fetch, staying in manager")
        status("оновлення YouTube: сайт під Cloudflare-перевіркою, автоматично скачати не можна. Встав пряме .apk посилання у менеджер — встановлю зі збереженням даних")
        return False, "сайт оновлення під Cloudflare-перевіркою: автоматично скачати не можна, потрібне пряме .apk посилання у менеджер"
    links = []
    for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', html, re.I):
        u = urllib.parse.urljoin(final, m.group(1).replace("&amp;", "&"))
        if re.search(r"\.(apk|apks|xapk|apkm)(\?|$)", u, re.I) and u not in links:
            links.append(u)
    if not links:
        for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', html, re.I):
            u = urllib.parse.urljoin(final, m.group(1).replace("&amp;", "&"))
            if re.search(r"/download(/|\?|$)|download=", u, re.I) and u not in links:
                links.append(u)
        log("web update: download-page links:", links[:5])
        for u in links[:3]:
            try:
                req2 = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 (SMART-TV; Linux; Tizen) AppleWebKit/537.36"})
                with urllib.request.urlopen(req2, timeout=60) as r2:
                    f2, c2, b2 = r2.geturl(), r2.headers.get_content_type(), r2.read(4 << 20)
                if f2.lower().split("?")[0].endswith((".apk", ".apks", ".xapk", ".apkm")) or c2 == "application/vnd.android.package-archive":
                    return from_url(f2)
                for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', b2.decode("utf-8", "replace"), re.I):
                    u2 = urllib.parse.urljoin(f2, m.group(1).replace("&amp;", "&"))
                    if re.search(r"\.(apk|apks|xapk|apkm)(\?|$)", u2, re.I):
                        return from_url(u2)
            except Exception as e:
                log("web update: download page failed", u, repr(e))
        links = []
    log("web update: %d apk link(s) on %s: %s" % (len(links), final, links[:5]))
    status("оновлення застосунку: на сторінці знайдено APK-посилань: %d" % len(links))
    if links:
        def score(u):
            low = u.lower()
            sc = 0
            for part in (package or "").split("."):
                if len(part) > 2 and part in low:
                    sc += 2
            if "armeabi" in low or "arm-v7" in low or "universal" in low:
                sc += 3
            if "arm64" in low or "aarch64" in low:
                sc -= 3
            return sc
        best = max(links, key=score)
        log("web update: installing", best)
        status("оновлення застосунку: качаю і встановлюю %s (дані збережуться)" % best.rsplit("/", 1)[-1][:80])
        ok, msg = from_url(best)
        status(("оновлення застосунку готове: " if ok else "оновлення застосунку не вдалося: ") + str(msg)[:180])
        return ok, msg
    # no APK on the page: TV browser fallback
    out = lunapub("luna://com.webos.applicationManager/launch",
                  {"id": "com.webos.app.browser", "params": {"target": url}}, timeout=15)
    log("web update: no apk link, TV browser launch reply:", out[:200])
    if '"returnValue":true' in out.replace(" ", ""):
        status("оновлення застосунку: прямого .apk на сторінці нема, відкрив її в браузері телевізора")
        return True, "на сторінці нема прямого .apk — відкрив її в браузері телевізора"
    status("оновлення застосунку не вдалося: на сторінці нема прямого .apk, браузер телевізора не відкрився")
    return False, "на сторінці оновлення нема прямого посилання .apk, і браузер телевізора не відкрився"

def confirm_install(fname):
    """Owner-confirmed in-app install request: install the APK file/URL it names, preserving data."""
    if "/" in fname or not (fname.startswith("install-") and fname.endswith(".req")):
        return False, "поганий запит встановлення"
    path = os.path.join(INSTALL_REQ_DIR, fname)
    req = {}
    try:
        for line in open(path):
            if "=" in line:
                k, v = line.rstrip("\n").split("=", 1)
                req[k.strip()] = v.strip()
    except OSError as e:
        return False, "запит зник: %s" % e
    data = req.get("data", "")
    try:
        os.remove(path)
    except OSError:
        pass
    if req.get("kind") == "web" and re.match(r"^https?://", data):
        return _web_update_install(data, req.get("package", ""))
    if re.match(r"^https?://", data):
        return from_url(data)
    if data.startswith("file://"):
        data = data[len("file://"):]
    if data and os.path.isfile(data) and data.lower().endswith((".apk", ".apks", ".xapk", ".apkm")):
        return _install_file(data, os.path.basename(data))
    return False, "застосунок не дав файл APK для встановлення (%s)" % (data[:80] or "порожньо")

def dismiss_install(fname):
    if "/" in fname or not (fname.startswith("install-") and fname.endswith(".req")):
        return False, "поганий запит"
    try:
        os.remove(os.path.join(INSTALL_REQ_DIR, fname))
    except OSError:
        pass
    return True, "запит відхилено"

# ------------------------------------------------------------------ web

_session_secret = secrets.token_hex(24)
_remembered_secret = {"v": None}


def session_token():
    """login cookie value for this run of the manager (the secret lives in memory, the PIN is new)"""
    return hashlib.sha256((_session_secret + ":" + pin()).encode()).hexdigest()[:40]


def remembered_token():
    """long-lived login cookie value: a secret kept in run/secret (0600), so a phone that entered the PIN
    once is remembered for 30 days across manager restarts and new PINs. Deleting run/secret forgets all."""
    if _remembered_secret["v"] is None:
        p = os.path.join(RUN, "secret")
        try:
            v = open(p).read().strip()
        except OSError:
            v = ""
        if len(v) < 32:
            v = secrets.token_hex(24)
            try:
                _publish(p, v, 0o600)
            except OSError:
                pass  # flash full: remembered login just will not survive a restart
        _remembered_secret["v"] = v
    return hashlib.sha256(("remembered:" + _remembered_secret["v"]).encode()).hexdigest()[:40]


def pin_required():
    return read_general().get("pinmode", "off") == "on"



class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def authed(self):
        if not pin_required():
            return True  # owner turned the PIN off in General settings (LAN risk warned there)
        cookie = self.headers.get("Cookie") or ""
        return ("nrsid=" + session_token()) in cookie or ("nrsid=" + remembered_token()) in cookie

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def file(self, path, ctype="image/png"):
        try:
            with open(path, "rb") as f:
                return self.send(200, f.read(), ctype)
        except OSError:
            return self.send(404, "", "text/plain")

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/logo.png":
            return self.file(os.path.join(D, "bin", "logo.png"))
        if not self.authed():
            if u.path == "/api/state":
                return self.send(200, json.dumps({"version": manager_version(), "auth": False}), "application/json")
            return self.send(200, LOGIN % (CSS, ""))
        if u.path == "/api/tv-screen":
            data, err = tv_screen()
            if data:
                return self.send(200, data, "image/jpeg")
            return self.send(503, json.dumps({"ok": False, "msg": err}, ensure_ascii=False), "application/json")
        if u.path == "/api/dev/log":
            if not dev_enabled():
                return self.send(403, json.dumps({"ok": False, "msg": "developer mode is off (General settings)"}), "application/json")
            q = urllib.parse.parse_qs(u.query)
            ok, msg = dev_log(q.get("id", [""])[0], q.get("file", ["app.log"])[0], q.get("tail", ["200"])[0])
            return self.send(200, json.dumps({"ok": ok, "msg": msg}), "application/json")
        if u.path == "/api/dev/backup":
            if not dev_enabled():
                return self.send(403, json.dumps({"ok": False, "msg": "developer mode is off (General settings)"}), "application/json")
            q = urllib.parse.parse_qs(u.query)
            appid = q.get("id", [""])[0]
            data, msg = dev_backup(appid, q.get("cache", ["0"])[0] == "1", q.get("apk", ["0"])[0] == "1")
            if data is None:
                return self.send(404, json.dumps({"ok": False, "msg": msg}), "application/json")
            name = "backup-%s.tar.gz" % appid[len(PREFIX):]
            return self.send(200, data, "application/gzip",
                             {"Content-Disposition": 'attachment; filename="%s"' % name})
        if u.path == "/api/dev/backup-ab":
            if not dev_enabled():
                return self.send(403, json.dumps({"ok": False, "msg": "developer mode is off (General settings)"}), "application/json")
            appid = urllib.parse.parse_qs(u.query).get("id", [""])[0]
            data, msg = dev_backup_ab(appid)
            if data is None:
                return self.send(404, json.dumps({"ok": False, "msg": msg}), "application/json")
            return self.send(200, data, "application/octet-stream",
                             {"Content-Disposition": 'attachment; filename="backup-%s.ab"' % appid[len(PREFIX):]})
        if u.path == "/api/backup-all":
            data, msg = backup_all()
            return self.send(200, data, "application/gzip",
                             {"Content-Disposition": 'attachment; filename="atl-backup-all.tar.gz"'})
        if u.path == "/icon":
            i = urllib.parse.parse_qs(u.query).get("id", [""])[0]
            if i.startswith(PREFIX) and "/" not in i:
                return self.file(os.path.join(APPS, i, "icon.png"))
            return self.send(404, "", "text/plain")
        if u.path == "/api/crashlog":
            appid = urllib.parse.parse_qs(u.query).get("id", [""])[0]
            if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
                return self.send(404, "no such app", "text/plain")
            title = next((a["title"] for a in installed() if a["id"] == appid), appid)
            text = report.crash_log(title, appid, os.path.join(APPS, appid, "run"))
            name = "crashlog-%s.txt" % report.safe_name(title)
            return self.send(200, text, "text/plain; charset=utf-8",
                             {"Content-Disposition": 'attachment; filename="%s"' % name})
        if u.path in ("/api/report", "/api/summary"):
            try:
                with _report_lock:  # one at a time: each takes a while on a slow TV
                    z, summary, name = problem_report(urllib.parse.parse_qs(u.query).get("id", [""])[0])
            except LookupError:
                return self.send(404, "no such app", "text/plain")
            except Exception as e:
                log("report failed", repr(e))
                return self.send(500, "The report could not be made: %r" % e, "text/plain; charset=utf-8")
            if u.path == "/api/summary":
                return self.send(200, summary, "text/plain; charset=utf-8")
            return self.send(200, z, "application/zip", {"Content-Disposition": 'attachment; filename="%s"' % name})
        if u.path == "/api/state":
            try:
                st = open(STATUS).read()
            except OSError:
                st = ""
            write_installed_registry()
            lines = st.strip().splitlines()
            return self.send(200, json.dumps({"version": manager_version(), "apps": installed(), "busy": busy["what"],
                                              "status": "\n".join(reversed(lines)),
                                              "storage": storage_status(),
                                              "general": read_general(),
                                              "plugins": drm_plugins.installed_plugins(D, RUN),
                                              "legacy": legacy_items(), "catalog": catalog_state(), "updates": update_check(), "pending_installs": pending_installs(), "staged_ipk": staged_ipk(), "alfabox": alfabox_state(), "self_update": self_update_state(), "hotupdate": hotupdate_state(), "diagnostics": diagnostics_state(), "tv_network": tv_network(), "logs": log_history(), "autolog": autolog_state(), "relay": relay_state(), "own_remote": own_remote_state()}), "application/json")
        self.send(200, PAGE % {"css": CSS})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        if path.path == "/pin":
            body = self.rfile.read(min(n, 1000)).decode(errors="replace")
            result, left = pin_attempt(urllib.parse.parse_qs(body).get("pin", [""])[0])
            if result == "ok":
                return self.send(303, "", extra={"Location": "/", "Set-Cookie": "nrsid=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000" % remembered_token()})
            if result == "locked":
                m = max(1, int((left + 59) // 60))
                return self.send(200, LOGIN % (CSS, "<p class='msg err'>Too many wrong PINs — try again in %d minute%s</p>" % (m, "" if m == 1 else "s")))
            return self.send(200, LOGIN % (CSS, "<p class='msg err'>Wrong PIN</p>"))
        if not self.authed():
            return self.send(403, json.dumps({"ok": False, "msg": "PIN needed (reload the page)"}), "application/json")
        more = {}  # beside ok and msg in the reply
        if path.path == "/api/dev/restore-ab":  # owner page upload of his own .ab; no dev toggle needed
            if n <= 0 or n > MAX_APK:
                return self.send(400, json.dumps({"ok": False, "msg": "file too big or empty"}), "application/json")
            ok, msg = dev_restore_ab(self.rfile.read(n))
            return self.send(200, json.dumps({"ok": ok, "msg": msg}), "application/json")
        if path.path == "/api/dev/restore":
            if not dev_enabled():
                return self.send(403, json.dumps({"ok": False, "msg": "developer mode is off (General settings)"}), "application/json")
            if n <= 0 or n > MAX_APK:
                return self.send(400, json.dumps({"ok": False, "msg": "archive too big or empty"}), "application/json")
            appid = urllib.parse.parse_qs(path.query).get("id", [""])[0]
            ok, msg = dev_restore(appid, self.rfile.read(n))
            return self.send(200, json.dumps({"ok": ok, "msg": msg}), "application/json")
        if path.path == "/api/ipk-upload":
            if n <= 0 or n > MAX_IPK:
                return self.send(400, json.dumps({"ok": False, "msg": "IPK завеликий або порожній"}), "application/json")
            if lock.locked():
                return self.send(200, json.dumps({"ok": False, "msg": "busy: %s" % busy["what"]}), "application/json")
            os.makedirs(WORK, exist_ok=True)
            tmp = os.path.join(WORK, "up-%d.ipk" % threading.get_ident())
            left = n
            with open(tmp, "wb") as f:
                while left > 0:
                    b = self.rfile.read(min(left, 1 << 16))
                    if not b:
                        break
                    f.write(b)
                    left -= len(b)
            name = urllib.parse.parse_qs(path.query).get("name", ["upload.ipk"])[0][:60]
            ok, msg = ipk_from_upload(tmp, name)
            return self.send(200, json.dumps({"ok": ok, "msg": msg}), "application/json")
        if path.path == "/api/drm/upload":
            if n <= 0 or n > MAX_PLUGIN:
                return self.send(400, json.dumps({"ok": False, "msg": "plugin file too big or empty"}), "application/json")
            if lock.locked():
                left = n
                while left > 0:
                    block = self.rfile.read(min(left, 65536))
                    if not block:
                        break
                    left -= len(block)
                return self.send(200, json.dumps({"ok": False, "msg": "busy: %s" % busy["what"]}), "application/json")
            os.makedirs(WORK, exist_ok=True)
            name = urllib.parse.parse_qs(path.query).get("name", ["plugin.tar.gz"])[0][:60]
            status("receiving DRM plugin %s (%.1f MB)" % (name, n / 1048576.0))
            try:
                with tempfile.NamedTemporaryFile(dir=WORK, prefix="drm-", suffix=".upload") as tmp:
                    _receive(self.rfile, tmp, n)
                    ok, msg = work(drm_plugins.install_plugin, tmp.name, D, RUN, name)
            except (ValueError, OSError) as exc:
                ok, msg = False, str(exc)
        elif path.path == "/api/upload":
            if n <= 0 or n > MAX_APK:
                return self.send(400, json.dumps({"ok": False, "msg": "file too big or empty"}), "application/json")
            if lock.locked():
                left = n  # read it all: a reply before the end of the body reaches the page as a lost connection
                while left > 0:
                    block = self.rfile.read(min(left, 65536))
                    if not block:
                        break
                    left -= len(block)
                return self.send(200, json.dumps({"ok": False, "msg": "busy: %s" % busy["what"]}), "application/json")
            os.makedirs(WORK, exist_ok=True)
            name = urllib.parse.parse_qs(path.query).get("name", ["upload.apk"])[0][:60]
            status("receiving %s (%.1f MB)" % (name, n / 1048576.0))
            try:
                with tempfile.NamedTemporaryFile(dir=WORK, prefix="up-", suffix=".apk") as tmp:
                    _receive(self.rfile, tmp, n)
                    ok, msg = work(from_upload, tmp.name, name)
            except (ValueError, OSError) as exc:
                ok, msg = False, str(exc)
        else:
            try:
                body = json.loads(self.rfile.read(min(n, 10000)) or b"{}")
            except ValueError:
                body = {}
            if path.path == "/api/tv-remote":
                ok, msg = tv_remote(str(body.get("action", "")), body)
            elif path.path == "/api/catalog":
                ok, msg = work(catalog_install, str(body.get("id", "")))
            elif path.path == "/api/cache-clear":
                ok, msg = clear_cache(str(body.get("id", "")))
            elif path.path == "/api/update":
                ok, msg = work(update_install, str(body.get("id", "")))
            elif path.path == "/api/install-confirm":
                ok, msg = work(confirm_install, str(body.get("file", "")))
            elif path.path == "/api/install-dismiss":
                ok, msg = dismiss_install(str(body.get("file", "")))
            elif path.path == "/api/self-update-check":
                st = self_update_state(force=True)
                ok, msg = True, json.dumps(st, ensure_ascii=False)
            elif path.path == "/api/self-update-install":
                ok, msg = work(self_update_install, body.get("confirm") is True)
            elif path.path == "/api/hotupdate/check":
                st = hotupdate_check()
                ok, msg = True, json.dumps(st, ensure_ascii=False)
            elif path.path == "/api/hotupdate/apply":
                ok, msg = work(hotupdate_apply, body.get("confirm") is True, str(body.get("version", "")))
            elif path.path == "/api/relay-pin-show":
                ok,msg=relay_enable_tv()
            elif path.path == "/api/relay-enable":
                ok, msg = relay_enable_tv()
            elif path.path == "/api/relay-revoke":
                ok, msg = relay_revoke()
            elif path.path == "/api/autolog-optin":
                ok, msg = autolog_optin(body.get("accept") is True)
            elif path.path == "/api/theme":
                th="light" if body.get("theme")=="light" else "dark"
                os.makedirs(RUN,exist_ok=True); _publish(os.path.join(RUN,"theme.txt"),th,0o644)
                ok,msg=True,"Тема: "+("світла" if th=="light" else "темна")
            elif path.path == "/api/screen-mode":
                mode="clock" if body.get("mode")=="clock" else "black"
                os.makedirs(RUN,exist_ok=True); _publish(os.path.join(RUN,"screenoff-mode.txt"),mode,0o644)
                ok,msg=True,("Заставка: рухомий годинник на чорному. Вимкнення екрана покаже його; будь-яка клавіша прибирає."
                             if mode=="clock" else "Справжній чорний: панель вимикається, годинника нема, менеджер живий.")
            elif path.path == "/api/own-remote":
                ok, msg = own_remote_off() if body.get("off") else own_remote_set(body.get("password"))
            elif path.path == "/api/send-log":
                ok, msg = work(send_log, str(body.get("id", "all")))
            elif path.path == "/api/alfabox-install":
                ok, msg = work(alfabox_install, body.get("confirm") is True)
            elif path.path == "/api/ipk-url":
                ok, msg = work(ipk_from_url, str(body.get("url", "")).strip())
            elif path.path == "/api/ipk-install":
                ok, msg = work(ipk_install, str(body.get("sha256", "")))
            elif path.path == "/api/ipk-dismiss":
                ok, msg = ipk_dismiss()
            elif path.path == "/api/url":
                ok, msg = work(from_url, str(body.get("url", "")).strip())
                if msg == WEB_PAGE:
                    more["page"] = True
            elif path.path == "/api/code":
                ok, msg = code_link(str(body.get("code", "")))
                if ok:
                    more["url"], msg = msg, ""
            elif path.path == "/api/remove":
                ok, msg = work(remove_app, str(body.get("id", "")))
            elif path.path == "/api/remove-all":
                ok, msg = work(remove_all_apps)
            elif path.path == "/api/legacy-remove":
                ok, msg = work(remove_legacy, str(body.get("id", "")), str(body.get("drive", "")),
                               str(body.get("kind", "")))
            elif path.path == "/api/rebuild":
                ok, msg = work(rebuild_app, str(body.get("id", "")))
            elif path.path == "/api/extra":
                ok, msg = extra_logging(str(body.get("id", "")), body.get("on", True) not in (False, 0, "0", "off", "false"))
            elif path.path == "/api/storage/use":
                ok, msg = work(claim_usb_drive, str(body.get("mount", "")))
            elif path.path == "/api/storage/move":
                ok, msg = work(storage_move, str(body.get("id", "")), str(body.get("to", "")))
            elif path.path == "/api/general":
                ok, msg = set_general(body.get("memguard") if body.get("memguard") in ("on", "off") else None,
                                  body.get("devmode") if body.get("devmode") in ("on", "off") else None,
                                  body.get("pinmode") if body.get("pinmode") in ("on", "off") else None,
                                  body.get("locale") if body.get("locale") in ("uk_UA", "en_US", "de_DE", "ru_RU") else None,
                                  body.get("autobackup") if body.get("autobackup") in ("off", "daily", "weekly") else None,
                                  body.get("remote") if body.get("remote") in ("standard", "media", "game") else None,
                                  uilang=body.get("uilang") if body.get("uilang") in ("uk", "en") else None,
                                  logsend=body.get("logsend") if body.get("logsend") in ("on", "off") else None,
                                  inputtrace=body.get("inputtrace") if body.get("inputtrace") in ("on", "off") else None)
            elif path.path == "/api/drm/remove":
                ok, msg = work(drm_plugins.remove_plugin, D, RUN, str(body.get("name", "")))
            elif path.path == "/api/settings" and "startup" in body:
                ok, msg = work(set_startup, str(body.get("id", "")), body.get("startup"))
            elif path.path == "/api/settings":
                ok, msg = set_settings(str(body.get("id", "")), body.get("dpad"),
                                       body.get("cursor") if isinstance(body.get("cursor"), bool) else None,
                                       body.get("hw") if isinstance(body.get("hw"), bool) else None,
                                       body.get("skia") if isinstance(body.get("skia"), bool) or body.get("skia") in ("off", "on", "gpu") else None,
                                       body.get("av") if body.get("av") in ("old", "new") else None, buffers=body.get("buffers"), mic=body.get("mic"), uhd=body.get("uhd"))
            elif path.path in ("/api/dev/launch", "/api/dev/stop", "/api/dev/shell"):
                if not dev_enabled():
                    return self.send(403, json.dumps({"ok": False, "msg": "developer mode is off (General settings)"}), "application/json")
                if path.path == "/api/dev/launch":
                    ok, msg = dev_launch(str(body.get("id", "")))
                elif path.path == "/api/dev/stop":
                    ok, msg = dev_stop(str(body.get("id", "")))
                else:
                    ok, msg = dev_shell(str(body.get("id", "")), str(body.get("cmd", "")))
            else:
                return self.send(404, json.dumps({"ok": False, "msg": "?"}), "application/json")
        self.send(200, json.dumps(dict(more, ok=ok, msg=msg)), "application/json")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    os.makedirs(WORK, exist_ok=True)
    for f in os.listdir(WORK):  # leftovers of a killed run
        try:
            os.remove(os.path.join(WORK, f))
        except OSError:
            pass
    write_general(read_general())  # the General settings' file for the apps' launchers: the defaults, or kept as set
    srv = Server(("0.0.0.0", PORT), H)
    url = "http://%s:%d" % (tv_ip(), PORT)
    # Plugin probes can take their full timeout on a broken plugin; never delay the page for them.
    def _refresh_drm_plugins():
        try:
            drm_plugins.refresh(D, RUN)
        except Exception as e:
            log("drm_plugins refresh:", repr(e))
    threading.Thread(target=_refresh_drm_plugins, daemon=True).start()
    # the TV window shows the QR code next to the address (written before run/url: a new address makes the window
    # load the code again). Both are best effort: with the flash full the page must still start.
    png = report.qr_png(url + "/", scale=7)
    for name, data in (("qr.png", png), ("url", (url + "\n").encode())):
        if not data:
            continue
        try:
            with open(os.path.join(RUN, name + ".tmp"), "wb") as f:
                f.write(data)
            os.replace(os.path.join(RUN, name + ".tmp"), os.path.join(RUN, name))
        except OSError as e:
            log(name, "not written:", e)
            try:
                os.remove(os.path.join(RUN, name + ".tmp"))
            except OSError:
                pass
    try:
        st = os.statvfs(RUN)
        if st.f_bavail * st.f_frsize < (20 << 20):
            status("the TV's app storage is almost full (%d MB free): remove an app" % (st.f_bavail * st.f_frsize >> 20))
    except OSError:
        pass
    # warn on the page if app data on USB can't be reached, instead of apps silently failing to start
    try:
        _rt_usb, _rt_target = runtime_on_usb()
        if _rt_usb and not runtime_available():
            status("the shared runtime is on the USB drive %s, which is not connected" % (_rt_target or "?"))
        else:
            for _a in installed():
                _on, _ok, _drv = _a["usb"]
                if _on and not _ok:
                    status("%s data is on the USB drive %s, which is not connected" % (_a["title"], _drv or "?"))
                elif _on and _ok and _a.get("usb_cache_bad"):
                    status("%s ART cache on USB holds empty files — move it back to internal storage" % _a["title"])
        # manager update (rule 2): a new runtime invalidates ART caches, so apps moved to USB under
        # an older runtime move home first — ART would otherwise recompile onto the drive and write
        # 0-byte cache files. The runtime each move was built against is in the app's run/usb-rt-identity.
        _ident = storage_files.runtime_identity(D)
        if _ident:
            for _a in installed():
                _on, _ok, _drv = _a["usb"]
                if not (_on and _ok):
                    continue
                try:
                    _was = open(os.path.join(APPS, _a["id"], "run", "usb-rt-identity")).read().strip()
                except OSError:
                    continue
                if _was and _was != _ident:
                    _good, _msg = move_app_to_internal(_a["id"])
                    log("manager update: moved", _a["id"], "home:", _good, _msg)
                    if _good:
                        status("%s moved back to internal storage (the manager was updated)" % _a["title"])
    except Exception as e:
        log("usb startup check:", repr(e))
    pin()
    remembered_token()  # create run/secret once; remembered phones stay logged in across restarts
    # /tmp/atlnr/atl is shared in sticky /tmp. A removed manager can leave it pointing at a deleted rt, and
    # another uid can't unlink it. Repair it if we can, otherwise say so on the page (a TV restart clears /tmp).
    try:
        if os.path.islink("/tmp/atlnr/atl") and not os.path.exists("/tmp/atlnr/atl"):
            try:
                os.unlink("/tmp/atlnr/atl")
                log("/tmp/atlnr/atl was dangling (removed manager); link removed, the next app start recreates it")
            except OSError:
                status("the shared runtime link is stuck on a removed manager — restart the TV, then open ATL WebOS again")
    except OSError:
        pass
    # dev/remove deletes the app folder but leaves the process running. If our folder is gone, stop instead
    # of holding :8792 and serving deleted files.
    def _watch_self():
        _rearm=[0]
        while True:
            try: _publish(os.path.join(RUN,"manager-alive"),str(int(time.time())),0o644)
            except Exception: pass
            try: _publish("/tmp/atl-manager-alive",str(int(time.time())),0o644)
            except Exception: pass
            # Wake both watchdog services every 5 min, not only at start:
            # each owner re-creates its own activities, so an activity
            # lost/replaced by an update heals itself while we live (285).
            if time.time()-_rearm[0]>300:
                _rearm[0]=time.time()
                threading.Thread(target=arm_autostart, daemon=True).start()
            time.sleep(10)
            if not os.path.isdir(D):
                log("manager folder is gone (uninstalled) — stopping")
                os._exit(0)
    threading.Thread(target=_watch_self, daemon=True).start()
    threading.Thread(target=arm_autostart, daemon=True).start()  # wake watchdog services (new code self-arms), every start
    write_installed_registry()  # external-player discovery for the apps
    cleanup_helper_sync()  # uninstall cleanup: helper installed and armed with the current app list
    status("ready: %d apps installed" % len(installed()))
    try:  # signed hot update reached a working start: clear the pending marker and backup
        if hotupdate.mark_healthy(HOTUPD_DIR, RUN):
            log("hot-update healthcheck passed: pending marker cleared")
    except Exception as e:
        log("hotupdate mark_healthy failed:", repr(e)[:160])
    def _autobackup_loop():
        while True:
            try:
                autobackup_run()
            except Exception as e:
                log("autobackup:", repr(e))
            time.sleep(3600)
    threading.Thread(target=_autobackup_loop, daemon=True).start()
    def _logsend_loop():
        while True:
            try:
                auto_logsend_once()
            except Exception as e:
                log("auto logsend:", repr(e))
            time.sleep(5)
    threading.Thread(target=_logsend_loop, daemon=True).start()
    def _selfupd_loop():
        while True:
            try: self_update_state(force=True)
            except Exception as e: log("self-update check", repr(e))
            time.sleep(1800)
    threading.Thread(target=_selfupd_loop, daemon=True).start()
    threading.Thread(target=tv_update_loop, daemon=True).start()  # remote OK on the TV banner
    threading.Thread(target=tv_sendlog_loop, daemon=True).start()
    restore_after_update(); threading.Thread(target=relay_loop, daemon=True).start(); threading.Thread(target=tv_claude_loop, daemon=True).start(); threading.Thread(target=tv_screenoff_loop, daemon=True).start(); threading.Thread(target=dark_guard_loop, daemon=True).start()  # Muse relay: outbound, HMAC only  # «Надіслати лог» on the TV screen
    threading.Thread(target=refresh_stale_caches, daemon=True).start()
    threading.Thread(target=tv_status_loop, daemon=True).start()  # the TV screen's lights; runs the GPU check first
    threading.Thread(target=pending_installs_watch, daemon=True).start()  # YouTube/web update visible: toast+status
    log("tv network", tv_network())
    log("listening on", PORT)
    srv.serve_forever()


if __name__ == "__main__":
    main()
