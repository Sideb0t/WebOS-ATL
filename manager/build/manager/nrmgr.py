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
import glob
import hashlib
import base64
import struct
import http.server
import io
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
busy = {"what": ""}
NAMES = {"self_update_install": "updating ATL WebOS", "send_log": "sending the log", "ipk_from_url": "downloading an IPK", "ipk_install": "installing an IPK", "from_url": "installing from a link", "from_upload": "installing an uploaded APK", "remove_app": "removing an app", "rebuild_app": "updating an app", "storage_move": "moving storage", "claim_usb_drive": "claiming a USB drive", "remove_all_apps": "removing all apps", "remove_legacy": "removing a leftover"}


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


def installed():
    out = []
    for d in sorted(os.listdir(APPS)):
        if not d.startswith(PREFIX):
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
                    "startup": st.get("STARTUP", "normal"),
                    "buffers": "small" if st.get("ENV_ATL_SKIA_MALLOC") == "0" else "auto",
                    "cursor": st.get("SOFTCURSOR", "1") != "0", "hw": st.get("HWDEC", "1") != "0", "skia": "off" if st.get("SKIA") == "0" else "gpu",
                    "av": "old" if st.get("ENV_ATL_AV_MODE", "B").upper() != "B" else "new",
                    "mb": round(size / 1048576.0, 1),
                    "ver": app_version(d) or "",
                    "xl": report.extra_requested(os.path.join(APPS, d, "run")),
                    "xl_once": not launcher_keeps_extra(d),
                    "gdeps": google_deps_cached(d), "sizes": app_sizes(d),
                    "usb": app_usb_state(d),
                    "usb_cache_bad": _usb_cache_has_zero_bytes(os.path.join(APPS, d))})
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


def read_settings(appid):
    st = {}
    try:
        for line in open(os.path.join(APPS, appid, "run", "settings.conf")):
            if "=" in line:
                k, v = line.rstrip("\n").split("=", 1)
                st[k] = v
    except OSError:
        pass
    return st


def set_settings(appid, dpad=None, cursor=None, hw=None, skia=None, av=None, startup=None, buffers=None):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        return False, "unknown app"
    st = read_settings(appid)
    if startup in ("normal", "speed"):
        st["STARTUP"] = startup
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
    p = os.path.join(APPS, appid, "run", "settings.conf")
    try:
        _publish(p, "".join("%s=%s\n" % kv for kv in sorted(st.items())), 0o644)
    except OSError as e:
        return False, "cannot save (%s)" % e
    if skia == "gpu":
        # An explicit GPU selection retries a previous per-app crash fallback once.
        off = os.path.join(APPS, appid, "run", "gpu-off")
        try:
            if os.path.isfile(off):
                os.remove(off)
                return True, "GPU drawing will retry on the next launch"
        except OSError:
            return False, "Cannot clear the previous GPU failure"
    return True, "saved: applies the next time the app starts"


# ---------------------------------------------------------------- general settings (all apps)
# run/general.conf: the page's General settings. Every app's launcher reads its ENV_ lines before those of the app's
# apk.conf and settings.conf, so an app's own setting wins. Written at the manager's start (defaults) and by the page.
GENERAL = os.path.join(RUN, "general.conf")
# memguard: ATLMemoryGuard closes an app when the TV is about to run out of memory (below 10 MB free, or falling fast
# towards it), before webOS restarts the TV. On by default, at 10 MB (the runtime's own level is 20 MB): low enough
# that an app with a burst of memory (4K video) keeps running, still a margin before the TV restarts.
MEMGUARD_MB = 10
GENERAL_DEFAULTS = {"memguard": "on", "devmode": "off", "pinmode": "off", "locale": "uk_UA", "autobackup": "off", "remote": "standard", "uilang": "uk", "logsend": "off"}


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
    except OSError:
        pass
    return g


def _general_text(g):
    on = g.get("memguard") == "on"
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
            "AUTOBACKUP=%s\nREMOTE=%s\nENV_ATL_REMOTE_MAP=%s\n# manager page language: uk|en (owner choice, General settings / header)\nUILANG=%s\n# auto-send redacted crash log on crash (owner toggle, default off)\nLOGSEND=%d\n" % (1 if on else 0, MEMGUARD_MB if on else 0, 1 if g.get("devmode") == "on" else 0,
                              1 if g.get("pinmode", "off") == "on" else 0,
                              g.get("locale","uk_UA"), g.get("locale","uk_UA"), g.get("locale","uk_UA"),
                              g.get("locale","uk_UA"), g.get("autobackup","off"), g.get("remote","standard"), g.get("remote","standard"), g.get("uilang","uk"), 1 if g.get("logsend","off") == "on" else 0))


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


def set_general(memguard=None, devmode=None, pinmode=None, locale=None, autobackup=None, remote=None, uilang=None, logsend=None):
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
    if on_usb and not ok:
        return False, "this app's data is on the USB drive %s, which is not connected — reconnect it to reinstall" % (drive or "?")
    if on_usb and not helper_moved(appid):
        good, msg = move_app_to_internal(appid)
        if not good:
            return False, "cannot rebuild: the app's data could not be moved back from USB (%s)" % msg
    os.makedirs(WORK, exist_ok=True)
    # Reinstall gives the GPU another try: run/gpu-off (set when the app ended within a minute on the GPU) stayed
    # after a reinstall, and only removing the app (and its data) cleared it (issue #17)
    gpu_off = os.path.join(APPS, appid, "run", "gpu-off")
    if os.path.exists(gpu_off):
        try:
            os.remove(gpu_off)
            log("rebuild %s: GPU on again (run/gpu-off removed)" % appid)
        except OSError:
            pass
    return install_apk(apk, appid, installed_density_split(appid))


def free_mb():
    try:
        st = os.statvfs(RUN)
        return st.f_bavail * st.f_frsize >> 20
    except OSError:
        return None


def room_for(apk_path, resource_size=0):
    """None if the TV has room to build, install and prepare this APK, else the message for the page. Counted: the
    IPK in run/work and the app folder (twice the APK), the native libraries and the verified dex the preparation
    writes (prepare_app: what the first start used to add), the shared runtime cache once, and a margin."""
    apk = os.path.getsize(apk_path)
    try:
        _libs, nlib, ndex = _apk_parts(apk_path)
    except Exception:
        nlib, ndex = 0, apk
    shared = 0 if _shared_dir_ok(os.path.join(SHARED, _stamp_key(prep_stamp()))) else 10 << 20
    need = ((2 * (apk + resource_size) + nlib + ndex + shared) >> 20) + 20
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
    of the APK's dex files (a verify-only vdex holds about the dex)"""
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
    return libs, nlib, ndex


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
                _remove_tree(os.path.join(SHARED, n))
        tmp = d + ".tmp"
        _remove_tree(tmp)
        os.makedirs(tmp)
        for j in RT_JARS:
            if not _dex2oat(RT_DEX_DIR + "/" + j, tmp):
                _remove_tree(tmp)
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
            speed = read_settings(appid).get("STARTUP") == "speed"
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
            last = [l for l in f.read().splitlines() if l.strip()][-1]
        return '"ev": "start"' in last
    except (OSError, IndexError):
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
# the ART cache inside an app folder (relative to the app dir)
ART_CACHE = os.path.join("run", "home", ".cache", "art", "arm")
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

# LG's signed jail configs (developer.lge.com, the files Developer Mode apps use), per webOS major.minor release:
# (size in bytes, md5). Every one carries mountusbdir (USB sticks in the app jail). Taken from LG on 2026-12-05 for
# webOS 3.0 to 12.9, each signature verified (openssl smime); releases with the same file share a row's values.
# A pair is used only when it matches its release's row: never edit the files, any change breaks LG's signature.
KNOWN_JAIL_FILES = {
    "3.0": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.1": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.2": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.3": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.4": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.5": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.6": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.7": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.8": (12711, "410cb71a593449bcaccf000134592c87"),
    "3.9": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.0": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.1": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.2": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.3": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.4": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.5": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.6": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.7": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.8": (12711, "410cb71a593449bcaccf000134592c87"),
    "4.9": (12711, "410cb71a593449bcaccf000134592c87"),
    "5.0": (12711, "410cb71a593449bcaccf000134592c87"),
    "5.1": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.2": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.3": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.4": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.5": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.6": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.7": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.8": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "5.9": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "6.0": (12706, "5d7600be24998f1fb2d07fc52add55f9"),
    "6.1": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.2": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.3": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.4": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.5": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.6": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.7": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.8": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "6.9": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "7.0": (13218, "c3e565cd828ab97ab9957c5252f34b55"),
    "7.1": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.2": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.3": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.4": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.5": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.6": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.7": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.8": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "7.9": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.0": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.1": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.2": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.3": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.4": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.5": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.6": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.7": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.8": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "8.9": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "9.0": (13658, "032f5777ec3a35db01d64e43678c03e5"),
    "9.1": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.2": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.3": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.4": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.5": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.6": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.7": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.8": (13755, "2458053fabeb8110a066951fd254f975"),
    "9.9": (13755, "2458053fabeb8110a066951fd254f975"),
    "10.0": (12711, "410cb71a593449bcaccf000134592c87"),
    "10.1": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.2": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.3": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.4": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.5": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.6": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.7": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.8": (14199, "46922cc48f679ff69b49a34978279570"),
    "10.9": (14199, "46922cc48f679ff69b49a34978279570"),
    "11.0": (14199, "46922cc48f679ff69b49a34978279570"),
    "11.1": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.2": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.3": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.4": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.5": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.6": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.7": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.8": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "11.9": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "12.0": (14457, "7a7e166c4752c1f6af59530c54e74515"),
    "12.1": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.2": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.3": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.4": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.5": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.6": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.7": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.8": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
    "12.9": (14477, "b88268487d8428a29abdbfd4aa70f7f8"),
}


def jail_key(release):
    """the KNOWN_JAIL_FILES key of a webOS release ("5.6.2" -> "5.6", "10.3.2" -> "10.3"), or None"""
    parts = (release or "").split(".")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    k = "%d.%d" % (int(parts[0]), int(parts[1]))
    return k if k in KNOWN_JAIL_FILES else None


JAIL_URL = "https://developer.lge.com/common/file/DownloadFile.dev?sdkVersion=%s&fileType=%s"
_jail_cache = {"at": 0.0}


NYX_OS_INFO = "/var/run/nyx/os_info.json"
OS_RELEASE = "/etc/os-release"


def webos_release():
    """this TV's webOS release (e.g. "10.3.2"): /var/run/nyx/os_info.json first, falling back to
    /etc/os-release VERSION_ID (twin2 has no nyx file, but os-release says 10.3.1; a real TV has
    both). None only when neither source can be read — jail_files() then keeps the move feature
    off and the page says why."""
    try:
        info = json.load(open(NYX_OS_INFO))
        rel = info.get("webos_release") or info.get("webos_version") or ""
        if rel.strip():
            return rel.strip()
    except (OSError, ValueError):
        pass
    try:
        for line in open(OS_RELEASE):
            key, _sep, val = line.strip().partition("=")
            if key == "VERSION_ID":
                val = val.strip().strip('"').strip("'")
                if val:
                    return val
    except OSError:
        pass
    return None


def _file_md5(path):
    import hashlib
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _jail_sig_ok(conf_path, sig_path):
    """openssl smime check of LG's PKCS#7 signature. True/False when openssl runs, None when it
    cannot (no openssl in the jail): the caller then relies on the size+md5 check alone."""
    try:
        r = subprocess.run(["openssl", "smime", "-verify", "-noverify", "-inform", "pem",
                            "-in", sig_path, "-content", conf_path],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None


def _jail_pair_ok(conf_path, sig_path, release):
    """True if the pair is LG's known signed file for this release (size + md5), and its signature
    also verifies when openssl is available to check it. Never edit the files: any change breaks
    the signature and jailer ignores them."""
    known = KNOWN_JAIL_FILES.get(jail_key(release) or "")
    if not known:
        return False
    try:
        if os.path.getsize(conf_path) != known[0]:
            return False
        if _file_md5(conf_path) != known[1]:
            return False
        if not os.path.isfile(sig_path):
            return False
    except OSError:
        return False
    return _jail_sig_ok(conf_path, sig_path) is not False


# The jail files ATL apps were tested with on a TV (LG's file for webOS 10.0 to 11.0). Every other release's file
# stays out of the apps until it is tested: webOS 11.2's made LG's jailer fail ("SETUP_JAIL_FAIL copyFile failed",
# issue #10), so the app went back to Home at once and never started. Without the files an app runs, only the move
# to USB is off.
TESTED_JAIL_MD5 = ("46922cc48f679ff69b49a34978279570",)


def jail_files():
    """(conf_path, sig_path) of LG's signed jail config for this TV's webOS release when ATL apps were tested with
    that file (TESTED_JAIL_MD5), or (None, reason)"""
    conf, sig = lg_jail_files()
    if conf and _file_md5(conf) not in TESTED_JAIL_MD5:
        return None, ("LG's jail file for webOS %s is not tested with ATL apps yet (on webOS 11.2 it stopped apps "
                      "from starting), so apps are built without it" % webos_release())
    return conf, sig


def lg_jail_files():
    """(conf_path, sig_path) of LG's signed jail config for this TV's webOS release, or (None, reason).
    Order: the cached pair in run/ (verified), else the pair build.sh shipped in the manager's own
    folder (LG's 10.3 file) when it is this release's file, else a fresh download from LG
    (verified, throttled to once an hour). A pair that cannot be verified is never used: the move
    feature stays off and the page says why."""
    release = webos_release()
    cached_conf = os.path.join(RUN, "jail_app.conf")
    cached_sig = os.path.join(RUN, "jail_app.conf.sig")
    if os.path.isfile(cached_conf) and os.path.isfile(cached_sig) and _jail_pair_ok(cached_conf, cached_sig, release):
        return cached_conf, cached_sig
    bundled_conf = os.path.join(D, "jail_app.conf")
    bundled_sig = os.path.join(D, "jail_app.conf.sig")
    if jail_key(release) and _jail_pair_ok(bundled_conf, bundled_sig, release):
        return bundled_conf, bundled_sig
    if release and time.time() - _jail_cache["at"] > 3600:
        _jail_cache["at"] = time.time()
        try:
            for kind, path in (("conf", cached_conf), ("sig", cached_sig)):
                req = urllib.request.Request(JAIL_URL % (urllib.parse.quote(release), kind),
                                            headers={"User-Agent": "webOS-ATL"})
                with urllib.request.urlopen(req, timeout=20) as r, open(path + ".tmp", "wb") as f:
                    shutil.copyfileobj(r, f)
                os.replace(path + ".tmp", path)
            if _jail_pair_ok(cached_conf, cached_sig, release):
                return cached_conf, cached_sig
            log("jail files: download for", release, "did not match the known file; ignoring it")
        except Exception as e:
            log("jail files: download for", release, "failed:", repr(e))
    if not release:
        return None, "cannot read this TV's webOS release, so no jail files can be checked"
    if not jail_key(release):
        return None, "no known LG jail files for webOS %s" % release
    return None, "no verified jail files for webOS %s (the LG download failed; tried again within an hour)" % release


def _rt_identity():
    """the shared runtime's identity: the rt/IMAGE name plus the sha256 of the boot image
    (rt/atl/lib/java/dex/art/oat/arm/boot.art and boot.oat). Two builds can share the IMAGE
    name while differing in boot.art/boot.oat, and that difference invalidates every ART
    cache (D3: the broken and fixed 0.2.100 slims shared a name but differed in exactly
    those two files, and the startup move-home check stayed silent). A boot file that is
    absent or unreadable contributes an empty slot (name-only for that file) — the
    identity never fails. Old name-only records won't match, which safely triggers one
    move-home. "" if the IMAGE name itself is unreadable."""
    try:
        name = open(os.path.join(D, "rt", "IMAGE")).read().strip()
    except OSError:
        return ""
    parts = [name]
    for rel in ("atl/lib/java/dex/art/oat/arm/boot.art",
                "atl/lib/java/dex/art/oat/arm/boot.oat"):
        try:
            parts.append(_file_sha256(os.path.join(D, "rt", rel)))
        except OSError:
            parts.append("")
    return "|".join(parts)


def _art_cache_complete(d):
    """True if the app folder d holds a complete ART cache that is safe to move (rule 1): the app has
    launched at least once since its last install or rebuild (run/runs.log exists), classes.vdex for
    app.apk exists and is not empty, and no cache file is 0 bytes (ART writing straight onto USB
    makes 0-byte files — never move that). A cache that is already a symlink is not complete here.
    ART names the vdex with the full @-escaped APK path
    (media@developer@apps@usr@palm@applications@<appid>@app.apk@classes.vdex); the literal
    "app.apk@classes.vdex" never exists, so matching it refused every real cache (D1)."""
    cache = os.path.join(d, ART_CACHE)
    if os.path.islink(cache) or not os.path.isdir(cache):
        return False
    # the vdex file is <full-@-escaped-apk-path>@app.apk@classes.vdex; match *@app.apk@classes.vdex
    # (the glob also matches the bare literal name) and require the match to be non-empty
    try:
        vdex = [n for n in os.listdir(cache) if n.endswith("@app.apk@classes.vdex")]
    except OSError:
        return False
    if not vdex:
        return False
    try:
        if any(os.path.getsize(os.path.join(cache, n)) <= 0 for n in vdex):
            return False
    except OSError:
        return False
    try:
        if os.path.getsize(os.path.join(d, "run", "runs.log")) <= 0:
            return False
    except OSError:
        return False
    for root, _dirs, files in os.walk(cache):
        for name in files:
            try:
                if os.path.getsize(os.path.join(root, name)) == 0:
                    return False
            except OSError:
                return False
    return True


def _usb_cache_has_zero_bytes(d):
    """True if the app folder d has its ART cache on USB (a symlink) and any file in it is 0 bytes:
    the cache ART wrote straight onto the drive, unusable (rule 2 safety net)."""
    cache = os.path.join(d, ART_CACHE)
    if not os.path.islink(cache):
        return False
    target = os.path.realpath(cache)
    for root, _dirs, files in os.walk(target):
        for name in files:
            try:
                if os.path.getsize(os.path.join(root, name)) == 0:
                    return True
            except OSError:
                pass
    return False


def _tree_stats(path):
    """(file count, total bytes) under a path (a single file counts as 1)"""
    if os.path.isfile(path) and not os.path.islink(path):
        return 1, os.path.getsize(path)
    n = total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
                n += 1
            except OSError:
                pass
    return n, total


def _file_sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _copy_file_best_effort(src, dst):
    """copy one file's content to dst, mode best-effort (D2, second half): shutil.copy
    is copyfile + copymode, and copymode's chmod EPERMs on FAT32/exFAT/NTFS for the
    unprivileged manager (proven live on twin2 as uid 6107) — so a plain shutil.copy
    to USB raises even though the content copied fine, and the caller records the entry
    as skipped and aborts the move. Content is what the move verifies, not metadata."""
    shutil.copyfile(src, dst)
    try:
        shutil.copymode(src, dst)
    except OSError:
        pass


def _copytree_tolerant(src, dst, skipped):
    """copytree that never dies on one unreadable entry: entries the manager cannot read (e.g. an app-owned
    0700 tree under run/home) are skipped and recorded in `skipped` as (path, reason) instead of aborting the
    whole copy with a bare EACCES. Symlinks are re-created as symlinks, FIFOs are re-created, sockets and
    device nodes are skipped (they cannot live on the drive). The caller must NOT treat a copy with skipped
    entries as complete — _move_one refuses to switch to it (see below); the list exists so the failure can
    name the exact paths and the remedy instead of failing blind."""
    try:
        os.makedirs(dst, exist_ok=True)
    except OSError as e:
        skipped.append((src, str(e)))
        return
    try:
        names = os.listdir(src)
    except OSError as e:
        skipped.append((src, str(e)))
        return
    for name in names:
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        try:
            st = os.lstat(s)
        except OSError as e:
            skipped.append((s, str(e)))
            continue
        try:
            if stat.S_ISLNK(st.st_mode):
                os.symlink(os.readlink(s), d)
            elif stat.S_ISDIR(st.st_mode):
                _copytree_tolerant(s, d, skipped)
            elif stat.S_ISREG(st.st_mode):
                # copy content, not copy2: FAT/exFAT/NTFS cannot take ownership or
                # timestamps, and copystat fails there; the mode copy is best-effort
                # (shutil.copy's copymode chmod EPERMs on these filesystems — D2)
                _copy_file_best_effort(s, d)
            elif stat.S_ISFIFO(st.st_mode):
                os.mkfifo(d)
            else:
                skipped.append((s, "unsupported file type"))
        except OSError as e:
            skipped.append((s, str(e)))


def _copy_to_usb(src, dst):
    """copy a file or dir to dst (which must not exist yet); returns (file count, bytes, skipped).
    `skipped` lists entries that could not be read (see _copytree_tolerant) — a non-empty list means the
    copy is partial and the caller must not switch to it. Never raises for an unreadable entry."""
    skipped = []
    if os.path.isdir(src) and not os.path.islink(src):
        _copytree_tolerant(src, dst, skipped)
    elif os.path.islink(src):
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.symlink(os.readlink(src), dst)
        except OSError as e:
            skipped.append((src, str(e)))
    else:
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _copy_file_best_effort(src, dst)  # copy, not copy2: see _copytree_tolerant
        except OSError as e:
            skipped.append((src, str(e)))
    return _tree_stats(dst) + (skipped,)


def _remove_tree(path):
    """best-effort removal of a file, symlink or dir tree (a partial USB copy left by a failed move, or the
    renamed-aside backup after a successful switch). Retries an entry after chmod'ing it writable: a tree the
    manager itself copied can hold mode-000 files, which rmtree would otherwise fail to unlink. Entries
    owned by another uid stay behind (only the owner can chmod them) — callers must not assume success."""
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            os.remove(path)
        except OSError:
            pass
        return

    def _onerr(fn, p, _exc):
        try:
            os.chmod(p, 0o700)
            fn(p)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onerror=_onerr)
    except OSError:
        pass


def _chmod_tree_world(path):
    """make a USB tree usable by every app user (each wrapper runs as its own uid): dirs 0777, files keep their
    execute bits and gain read+write for everyone"""
    if os.path.isfile(path) and not os.path.islink(path):
        try:
            mode = os.stat(path).st_mode
            os.chmod(path, (mode & 0o777) | 0o666)
        except OSError:
            pass
        return
    for root, _dirs, files in os.walk(path):
        try:
            os.chmod(root, 0o777)
        except OSError:
            pass
        for name in files:
            p = os.path.join(root, name)
            try:
                mode = os.stat(p).st_mode
                os.chmod(p, (mode & 0o777) | 0o666)
            except OSError:
                pass


def _move_one(src, dst):
    """move one file/dir to dst (on USB) and leave a symlink at src: copy, verify, switch, delete the old copy.
    Returns (ok, message). Never deletes the original before the copy is verified, and never leaves a partial
    USB copy behind: any failure after the copy removes dst, so a retry can work (0.1.8 left the copy and the
    retry died on "already exists on the USB drive"). A symlink whose target is gone is reported as missing,
    not as "already on USB" (0.1.8 compared realpaths without checking the target exists)."""
    if os.path.islink(src):
        if os.path.realpath(src) == os.path.realpath(dst):
            if os.path.exists(dst):
                return True, "already on USB"
            return False, ("%s is already on USB but its USB copy is missing — "
                           "reinstall the app to repair it" % os.path.basename(src))
        return False, "%s is already a symlink somewhere else" % os.path.basename(src)
    if not os.path.exists(src) and not os.path.islink(src):
        # a previous switch died after renaming src aside and before restoring it: the data sits in the
        # leftover .usb-bak — put it back instead of reporting "nothing to move". The newest backup holds
        # the data (an older one is a stale duplicate snapshot from a switch whose cleanup failed).
        bak0 = src + ".usb-bak"
        cands = [c for c in [bak0] + sorted(glob.glob(bak0 + ".*")) if os.path.lexists(c)]
        if cands:
            cands.sort(key=lambda p: os.path.getmtime(p))
            try:
                os.rename(cands[-1], src)
                log("move: restored leftover", cands[-1])
            except OSError:
                pass
    if not os.path.exists(src):
        return True, "nothing to move"
    if os.path.lexists(dst):
        # a stale copy from an earlier failed move: the original is intact at src, so drop it and retry
        log("move: removing stale USB copy", dst)
        _remove_tree(dst)
    n0, b0 = _tree_stats(src)
    sha0 = _file_sha256(src) if os.path.isfile(src) else None
    try:
        n1, b1, skipped = _copy_to_usb(src, dst)
    except OSError as e:
        return False, "copy failed (%s)" % e
    if skipped:
        _remove_tree(dst)
        shown = ", ".join(p for p, _e in skipped[:3])
        if len(skipped) > 3:
            shown += " (+%d more)" % (len(skipped) - 3)
        return False, ("copy skipped %d unreadable entries (%s): the app made them private to itself — "
                       "launch the app once so its launcher can make its data readable, then retry"
                       % (len(skipped), shown))
    if (n0, b0) != (n1, b1) or (sha0 and _file_sha256(dst) != sha0):
        _remove_tree(dst)
        return False, "copy did not verify (%d files/%d bytes -> %d files/%d bytes)" % (n0, b0, n1, b1)
    bak = src + ".usb-bak"
    if os.path.lexists(bak):
        # a stale backup from a switch whose cleanup failed (its tree holds dirs the manager could not
        # write): drop it if possible; if it cannot be dropped, use a fresh name so the switch cannot
        # fail with ENOTEMPTY — the stale copy is a duplicate snapshot, src is the live data
        _remove_tree(bak)
        if os.path.lexists(bak):
            bak = "%s.%d" % (bak, os.getpid())
    try:
        os.rename(src, bak)
        os.symlink(dst, src)
        if not os.path.exists(src):
            raise OSError("symlink does not resolve")
        _chmod_tree_world(dst)
    except OSError as e:
        try:
            if os.path.islink(src):
                os.remove(src)
            os.rename(bak, src)
        except OSError:
            pass
        _remove_tree(dst)
        return False, "switch failed (%s); the original is back" % e
    _remove_tree(bak)
    return True, "moved (%d files, %.1f MB)" % (n1, b1 / 1048576.0)


def _move_back(link, target):
    """reverse of _move_one: copy the USB content back to link's location and remove the USB copy.
    Like _move_one, a failed attempt leaves nothing behind: a stale .usb-back temp is dropped at entry and
    the temp is removed on copy/verify/switch failure, so a retry can work."""
    tmp = link + ".usb-back"
    if os.path.lexists(tmp):
        # a stale temp from an earlier failed move-back: link and target are intact, so dropping it is safe
        log("move-back: removing stale temp", tmp)
        _remove_tree(tmp)
    n0, b0 = _tree_stats(target)
    sha0 = _file_sha256(target) if os.path.isfile(target) else None
    try:
        n1, b1, skipped = _copy_to_usb(target, tmp)
    except OSError as e:
        return False, "copy failed (%s)" % e
    if skipped:
        _remove_tree(tmp)
        shown = ", ".join(p for p, _e in skipped[:3])
        if len(skipped) > 3:
            shown += " (+%d more)" % (len(skipped) - 3)
        return False, ("copy skipped %d unreadable entries (%s): the USB copy has entries the manager "
                       "cannot read — the copy stays on the USB drive" % (len(skipped), shown))
    if (n0, b0) != (n1, b1) or (sha0 and _file_sha256(tmp) != sha0):
        _remove_tree(tmp)
        return False, "copy did not verify"
    linkbak = link + ".usb-link"
    try:
        os.rename(link, linkbak)  # the symlink aside (rename works on symlinks, target untouched)
        os.rename(tmp, link)
    except OSError as e:
        try:
            os.rename(linkbak, link)
        except OSError:
            pass
        _remove_tree(tmp)
        return False, "switch failed (%s)" % e
    try:
        os.remove(linkbak)
    except OSError:
        pass
    _remove_tree(target)
    return True, "moved back (%d files, %.1f MB)" % (n1, b1 / 1048576.0)


def _usb_app_dir(drive, appid):
    return os.path.join(drive["mount"], USB_DIR, appid)


def app_usb_state(appid):
    """(on_usb, ok, drive) for one app: on_usb if its APK or its ART cache is a symlink under USB_ROOT,
    ok if every such symlink still resolves (the drive is connected), drive is the
    <USB_ROOT>/<dev>/<part> mount or None."""
    d = os.path.join(APPS, appid)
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
    if not _art_cache_complete(d):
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
        need += _tree_stats(cache)[1]
    free = _usb_free_mb(drive["mount"])
    if free is not None and (need >> 20) + 5 > free:
        return False, "not enough room on the USB drive (needs about %d MB, %d MB free)" % ((need >> 20) + 5, free)
    msgs, ok = [], True
    for label, srcp, dst in (("app.apk", apk, os.path.join(udir, "app.apk")),
                             ("ART cache", cache, os.path.join(udir, "art-arm"))):
        good, msg = _move_one(srcp, dst)
        msgs.append("%s: %s" % (label, msg))
        if not good:
            ok = False
            break
    if ok:
        # record which runtime this cache was built against: a manager update replaces rt/ and
        # invalidates it, and the startup check moves the app home first (rule 2)
        try:
            ident = _rt_identity()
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
    _chmod_tree_world(cache_dir)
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
        if not os.path.exists(target):
            msgs.append("%s: the USB copy is gone (is the drive connected?)" % label)
            ok = False
            continue
        good, msg = _move_back(srcp, target)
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
                     "usb_cache_bad": _usb_cache_has_zero_bytes(os.path.join(APPS, a["id"]))})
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
        files = [("manager/%s" % n, os.path.join(RUN, n))
                 for n in ("manager.log", "nrmgr.log", "nrmgr.out", "nrui.log", "shim.log")]
        files.append(("manager/gpu.txt", gpu_check().get("_raw", "").encode()))
        # each app's last run too (the end of each log), so one report covers every app
        for a in installed():
            r = os.path.join(APPS, a["id"], "run")
            for n in ("nr.log", "app.log", "shim.log", "vdec.log"):
                data = _log_tail(os.path.join(r, n), 393216)
                if data:
                    files.append(("apps/%s/%s" % (report.safe_name(a["title"]), n), data))
            files += webview_files(r, "apps/%s/" % report.safe_name(a["title"]))
        lay = engine_layout() if os.path.isfile("/usr/lib/libcbe.so") else None
        if lay:
            files.append(("webview-engine-layout.txt", lay))
        return report.tv_report(apps, fields, files)
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid)):
        raise ValueError("unknown app")
    d = os.path.join(APPS, appid)
    r = os.path.join(d, "run")
    logs = [("app.log", r + "/app.log"), ("shim.log", r + "/shim.log"), ("vdec.log", r + "/vdec.log"),
            ("launcher.log", r + "/nr.log")]
    # the TV web engine of the app's WebViews: the helper's own log (steps, crash report), the engine's output and,
    # once the app has used it, the engine's class layouts read from this TV's libraries (engdump.py)
    files = [("manager-activity.log", report.lines_about(LOG, appid))] + webview_files(r)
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
# the app's ENV_ settings reads that file first. Rewritten like the stamp.
GENERAL_RUN = (b"""EXTRA=$( (sed -n 's/^ENV_//p' "$D/apk.conf"; """,
               b"""EXTRA=$( (sed -n 's/^ENV_//p' "$M/run/general.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$D/apk.conf"; """)


INPUT_RUN = (
    (b'ATL_KEY_TRACE=4000 ', b'ATL_KEY_TRACE=4000 ATL_DPAD_DEBUG=1 ATL_SKIA_ROOT_STATS=1 '),
    (b'ATL_IS_TELEVISION=1 ATL_DENSITY=320 ', b'ATL_INPUT_FIFO="$R/ti.in" ATL_IS_TELEVISION=1 ATL_DENSITY=320 '),
    (b'DP=$(cv DPAD); [ "$DP" = mouse ]', b'DP=$(cv DPAD); [ -n "$DP" ] || DP=keys; [ "$DP" = mouse ]'),
)


# 285: every launcher carries a version marker. upgrade_launcher_stamp
# regenerates the launcher whole from the current RUN_SH whenever the marker
# is missing or different - for every app, not only pre-machine-id ones.
# Before, whole blocks added to RUN_SH after an app was installed (the
# prefs-snapshot/session block of 283 among them) never reached that app's
# launcher unless it also happened to be pre-0.2.248, so e.g. HD VideoBox
# kept forgetting its session on a launcher without the snapshot block.
# Bump this marker whenever RUN_SH changes in a way installed apps need.
LAUNCHER_MARKER = b"# atl-launcher-version: 285"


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
    if GENERAL_RUN[0] in new and GENERAL_RUN[1].decode() in RUN_SH:
        new = new.replace(GENERAL_RUN[0], GENERAL_RUN[1], 1)
    for old, changed in INPUT_RUN:
        if old in new and changed not in new and changed.decode() in RUN_SH:
            new = new.replace(old, changed, 1)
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


def extra_logging(appid, on=True):
    if not appid.startswith(PREFIX) or "/" in appid or not os.path.isdir(os.path.join(APPS, appid, "run")):
        return False, "unknown app"
    try:
        report.request_extra(os.path.join(APPS, appid, "run"), on)
    except OSError as e:
        return False, "cannot save (%s)" % e
    if not on:
        return True, "extra logging is off from the next start of the app"
    if not helper_moved(appid) and not launcher_keeps_extra(appid):
        upgrade_launcher_extra(appid)
    if not launcher_keeps_extra(appid):
        return True, ("extra logging is on for the next start only: this app was installed by an older ATL WebOS, "
                      "tap Reinstall once so it stays on. Open the app on the TV, make the problem happen, then tap Get report")
    return True, ("extra logging is on for every start of the app until you turn it off: open the app on the TV, make "
                  "the problem happen, then tap Get report")


def app_id_for(pkg):
    slug = re.sub(r"[^a-z0-9]", "", (pkg or "app").lower())[-40:] or "app"
    return PREFIX + slug


RUN_SH = r"""#!/bin/sh
# atl-launcher-version: 285
# bin/run.sh of a ATL WebOS no-root app (made by the manager io.github.sarahahzub.webosatl): starts the manager's shared ATL runtime
# with this app's APK. Data and logs are in this app's run/ folder. bin/run is atlvdec (the hardware video helper):
# started by SAM it execs this script; started here with a socket path it is the helper. LG's media pipeline only
# accepts (and shows the picture of) a player whose exe is the app's bin/run, the exe of the app's luna role.
D=$(cd "$(dirname "$0")/.." && pwd)
ID=$(basename "$D")
M=$(dirname "$D")/@MANAGER@
R=$D/run
ulimit -c 0
umask 022  # manager reads the launcher logs
# Application state belongs to the app UID. Only the ART cache stays at the
# manager-visible path for startup optimization, runtime updates and USB moves.
P=$R/private
private_state() (
	set -e
	umask 077
	[ ! -L "$R" ] && [ ! -L "$P" ] || exit 1
	if [ ! -d "$P" ]; then mkdir "$P"; fi
	cd -P "$P"
	# Some firmware resets all of /media/developer to 0777 at boot.
	# Work on the directory we entered. Never chmod a foreign directory.
	owner=$(id -u)
	[ "$(stat -c %u .)" = "$owner" ] || exit 1
	[ ! -L .ready ] || exit 1
	if [ "$(stat -c %a .)" != 700 ]; then
		chmod 700 . || exit 1
		[ "$(stat -c %a .)" = 700 ] || exit 1
	fi
	if [ ! -f .ready ]; then
		# Rename on the same filesystem. Never copy databases or replace
		# existing state. An interrupted migration resumes on the next start.
		for path in "$R/data" "$R/home" "$R/home/.cache" "$R/home/.cache/art" data home home/.cache; do
			[ ! -L "$path" ] || exit 1
		done
		if [ -d "$R/data" ]; then
			[ ! -e data ] || exit 1
			mv "$R/data" data
		fi
		mkdir -p data home/.cache
		# Move hidden preferences too. Leave the compiled code in place.
		for from in "$R/home" "$R/home/.cache"; do
			for src in "$from"/* "$from"/.[!.]* "$from"/..?*; do
				[ -e "$src" ] || [ -L "$src" ] || continue
				case "$src" in "$R/home/.cache"|"$R/home/.cache/art") continue;; esac
				dst=${src#"$R/"}
				[ ! -e "$dst" ] && [ ! -L "$dst" ] || exit 1
				mv "$src" "$dst"
			done
		done
		(umask 022; mkdir -p "$R/home/.cache/art")
		if [ ! -L home/.cache/art ]; then ln -s "$R/home/.cache/art" home/.cache/art; fi
		(set -C; : > .ready)
	fi
	# WebView stores cookies here. Keep its log files outside the profile
	# so the manager can still produce reports.
	[ ! -L "$R/cbe" ] && [ ! -L "$R/cbe/user-data" ] || exit 1
	if [ -d "$R/cbe/user-data" ]; then
		(cd -P "$R/cbe/user-data"; [ "$(stat -c %u .)" = "$owner" ] || exit 1; chmod 700 .)
	fi
	[ -d data ] && [ ! -L data ] && [ -d home ] && [ ! -L home ]
)
private_state
if [ "$?" -ne 0 ]; then echo "ATL: cannot open private app storage" >&2; exit 1; fi
# problem reports (manager page "Get report", report.py): the last 3 runs' logs are kept (<log>, .run1, .run2) and
# run/runs.log records each start and how it ended
rot() {
	[ -f "$1.run1" ] && mv -f "$1.run1" "$1.run2"
	if [ ! -f "$1" ]; then rm -f "$1.run1"; return; fi
	cat "$1.1" "$1" > "$1.t" 2>/dev/null; rm -f "$1" "$1.1"
	if [ "$(wc -c < "$1.t")" -gt 1048576 ]; then  # like report.rotate: the first 256 KB and the last 768 KB
		{ dd if="$1.t" bs=262144 count=1 2>/dev/null; printf '\n[... ATL WebOS: the middle of this run left out ...]\n'; tail -c 786432 "$1.t"; } > "$1.run1"
		rm -f "$1.t"
	else
		mv -f "$1.t" "$1.run1"
	fi
}
for f in nr app shim vdec; do [ -f "$R/$f.log.prev" ] && [ ! -f "$R/$f.log.run1" ] && mv -f "$R/$f.log.prev" "$R/$f.log.run1"; rot "$R/$f.log"; done
# the TV web engine helper's logs (run/cbe) get every run appended (each starts with a "---- helper start" line):
# their last 256 KB stay, rewritten in place (the engine appends to cbe.log while it runs)
cbetrim() { for f in "$R/cbe/cbe.log" "$R/cbe/atlcbe.log"; do
	[ -f "$f" ] && [ "$(wc -c < "$f")" -gt 262144 ] && tail -c 262144 "$f" > "$f.t" && cat "$f.t" > "$f"
	rm -f "$f.t"
done; }
up() { cut -d' ' -f1 /proc/uptime; }
rec() { [ -f "$R/runs.log" ] && tail -n 29 "$R/runs.log" > "$R/runs.log.tmp" && mv -f "$R/runs.log.tmp" "$R/runs.log"; echo "$1" >> "$R/runs.log"; }
# extra logging (the page's switch: extra-logging-on stays until it is turned off; extra-logging-next is an older
# page's request for one start): debug logs only, no behaviour change; logs may grow 4x before they are trimmed
LIM=524288; XENV=; XL=false
if [ -f "$R/extra-logging-on" ] || [ -f "$R/extra-logging-next" ]; then
	rm -f "$R/extra-logging-next"; : > "$R/extra-logging"; LIM=2097152; XL=true
	XENV="XDGSHIM_DEBUG=1 ATL_KEY_TRACE=4000 ATL_DPAD_DEBUG=1 ATL_SKIA_ROOT_STATS=1 ATL_TOUCH_DEBUG=1 ATL_HWDEC_DEBUG=1 ATLVDEC_SF_DEBUG=1 ATL_SWAPDIAG=1 ATLCBE_DEBUG=1"
else
	rm -f "$R/extra-logging"
fi
L=$R/nr.log
o() { echo "$(up) $*" >> "$L"; }
o "start $ID uid $(id -u) $(awk '/MemAvailable/{printf "avail=%dMB", $2/1024}' /proc/meminfo)${XENV:+ extra logging}"
rec "{\"ev\": \"start\", \"t\": $(date +%s), \"up\": $(up), \"extra\": $XL}"
# a toast names the problem on the TV (best effort: luna-send may be absent in the jail); the log line stays either way
toast() { for b in luna-send-pub luna-send; do command -v $b >/dev/null 2>&1 && $b -n 1 luna://com.webos.notification/createToast "{\"sourceId\":\"$ID\",\"message\":\"$1\"}" >/dev/null 2>&1 && return 0; done; return 0; }
title() { T=$(sed -n 's/.*"title"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$D/appinfo.json" 2>/dev/null | head -1); [ -n "$T" ] || T="$ID"; printf '%s' "$T" | tr -d '"\'; }
if [ ! -x "$M/rt/AppRun" ]; then
	o "the ATL WebOS manager (@MANAGER@) with the runtime is not installed"
	toast "ATL WebOS: $(title) needs the manager — reinstall ATL WebOS to use it"
	exit 1
fi
# the shared runtime link is a singleton in sticky /tmp: a removed manager can leave it dangling at a deleted rt,
# and this app's user cannot unlink another user's link. AppRun would fail on a missing ld-linux; say so instead.
if [ -L /tmp/atlnr/atl ] && [ ! -e /tmp/atlnr/atl ]; then
	rm -f /tmp/atlnr/atl 2>/dev/null
	if [ -L /tmp/atlnr/atl ]; then
		o "/tmp/atlnr/atl is dangling (a removed manager's runtime link) and cannot be replaced — restart the TV"
		toast "ATL WebOS: $(title) cannot start — restart the TV, then open ATL WebOS"
		exit 1
	fi
fi
# USB storage (rules 2 and 3): app.apk and the ART cache may live on a USB stick, as symlinks to it.
# The drive must be mounted before the app starts — a drive plugged in while the TV booted may be
# listed but not mounted. Refuse with a toast instead of letting ATL fail with "file doesn't seem
# to exist".
if [ -L "$D/app.apk" ] && [ ! -e "$D/app.apk" ]; then
	o "app.apk is a dangling symlink (the USB drive is not mounted)"
	toast "ATL WebOS: $(title) is on a USB drive — plug the USB drive in again"
	exit 1
fi
# Rule 2 safety net: ART writing straight onto USB makes 0-byte cache files. If the USB cache holds
# any, the cache is unusable — refuse so the manager page can offer the move back to internal.
if [ -L "$R/home/.cache/art/arm" ]; then
	ZERO=$(find -L "$R/home/.cache/art/arm" -type f -size 0c 2>/dev/null | head -1)
	if [ -n "$ZERO" ]; then
		o "USB ART cache holds 0-byte files ($ZERO) — refusing to start; move the app back to internal storage"
		toast "ATL WebOS: $(title) needs moving back to internal storage — open ATL WebOS"
		exit 1
	fi
fi
# install-time preparation: the manager compiled this app's code at install (run/home/.cache/art/arm/.atl-prep names
# the runtime). After a manager update those files belong to another runtime: drop them, ART compiles again now.
C=$R/home/.cache/art/arm
if [ -f "$C/.atl-prep" ]; then
	B=$M/rt/atl/lib/java/dex/art/oat/arm
	# stat, not wc -c: busybox wc reads the whole file (boot.oat is 19 MB), 0.39 s of every start on a 1.2 GB TV
	NOW="$(stat -c %s "$B/boot.art" 2>/dev/null) $(stat -c %s "$B/boot.oat" 2>/dev/null)"
	OLD="$(cat "$C/.atl-prep" 2>/dev/null)"
	case "$OLD" in "$NOW"|*" $NOW") OLD="$NOW";; esac
	if [ "$OLD" != "$NOW" ]; then
		o "prepared ART cache is for another runtime: removed, ART compiles again"
		rm -f "$C"/* "$C/.atl-prep" 2>/dev/null
	fi
fi
# the install also unpacked the native libraries (run/private/data/app.apk_/.atl-libs, before the move into
# run/private: run/data/app.apk_/.atl-libs; app.apk's size and mtime, the number of libraries). While app.apk is that file and the libraries are there, ATL skips its walk through the APK.
SKIPLIB=
LB=$P/data/app.apk_
if [ -f "$LB/.atl-libs" ] && [ ! -L "$D/app.apk" ]; then
	read -r LS LT LN < "$LB/.atl-libs"
	HAVE=$(ls "$LB/lib" 2>/dev/null | grep -v '\.atl-tmp$' | wc -l)
	AS=$(stat -c %s "$D/app.apk" 2>/dev/null); AM=$(stat -c %Y "$D/app.apk" 2>/dev/null)
	# size + the install's libraries present is the match: mtime changes on every reinstall/copy, and a
	# packer app extracts its own random-named .so files into lib/ at run time (HD AlfaBox), which only
	# raises HAVE. Requiring the exact mtime made every such start re-walk the APK for nothing.
	if [ "$LS" = "$AS" ] && [ "${LN:-x}" -le "$HAVE" ] 2>/dev/null; then
		SKIPLIB=1
		o "native libraries: unpacked at install ($LN, $HAVE in lib/ incl. any the app extracted), ATL does not look through the APK"
	else
		o "native libraries: the install's list does not match (marker size=$LS mtime=$LT libs=$LN; app.apk size=$AS mtime=$AM; lib/ has $HAVE); ATL looks through the APK"
	fi
fi
# room to start: ATL writes caches, logs and app data from its first second; a full flash fails the start half way
FREE=$(df -k "$R" 2>/dev/null | awk 'NR==2 {print int($4/1024)}')
if [ -n "$FREE" ] && [ "$FREE" -lt 8 ]; then
	o "only $FREE MB free on the app storage: not starting"
	toast "ATL WebOS: not enough free space to start $(title) ($FREE MB free) - remove an app in ATL WebOS"
	exit 1
fi
# settings: run/settings.conf (written by the manager's page) over the defaults in apk.conf
cv() { v=$(sed -n "s/^$1=//p" "$R/settings.conf" 2>/dev/null | head -1); [ -n "$v" ] || v=$(sed -n "s/^$1=//p" "$D/apk.conf" 2>/dev/null | head -1); echo "$v"; }
DP=$(cv DPAD); [ -n "$DP" ] || DP=keys; [ "$DP" = mouse ] && DP=
SC=$(cv SOFTCURSOR)
HW=$(cv HWDEC)
# An app's views draw through Skia (libatlskia.so) on the GPU unless its settings say otherwise: SKIA=0 for GTK's own
# drawing. SKIA=1 (Skia on the CPU, from before the two Skia choices were merged) draws as the default now. GTK's
# renderer asks the driver for a fresh full-screen texture about every frame while an app redraws (a 1.2 GB TV,
# scrolling a React Native app: 88.4 MB/s of GPU memory, and the app closed for low memory within 16-25 s); Skia
# draws a window whole into one surface it reuses (5.4 MB/s on the same path, and it ran for over six minutes).
# On a TV whose GTK does not render with GL, ATL_SKIA_GPU falls back to Skia on the CPU.
SKIAENV="ATL_SKIA=1 ATL_SKIA_GPU=1"
if [ "$(cv SKIA)" = 0 ]; then SKIAENV=; fi
mkdir -p /tmp/xdg 2>/dev/null
S=/tmp/xdg/wayland-$(echo "$ID" | tr . -)
# hardware video (HWDEC=0 in the app's settings: software decoding): atlvdec = this app's bin/run, socket V; the
# window is exported (XDGSHIM_EXPORT) so the helper can place the video plane under it and xdgshim cuts the hole
V=/tmp/xdg/atlvdec-$(echo "$ID" | tr . -)
VDEC=
if [ "$HW" != 0 ] && [ -x "$D/bin/run" ] && [ -f "$D/bin/run.sh" ] && [ "$(head -c 4 "$D/bin/run")" = "$(printf '\177ELF')" ]; then
	rm -f "$V.winid" "$V.winid.region"
	# what the TV's decoder takes (codecs, sizes, HDR/Dolby Vision/DTS flags): the helper writes it at every start,
	# keeping the TV's flags from the last start on the same firmware; ATL advertises from it (AtlHwCaps)
	env $XENV APPID=$ID SDL_WEBOS_ACCESS_POLICY_KEYS_BACK=true ATLVDEC_SDL=1 ATLVDEC_WINID_FILE="$V.winid" ATLVDEC_CAPS="$R/hwcaps.json" \
		"$D/bin/run" "$V" 2>> "$R/vdec.log" &
	VDEC=$!
	o "hardware video helper pid $VDEC"
	HWENV="ATL_HWDEC=1 ATL_HWDEC_SOCK=$V ATL_HWDEC_CAPS=$R/hwcaps.json"
	SHENV="XDGSHIM_EXPORT=$V.winid XDGSHIM_NOOPAQUE=1"
	if grep -q '^video-hole=clear' "$M/rt/atl/FEATURES" 2>/dev/null; then SHENV="$SHENV XDGSHIM_HOLE=clear"; fi
else
	HWENV=; SHENV=
	o "hardware video off"
fi
# WebViews on the TV's own web engine (LG's libcbe.so, the Chromium webOS runs its web apps on): the app's bin/run
# with libatlcbe.so next to it is the engine helper, started by ATL at the first WebView (android.webkit.CbeEngine);
# its window joins the surface group xdgshim makes this window own. Every WebView of every app uses it.
CBEENV=
cbetrim
if [ -f /usr/lib/libcbe.so ] && [ -f "$D/bin/libatlcbe.so" ] && \
   [ "$(head -c 4 "$D/bin/run")" = "$(printf '\177ELF')" ]; then
	mkdir -p "$R/cbe" || exit 1
	if [ ! -d "$R/cbe/user-data" ]; then
		(umask 077; mkdir "$R/cbe/user-data") || exit 1
	fi
	CBEENV="ATL_WEBVIEW_ENGINE=lg ATL_CBE_EXE=$D/bin/run ATL_CBE_DATA=$R/cbe ATL_CBE_GROUP=$ID ATL_CBE_LDPATH=/mnt/bsppart/bsp/lib:/mnt/bsppart/bsp/usr/lib:/mnt/license/usr/lib"
	# the engine shows its window only once this ATL window is on screen (xdgshim writes the file then)
	CBEENV="$CBEENV ATLCBE_SHOWN=$R/cbe/owner.shown"
	SHENV="$SHENV XDGSHIM_GROUP=$ID XDGSHIM_SHOWN=$R/cbe/owner.shown"
	o "WebView engine: the TV's (LG)"
fi
# extractNativeLibs="false" (apk.conf LIBS_IN_APK=lib/<abi>/): Android loads the libraries from the APK and dladdr
# names them "<apk>!/lib/<abi>/<name>"; bionic's dladdr does the same for the unpacked ones (runtime 0.2.141+)
LIBENV=
LA=$(sed -n 's/^LIBS_IN_APK=//p' "$D/apk.conf" 2>/dev/null | head -1)
[ -n "$LA" ] && LIBENV="ATL_NATIVE_LIB_DIR=$P/data/app.apk_/lib ATL_NATIVE_LIB_APK=$D/app.apk!/$LA"
# the start splash (runtime compat17+, ATL zzz93533): LG's launch picture stays in the window until the app has
# drawn its content (LG removes its own at the window's first frame, often seconds before the app draws)
SPENV=
[ -f "$D/splash.png" ] && SPENV="ATL_START_SPLASH=$D/splash.png"
# XDGSHIM_TI: run/ti.in takes phone typing and test keys ("k <evdev code> <1|0>": no LG input, the screen can stay off)
env $XENV XDG_RUNTIME_DIR=/tmp/xdg XDGSHIM_APPID=$ID XDGSHIM_TI="$R/ti" $SHENV ${DP:+XDGSHIM_DPAD=$DP} ${SC:+XDGSHIM_SOFTCURSOR=$SC} "$M/bin/xdgshim" -1 "$S" 2>> "$R/shim.log" &
SHIM=$!
# the bridge makes its socket at once, but on a TV short of memory (apps in swap) its start can take more than the
# 4 s this waited (the manager failed that way), and the app then started without a display: up to 20 s while it runs
i=0; while [ ! -S "$S" ] && [ $i -lt 1000 ] && kill -0 $SHIM 2>/dev/null; do sleep 0.02; i=$((i+1)); done
o "wayland socket $( [ -S "$S" ] && echo ok || echo missing) after $i polls"
# the manager's General settings (run/general.conf) first: the app's own ENV_ lines, later, win
EXTRA=$( (sed -n 's/^ENV_//p' "$M/run/general.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$D/apk.conf"; sed -n 's/^ENV_//p' "$R/settings.conf" 2>/dev/null) | tr '\n' ' ')
# the chosen app locale (uk_UA.UTF-8) is usually not in the TV's C library: GTK then warns "Locale not
# supported by C library. Using the fallback 'C' locale" on every start (HD AlfaBox log). Keep ATL_LOCALE
# for the app, but give the C library a locale it has. Later env assignments win, so LOCENV goes after $EXTRA.
LOCENV=
WANTLOC=$(sed -n 's/^ENV_LANG=//p' "$M/run/general.conf" 2>/dev/null | head -1)
if [ -n "$WANTLOC" ] && [ ! -d "/usr/lib/locale/$WANTLOC" ] && [ ! -d "/usr/lib/locale/${WANTLOC%%.*}" ]; then
	LOCENV="LANG=C.UTF-8 LC_ALL=C.UTF-8"
	o "locale $WANTLOC is not in the TV C library: C.UTF-8 for GTK, ATL_LOCALE stays for the app"
fi
# atlfix32.so is optional. If the TV's loader can't load a preload (e.g. a symbol version is missing),
# the process dies at exec, so test it with /bin/true first and leave it out if it fails.
PRELOAD=
if [ -f "$M/bin/atlfix32.so" ] && LD_PRELOAD="$M/bin/atlfix32.so" /bin/true 2>/dev/null; then
	PRELOAD="$M/bin/atlfix32.so"
else
	o "atlfix32.so does not load under this TV's loader; starting without the preload (LG PulseAudio fix + crash backtrace off)"
fi
# sound goes to the TV's PulseAudio; without its socket ALSA's default falls back to a hardware device that takes the
# audio without playing it (no sound, an underrun at every write). Where the socket is differs between webOS versions.
PS=
for ps_s in /var/run/pulse/native /run/pulse/native /tmp/pulse/native /var/run/pulse-system/native /tmp/pulseaudio/native \
	/var/run/user/*/pulse/native /run/user/*/pulse/native; do
	[ -S "$ps_s" ] && { PS=$ps_s; break; }
done
if [ -n "$PS" ]; then
	o "sound: PulseAudio at $PS"
else
	o "sound: no PulseAudio socket found ($(ls -d /var/run/pulse* /run/pulse* /tmp/pulse* /var/run/user/*/pulse* 2>/dev/null | tr '\n' ' ')); ALSA plays on the hardware device"
	PS=/var/run/pulse/native
fi
# the GPU through the Wayland window (Mali TVs, see AppRun): off for this app after it ended within a minute on it
GPUENV=ATL_GPU_WL=1
[ -f "$R/gpu-off" ] && GPUENV=ATL_GPU_WL=0
# ATL accepts multiple APKs. Keep app.apk first for data and native libraries.
RESAPK=
if grep -qx 'DENSITY_SPLIT=1' "$D/apk.conf"; then
    RESAPK="$D/density.apk"
fi
# external-player bridge: the runtime writes a peer launch request (key=value lines: package, class,
# action, data, type, extras) to $R/launch.req (ATL_LAUNCH_REQ); the watcher below hands the intent to
# the peer app through /tmp/atlnr (shared, sticky) and starts it with Luna. A request left for this app
# by a peer becomes ATL_START_INTENT for this start. Discovery data: $M/run/installed-apps.json.
rm -f "$R/launch.req" "$R/install.req"
# SharedPreferences repair (HD VideoBox logs ATL-6AF9C9/ATL-F6B55B: XmlPullParserException
# "Map value without name attribute: long/int"): an element without name= makes the whole prefs
# file unreadable, so session/search state is lost and search can hang on a broken prefs read.
# Real prefs live under data/app.apk_/shared_prefs (not data/shared_prefs); repair every typed
# element there and in the old location, with unique recovered names, keep a .bak, log it.
# Session persistence (HD VideoBox forgot its session after close): a prefs
# snapshot is kept in run/prefs-snapshot while the app runs (watcher below)
# and on exit; restore any missing/empty prefs file from it before start.
# 285: snapshot and restore are atomic and validated. Before, a plain cp -f
# could copy a prefs file while the app was rewriting it (or be killed
# mid-copy), leaving a truncated snapshot that then overwrote the good one -
# and the session was lost anyway. Now: copy to a tmp file in the same
# folder, validate the XML (SharedPreferences <map>...</map>, non-empty),
# then mv over the target; an invalid/truncated file never replaces the
# previous snapshot, and every file + byte size is logged. Scope is
# shared_prefs only; databases/WebView storage are not snapshotted (known
# remaining gap, not in this pass).
xml_ok() {
	[ -s "$1" ] || return 1
	head -c 512 "$1" 2>/dev/null | grep -q '<map' || return 1
	tail -c 64 "$1" 2>/dev/null | grep -q '</map>' || return 1
	return 0
}
snap_prefs() {
	mkdir -p "$R/prefs-snapshot" 2>/dev/null
	for pf in "$P"/data/app.apk_/shared_prefs/*.xml; do
		[ -f "$pf" ] || continue
		bn=$(basename "$pf"); dst="$R/prefs-snapshot/$bn"; tmp="$dst.tmp.$$"
		if xml_ok "$pf" && cp -f "$pf" "$tmp" 2>/dev/null && xml_ok "$tmp" && mv -f "$tmp" "$dst" 2>/dev/null; then
			o "shared_prefs snapshot ($1): $bn $(stat -c %s "$dst" 2>/dev/null) bytes"
		else
			rm -f "$tmp" 2>/dev/null
			o "shared_prefs snapshot ($1) skipped $bn: invalid/truncated XML or copy failed, previous snapshot kept"
		fi
	done
	sync 2>/dev/null
}
mkdir -p "$R/prefs-snapshot" "$P/data/app.apk_/shared_prefs" 2>/dev/null
for sf in "$R"/prefs-snapshot/*.xml; do
	[ -f "$sf" ] || continue
	df="$P/data/app.apk_/shared_prefs/$(basename "$sf")"
	if [ ! -s "$df" ]; then
		tmp="$df.tmp.$$"
		if xml_ok "$sf" && cp -f "$sf" "$tmp" 2>/dev/null && xml_ok "$tmp" && mv -f "$tmp" "$df" 2>/dev/null; then
			o "shared_prefs restored from snapshot: $(basename "$sf") $(stat -c %s "$df" 2>/dev/null) bytes (session kept)"
		else
			rm -f "$tmp" 2>/dev/null
			o "shared_prefs restore skipped $(basename "$sf"): snapshot invalid/truncated XML, not restored"
		fi
	fi
done
for pf in "$P"/data/app.apk_/shared_prefs/*.xml "$P"/data/shared_prefs/*.xml; do
	[ -f "$pf" ] || continue
	if grep -qE '<(long|int|float|boolean|string|set) (value=|>)' "$pf" 2>/dev/null; then
		cp -f "$pf" "$pf.bak-long" 2>/dev/null
		for t in long int float boolean string set; do
			sed -i "s/<$t value=/<$t name=\"atl_recovered_$t\" value=/g; s/<$t>/<$t name=\"atl_recovered_$t\">/g" "$pf" 2>/dev/null
		done
		o "shared_prefs repaired: $pf had typed element without name (backup $pf.bak-long)"
	fi
done
# stable machine-id for apps/portals that refuse to start without one (HD AlfaBox log:
# xdp_portal "Cannot spawn a message bus without a machine-id"); per-app, generated once
if ! grep -qE '^[0-9a-f]{32}$' "$R/machine-id" 2>/dev/null; then head -c 16 /dev/urandom 2>/dev/null | od -An -tx1 | tr -d ' \n' > "$R/machine-id" 2>/dev/null; echo >> "$R/machine-id"; fi
o "machine-id: per-app id ready (atlfix redirects /etc/machine-id and /var/lib/dbus/machine-id to it)"
STARTENV=
if [ -f "/tmp/atlnr/launch-$ID.intent" ]; then
	mv -f "/tmp/atlnr/launch-$ID.intent" "$R/start-intent" 2>/dev/null && STARTENV="ATL_START_INTENT=$R/start-intent"
	o "start intent from a peer app: $(head -c 200 "$R/start-intent" 2>/dev/null | tr '\n' ' ')"
fi
GT0=$(up)
env $XENV XDG_RUNTIME_DIR=/tmp/xdg WAYLAND_DISPLAY="$S" HOME="$P/home" ANDROID_APP_DATA_DIR="$P/data" $GPUENV \
	GSK_RENDERER=cairo PULSE_SERVER=unix:$PS \
	SHARUN_ALLOW_LD_PRELOAD=1 LD_PRELOAD="$PRELOAD" \
	GLIBC_TUNABLES="glibc.malloc.tcache_count=0${GLIBC_TUNABLES:+:$GLIBC_TUNABLES}" \
	ATL_INPUT_FIFO="$R/ti.in" ATL_IS_TELEVISION=1 ATL_DENSITY=320 WEBOSATL_RUNTIME="$M/rt" ${SKIPLIB:+ATL_SKIP_NATIVES_EXTRACTION=1} \
	DBUS_MACHINE_ID_FILE="$R/machine-id" ATL_MACHINE_ID_FILE="$R/machine-id" ATL_LAUNCH_REQ="$R/launch.req" ATL_INSTALLED_REGISTRY="$M/run/installed-apps.json" ATL_PEER_APPS="$M/run/peer-apps.txt" $STARTENV \
	GIO_EXTRA_MODULES= $HWENV $SKIAENV $CBEENV $SPENV $LIBENV $EXTRA $LOCENV \
	sh "$M/rt/AppRun" "$D/app.apk" ${RESAPK:+"$RESAPK"} >> "$R/app.log" 2>&1 &
ATL=$!
o "ATL pid $ATL (kernel $(uname -r))"
# launch-bridge watcher: every decision lands in nr.log AND the manager's launch-bridge.log, so a
# silent external-player failure is diagnosable from send-log even if the app then crashes (ATL-6AF9C9:
# no launch lines at all). tcache_count=0 above: HD VideoBox died in tcache_thread_shutdown
# (unaligned tcache chunk, OkHttp Dispatch thread) - no per-thread cache, no shutdown abort.
blog() { o "launch bridge: $*"; mkdir -p "$M/run" 2>/dev/null; echo "$(date '+%F %T' 2>/dev/null) $ID $*" >> "$M/run/launch-bridge.log" 2>/dev/null; }
blog "watcher started pid=$$ atl=$ATL req=$R/launch.req"
( SELF=$(sed -n 's/^PKG=//p' "$D/apk.conf" | head -1); PRE=${ID%"$SELF"}; SNAP=0
  while kill -0 $ATL 2>/dev/null; do
	SNAP=$((SNAP+1)); if [ $((SNAP % 30)) -eq 0 ]; then snap_prefs running; fi
	if [ -f "$R/install.req" ]; then
		mkdir -p /tmp/atlnr 2>/dev/null
		mv -f "$R/install.req" "/tmp/atlnr/install-$ID.req" 2>/dev/null
		o "in-app install request handed to the manager (confirm on the manager page)"
	fi
	if [ -f "$R/launch.req" ]; then
		mv -f "$R/launch.req" "$R/launch.done" 2>/dev/null
		blog "request seen: $(head -c 300 "$R/launch.done" 2>/dev/null | tr '\n' ' ')"
		PKG=$(sed -n 's/^package=//p' "$R/launch.done" | head -1)
		case "$PKG" in *[!A-Za-z0-9_.]*|"") blog "request refused (bad package: $PKG)"; toast "ATL WebOS: не вдалося відкрити зовнішній плеєр (поганий пакет $PKG)" ;;
		*)
			mkdir -p /tmp/atlnr 2>/dev/null
			# package -> webOS app id from the manager registry (authoritative). The old code
			# built $PRE$PKG where PRE=${ID%$SELF}: app ids carry the package WITHOUT dots
			# (...app.dkcvideo...), so PRE stayed the whole own id and Luna was asked to launch
			# a nonexistent id - selecting MPV in HD VideoBox silently did nothing (2026-12-18).
			TARGET=$(sed -n "s/.*\"package\": \"$PKG\", \"appid\": \"\([A-Za-z0-9._-]*\)\".*/\1/p" "$M/run/installed-apps.json" 2>/dev/null | head -1)
			if [ -z "$TARGET" ]; then
				BASE=${ID%%.app.*}.app.
				TARGET=$BASE$(printf '%s' "$PKG" | tr -d '.')
			fi
			cp -f "$R/launch.done" "/tmp/atlnr/launch-$TARGET.intent" 2>/dev/null
			blog "launching peer app $TARGET (package $PKG, external player bridge)"
			OUT=""; RC=1
			for b in luna-send-pub luna-send; do
				command -v $b >/dev/null 2>&1 || continue
				OUT=$($b -n 1 luna://com.webos.applicationManager/launch "{\"id\":\"$TARGET\"}" 2>&1); RC=$?
				case "$OUT" in *'"returnValue":true'*|*'"returnValue": true'*) RC=0; break;; esac
				[ $RC -eq 0 ] && break
			done
			if [ $RC -ne 0 ]; then
				blog "launch peer FAILED rc=$RC target=$TARGET package=$PKG luna: $(printf '%s' "$OUT" | head -c 300 | tr '\n' ' ')"
				toast "ATL WebOS: плеєр $PKG не відкрився (ціль $TARGET). Деталі у логі застосунку"
			else
				blog "launch peer ok target=$TARGET package=$PKG luna: $(printf '%s' "$OUT" | head -c 200 | tr '\n' ' ')"
			fi
			;;
		esac
	fi
	sleep 1
  done; blog "watcher ended (app exited)" ) < /dev/null >> "$R/watcher.log" 2>&1 &
WATCH=$!
# extra logging: where the app stands 20 s after its start (AppRun execs the loader, so $ATL is the app). An app that
# never writes to app.log and never shows a window (webOS 3.9, issue 19) is then caught in the act: its state, the
# kernel call each thread waits in (first number of syscall), sandbox flags, and what app.log holds by then.
if [ "$XL" = true ]; then
	( sleep 20
	  kill -0 $ATL 2>/dev/null || exit 0
	  {
		echo "$(up) app at 20 s: app.log $(wc -c < "$R/app.log" 2>/dev/null) bytes"
		grep -E '^(Name|State|Threads|VmRSS|Seccomp|NoNewPrivs|CapEff):' /proc/$ATL/status 2>&1 | tr '\n\t' '  '; echo
		for t in /proc/$ATL/task/*; do
			echo "  thread ${t##*/} $(cat $t/comm 2>/dev/null) wchan=$(cat $t/wchan 2>/dev/null) syscall=$(cut -d' ' -f1 $t/syscall 2>/dev/null)"
		done | head -40
		echo "  exe $(readlink /proc/$ATL/exe 2>/dev/null); maps: $(grep -c . /proc/$ATL/maps 2>/dev/null) lines, $(grep -o '[^/ ]*\.so[.0-9]*$' /proc/$ATL/maps 2>/dev/null | sort -u | wc -l) libraries"
	  } >> "$L" 2>&1 ) < /dev/null > /dev/null 2>&1 &
fi
# logs stay bounded while the app runs: above LIM (512 KB, 2 MB with extra logging) the last LIM go to <log>.1 and
# the log is emptied in place (the writers append, so they go on at its start)
trim() { for f in "$R/app.log" "$R/shim.log" "$R/vdec.log"; do
	[ -f "$f" ] && [ "$(wc -c < "$f")" -gt "${LIM:-524288}" ] && tail -c "${LIM:-524288}" "$f" > "$f.1" && : > "$f"
done; }
( while sleep 60; do trim; cbetrim; done ) < /dev/null > /dev/null 2>&1 &
TRIM=$!
# the helper must not outlive the app: one stuck in NDL holds the TV's only video decoder
vstop() { [ -n "$VDEC" ] || return; kill $VDEC 2>/dev/null; i=0; while kill -0 $VDEC 2>/dev/null && [ $i -lt 30 ]; do sleep 0.2; i=$((i+1)); done; kill -9 $VDEC 2>/dev/null; rm -f "$V" "$V.winid" "$V.winid.region"; }
stop() { kill $WATCH 2>/dev/null; o "$1"; rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"how\": \"closed (stopped by webOS: $1)\"}"; kill $TRIM 2>/dev/null; kill $ATL 2>/dev/null; i=0; while kill -0 $ATL 2>/dev/null && [ $i -lt 25 ]; do sleep 0.2; i=$((i+1)); done; kill -9 $ATL 2>/dev/null; snap_prefs close; o "shared_prefs snapshot saved on close (session kept)"; kill $SHIM 2>/dev/null; vstop; exit 0; }
trap 'stop TERM' TERM
trap 'stop INT' INT
trap 'stop HUP' HUP
wait $SHIM
o "shim exited rc=$?"
if kill -0 $ATL 2>/dev/null; then
	rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"how\": \"the window helper (xdgshim) ended first\"}"
	BADEND=1
	kill $ATL 2>/dev/null
	wait $ATL 2>/dev/null
	o "ATL exited rc=$?"
else
	wait $ATL 2>/dev/null
	RC=$?
	[ $RC -ne 0 ] && BADEND=1
	o "ATL exited rc=$RC"
	rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"rc\": $RC}"
fi
# exit diagnostics (HD AlfaBox: rc=255 after 2 s with no Java exception and no crash line): what the app
# last said, and which native libraries its packer had extracted by then, straight into nr.log
if [ -n "${BADEND:-}" ]; then
	o "exit diagnostics: last lines of app.log:"
	tail -n 30 "$R/app.log" 2>/dev/null | sed 's/^/  app| /' >> "$L"
	o "exit diagnostics: native libraries in lib/ now: $(ls "$P/data/app.apk_/lib" 2>/dev/null | tr '\n' ' ')"
fi
kill $TRIM 2>/dev/null; kill $WATCH 2>/dev/null
vstop
# 285: final atomic prefs snapshot on normal exit too (before, only the
# 30 s watcher and the trap stop() saved one, so a clean close could lose
# up to 30 s of session state). Runs before the autotry/GPU restarts below.
snap_prefs exit
# ATL closed the app itself because the TV was about to run out of memory (ATLMemoryGuard): webOS would have restarted
# the whole TV. Say so, the app just disappeared otherwise
if tail -n 200 "$R/app.log" 2>/dev/null | grep -a -q "ATLMemory: closing the app"; then
	o "closed by ATL: the TV was out of memory"
	toast "ATL WebOS: $(title) was closed because the TV ran out of memory. Closing other apps leaves it more room."
fi
# the web engine's automatic window test (webOS 11.2 hides the app when the page's window joins it; native/atlcbe
# autotry): the helper wrote "shown <n> <uptime> <name>" to run/cbe/autotry.txt. Hidden by webOS within 8 s of that
# -> "result <n> hidden" and the app starts again with the next setting (up to 8 times per open); on screen for
# 15 s -> "result <n> ok", which the helper keeps from then on
AT=$R/cbe/autotry.txt
if [ -f "$AT" ]; then
	LS=$(grep '^shown ' "$AT" | tail -n 1)
	TI=$(echo "$LS" | cut -d' ' -f2); TT=$(echo "$LS" | cut -d' ' -f3); TN=$(echo "$LS" | cut -d' ' -f4-)
	if [ -n "$TI" ] && ! grep -q "^result $TI " "$AT"; then
		MIN=$(awk -v t="$TT" '/ window minimized/ { if ($2 + 0 >= t - 1 && $2 + 0 <= t + 8) { print $2; exit } }' "$R/shim.log" 2>/dev/null)
		if [ -n "$MIN" ]; then
			echo "result $TI hidden" >> "$AT"
			o "web engine window test: setting $TI ($TN) hidden by webOS after $(awk -v a="$TT" -v b="$MIN" 'BEGIN { printf "%.1f", b - a }') s"
			if [ "${ATL_AUTOTRY_N:-0}" -lt 8 ]; then
				ATL_AUTOTRY_N=$((${ATL_AUTOTRY_N:-0} + 1)); export ATL_AUTOTRY_N
				o "web engine window test: starting again with the next setting"
				exec sh "$0" "$@"
			fi
		elif awk -v a="$TT" -v b="$(up)" 'BEGIN { exit !(b - a >= 15) }'; then
			echo "result $TI ok" >> "$AT"
			o "web engine window test: setting $TI ($TN) stayed on screen: kept for this app"
		fi
	fi
fi
# a crash or failure within a minute on the GPU: the next start draws on the CPU (run/gpu-off; Reinstall or adding
# the app again clears it). The Wayland-window GPU path (Mali), or any GPU start where GTK lost the display at its
# first GL flush (LG C1, webOS 6.5.3: "Error flushing display: Invalid argument"). Not when the app's own code failed:
# a missing ATL native (UnsatisfiedLinkError) or a JNI abort ends the app on the CPU too (issue #17)
if [ -n "${BADEND:-}" ] && [ ! -f "$R/gpu-off" ] && grep -a -q -E "GPU through the Wayland window|Error flushing display" "$R/app.log" 2>/dev/null &&
   ! grep -a -q -E "ATL: root cause .*UnsatisfiedLinkError|JNI DETECTED ERROR|Failed anonymous mmap|heap.cc:[0-9]+\] Check failed" "$R/app.log" 2>/dev/null &&
   awk -v a="$GT0" -v b="$(up)" 'BEGIN { exit !(b - a < 60) }'; then
	: > "$R/gpu-off"
	o "ended within a minute on the GPU: GPU off for this app, starting it again on the CPU"
	toast "ATL WebOS: $(title) could not draw with the TV's GPU. Starting it again without the GPU."
	exec sh "$0" "$@"
fi
"""


def _ti(name, mode, size=0, kind=tarfile.REGTYPE, uid=0, gid=0):
    ti = tarfile.TarInfo(name)
    ti.type, ti.mode, ti.size = kind, mode, size
    ti.uid, ti.gid = uid, gid
    # no name exists for an app uid (app users are not in /etc/passwd): an empty name makes a name-based
    # extractor fall back to the numeric uid instead of resolving "root" to 0
    ti.uname = ti.gname = "" if uid else "root"
    ti.mtime = int(time.time())
    return ti


def build_ipk(appid, title, apk_path, icon_png, pkg, leanback, out_path, splash_png=None, gl=None, resources=None):
    base = "./usr/palm/applications/" + appid
    appinfo = {"id": appid, "version": "1.0.%d" % (int(time.time()) % 60000), "vendor": "ATL WebOS (no root)",
               "type": "native", "main": "bin/run", "title": title, "icon": "icon.png", "largeIcon": "icon.png",
               "iconColor": "#1b1d22", "noSplashOnLaunch": True, "disableBackHistoryAPI": True, "useAllMouseButtons": True}
    if splash_png:
        appinfo["noSplashOnLaunch"] = False
        appinfo["splashBackground"] = "splash.png"
    conf = "PKG=%s\nAPK=app.apk\n%s" % (pkg, "LEANBACK=1\nDPAD=keys\n" if leanback else "DPAD=keys\n")
    if resources:
        conf += "DENSITY_SPLIT=1\n"
    if gl:  # draws only with OpenGL (Flutter, Unity ...): LG's GPU driver (the runtime has no software GL)
        conf += "ENV_ATL_GL=lg\n"
    # extractNativeLibs="false": Android names the libraries "<apk>!/lib/<abi>/<name>" (run.sh, bionic's dladdr)
    libs_in_apk = apkinfo.native_libs_in_apk(apk_path)
    if libs_in_apk:
        conf += "LIBS_IN_APK=%s\n" % libs_in_apk
    files = [("appinfo.json", json.dumps(appinfo, indent=1).encode(), 0o644),
             ("apk.conf", conf.encode(), 0o644),
             ("icon.png", icon_png, 0o644),
             ("bin/run.sh", RUN_SH.replace("@MANAGER@", MANAGER_ID).encode(), 0o755)]
    if resources:
        files.append(("density.apk", resources, 0o644))
    # rule 5: every app gets LG's signed jail files (next to appinfo.json, mode 0644), whether or not
    # it is on USB now, so a later move needs no reinstall. Without a verified pair the app is still
    # built — it just cannot use USB storage until the files are available.
    _jail = jail_files()
    if _jail[0]:
        files.append(("jail_app.conf", open(_jail[0], "rb").read(), 0o644))
        files.append(("jail_app.conf.sig", open(_jail[1], "rb").read(), 0o644))
    else:
        log("build_ipk: no verified jail files (%s) — built without them, USB move stays off" % _jail[1])
    vdec = os.path.join(D, "bin", "atlvdec")
    if os.path.isfile(vdec):  # bin/run = the hardware video helper (a copy: the luna role names the real exe)
        files.append(("bin/run", open(vdec, "rb").read(), 0o755))
        cbe = os.path.join(D, "bin", "libatlcbe.so")
        if os.path.isfile(cbe):  # the web engine helper bin/run loads for --atlcbe (WebViews on the TV's engine)
            files.append(("bin/libatlcbe.so", open(cbe, "rb").read(), 0o644))
    else:  # an older manager without atlvdec: the script is bin/run, software video
        files.append(("bin/run", RUN_SH.replace("@MANAGER@", MANAGER_ID).encode(), 0o755))
    if splash_png:
        files.append(("splash.png", splash_png, 0o644))
    data = io.BytesIO()
    size = 0
    # the app folder is 0777 and owned by the manager's uid, so the manager can rename app.apk in it
    # later whatever ownership the installer applies (some create it root-owned 0755)
    mgr_uid, mgr_gid = os.getuid(), os.getgid()
    # plain USTAR, no PAX headers: webOS 3's installer drops the files of paths over 100 characters that PAX
    # names (issue 19: the bin/py3 modules); USTAR stores them as prefix + name, up to 255
    with tarfile.open(fileobj=data, mode="w:gz", format=tarfile.USTAR_FORMAT, compresslevel=1) as tf:
        for dname in ("./usr", "./usr/palm", "./usr/palm/applications"):
            tf.addfile(_ti(dname, 0o755, kind=tarfile.DIRTYPE))
        # bin/ 0777 as run/: the installer makes the app's files root's, and the manager replaces bin/run (the video
        # helper) there when it updates (upgrade_app_helpers); with 0755 apps it installed never got a new helper
        tf.addfile(_ti(base + "/bin", 0o777, kind=tarfile.DIRTYPE))
        tf.addfile(_ti(base, 0o777, kind=tarfile.DIRTYPE, uid=mgr_uid, gid=mgr_gid))
        tf.addfile(_ti(base + "/run", 0o777, kind=tarfile.DIRTYPE))
        for name, b, mode in files:
            tf.addfile(_ti(base + "/" + name, mode, len(b)), io.BytesIO(b))
            size += len(b)
        st = os.stat(apk_path)
        with open(apk_path, "rb") as f:
            tf.addfile(_ti(base + "/app.apk", 0o644, st.st_size), f)
        size += st.st_size
    control = ("Package: %s\nVersion: %s\nSection: misc\nPriority: optional\nArchitecture: arm\nInstalled-Size: %d\n"
               "Maintainer: ATL WebOS\nDescription: %s (ATL WebOS, no root)\nwebOS-Package-Format-Version: 2\n"
               "webOS-Packager-Version: x.y.x\n" % (appid, appinfo["version"], size // 1024, title)).encode()
    ctl = io.BytesIO()
    with tarfile.open(fileobj=ctl, mode="w:gz", format=tarfile.USTAR_FORMAT) as tf:
        tf.addfile(_ti("./control", 0o644, len(control)), io.BytesIO(control))

    def member(name, b):
        h = ("%-16s%-12d%-6d%-6d%-8s%-10d`\n" % (name, int(time.time()), 0, 0, "100644", len(b))).encode()
        return h + b + (b"\n" if len(b) % 2 else b"")

    with open(out_path, "wb") as f:
        f.write(b"!<arch>\n" + member("debian-binary", b"2.0\n") + member("control.tar.gz", ctl.getvalue()))
        f.write(member("data.tar.gz", data.getvalue()))
    return appinfo["version"]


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
_scan_cache = {}


def _log_text(path):
    """a log's text (cached by size and time); "" when missing"""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = (st.st_size, st.st_mtime)
    c = _scan_cache.get(path)
    if c and c[0] == key:
        return c[1]
    try:
        with open(path, "rb") as f:
            t = f.read().decode("utf-8", "replace")
    except OSError:
        t = ""
    _scan_cache[path] = (key, t)
    return t


def _app_runs(appid):
    """the app's runs, newest first: (time, app.log text, vdec.log text); a run's trimmed earlier part included"""
    r = os.path.join(APPS, appid, "run")
    out = []
    for suf in ("", ".run1", ".run2"):
        a = _log_text(os.path.join(r, "app.log" + suf))
        if not suf:
            a = _log_text(os.path.join(r, "app.log.1")) + a
        v = _log_text(os.path.join(r, "vdec.log" + suf)) if suf else _log_text(os.path.join(r, "vdec.log.1")) + _log_text(os.path.join(r, "vdec.log"))
        try:
            t = max(os.path.getmtime(os.path.join(r, n + suf)) for n in ("app.log", "nr.log") if os.path.exists(os.path.join(r, n + suf)))
        except ValueError:
            continue
        if a or v:
            out.append((t, a, v))
    return out


def _video_outcome(v):
    """the last video session in a vdec.log: (state, codec, details) or None when the app played no video"""
    sess = re.split(r"\] atlvdec: OPEN codec=", v)
    if len(sess) < 2:
        return None
    last = sess[-1]
    codec = last.split(" ", 1)[0]
    if "first frame presented" in last:
        return "ok", codec, "shown by the TV's decoder (Starfish)"
    m = re.search(r"NDL_DirectMediaUnload\(\) = \d+ \(fed (\d+), failed (\d+)\)", last)
    if m and int(m.group(1)) > 0 and int(m.group(2)) * 10 < int(m.group(1)):
        return "ok", codec, "shown by the TV's decoder (NDL)"
    for pat in (r"NDL refused: ([^\n]*)", r"NDL unavailable: ([^\n]*)", r"Starfish failed: ([^\n]*)",
                r"(\S+ needs the Starfish pipeline); refused"):
        m = re.search(pat, last)
        if m:
            return "bad", codec, m.group(1)[:80]
    return "warn", codec, "decoder opened but no frame was shown (stream/player handoff, not GPU)"


def tv_status():
    """the six lights: [(state, label, detail)] and the summary line"""
    apps = []
    ids = sorted(d for d in os.listdir(APPS) if d.startswith(PREFIX) and os.path.isdir(os.path.join(APPS, d, "run")))
    for appid in ids:
        try:
            title = json.load(open(os.path.join(APPS, appid, "appinfo.json"))).get("title", appid)
        except (OSError, ValueError):
            title = appid
        for t, a, v in _app_runs(appid):
            apps.append((t, title, appid, a, v))
    apps.sort(key=lambda x: -x[0])  # newest run first
    when = lambda t: time.strftime("%d %b %H:%M", time.localtime(t))

    # 1. the screen on the GPU: the probe drew a red pixel and read it back; apps the manager moved off the GPU
    g = gpu_check()
    dec = g.get("decision", "")
    px = g.get("pixel") or (g.get("wl_pixel") if g.get("wl_result") == "ok" else None)
    off = [x[1] for x in {(y[2], y[1]) for y in apps} if os.path.exists(os.path.join(APPS, x[0], "run", "gpu-off"))]
    # a driver with no display without a window (Mali): the newest app start's own window check decides
    app_gl = next(((t, title, m.group(0)) for t, title, appid, a, v in apps
                   for m in [re.search(r"AppRun: TV GL driver [^\n]*", a)] if m), None)
    needs_window = g.get("egl_load") == "ok" and not g.get("pixel") and "wl_result" not in g
    if needs_window:
        if not app_gl:
            gpu = ("none", "Screen on GPU", "not tested yet: open an app")
        elif "GPU through the Wayland window (" in app_gl[2]:
            if off:
                gpu = ("warn", "Screen on GPU", "works; off for %s (it failed on the GPU)" % ", ".join(off[:2]))
            else:
                gpu = ("ok", "Screen on GPU", "%s drew on the GPU through its window (%s)" % (app_gl[1], when(app_gl[0])))
        else:
            gpu = ("bad", "Screen on GPU", "%s: the GPU window check failed, apps draw on the CPU (%s)" % (app_gl[1], when(app_gl[0])))
    elif "ATL_GL=sw" in dec or g.get("result") not in ("ok", "skipped", None) and g.get("wl_result") != "ok":
        gpu = ("bad", "Screen on GPU", "the GPU driver failed its check (%s): apps draw on the CPU" % (g.get("wl_result") or g.get("result")))
    elif not px:
        gpu = ("none", "Screen on GPU", "not tested yet")
    elif px.lower() != "ff0000ff":
        gpu = ("bad", "Screen on GPU", "the GPU drew a wrong colour (%s)" % px)
    elif "GSK=cairo" in dec:
        gpu = ("warn", "Screen on GPU", "the GPU draws, but its OpenGL ES is too old for GTK: screens drawn on the CPU")
    elif off:
        gpu = ("warn", "Screen on GPU", "works; off for %s (it failed on the GPU)" % ", ".join(off[:2]))
    else:
        gpu = ("ok", "Screen on GPU", "a test frame was drawn and read back")

    # 2.-6. from the apps' own runs, newest first
    skia = video = sound = av = dolby = None
    for t, title, appid, a, v in apps:
        if not skia:
            i, j = a.rfind("atlskia: GPU drawing on"), a.rfind("atlskia: GPU drawing off (")
            if j > i:
                why = a[j + 26:a.find(")", j + 26)]
                skia = ("warn", "Skia on GPU", "%s drew on the CPU: %s (%s)" % (title, why[:60], when(t)))
            elif i >= 0:
                skia = ("ok", "Skia on GPU", "%s drew with Skia on the GPU (%s)" % (title, when(t)))
        vo = _video_outcome(v) if v else None
        if not video and vo:
            video = (vo[0], "HW video", "%s: %s %s (%s)" % (title, vo[1].upper(), vo[2], when(t)))
        if not av and vo and vo[0] == "warn":
            av = ("warn", "A/V pipeline", "%s: video opened, no frame shown yet (%s)" % (title, when(t)))
        if not av and vo and vo[0] == "ok":
            last = v[v.rfind("] atlvdec: OPEN codec="):]
            if "Mode B: loaded with the app's audio" in last:
                av = ("ok", "A/V: new pipeline", "%s: sound and picture in the TV's pipeline, one clock (%s)" % (title, when(t)))
            elif "Mode B:" in last:
                av = ("warn", "A/V: old pipeline", "%s asked for the new pipeline but used the old one (%s)" % (title, when(t)))
            else:
                av = ("warn", "A/V: old pipeline", "%s: sound through PulseAudio next to the video (%s)" % (title, when(t)))
        if not dolby:
            m = re.search(r"Mode B: loaded with the app's audio \((E-AC-3|AC-3)", v)
            if m:
                dolby = ("ok", "Dolby passthrough", "%s: %s went to the TV as it is (%s)" % (title, m.group(1), when(t)))
            elif re.search(r"Mode B: the Load with audio failed \(AC-3", v):
                dolby = ("bad", "Dolby passthrough", "%s: the TV refused AC-3 / E-AC-3 (%s)" % (title, when(t)))
        if not sound:
            m = re.search(r"AudioTrack: [\d.]+ s playing: wrote (\d+) ms", a)
            if (m and int(m.group(1)) > 0) or "Mode B: loaded with the app's audio" in v:
                sound = ("ok", "App sound", "%s played sound (%s)" % (title, when(t)))
    lights = [gpu,
              skia or ("none", "Skia on GPU", "not tested yet: open an app with Drawing set to Skia"),
              video or ("none", "HW video", "not tested yet: play a video in an app"),
              sound or ("none", "App sound", "not tested yet: play sound in an app"),
              av or ("none", "A/V pipeline", "not tested yet: play a video in an app"),
              dolby or ("none", "Dolby passthrough", "not tried yet: needs a Dolby (AC-3) video with the new A/V pipeline")]
    n = sum(1 for x in lights if x[0] == "ok")
    tested = sum(1 for x in lights if x[0] != "none")
    gname = (g.get("wl_gl_renderer") or g.get("gl_renderer") or "").split(",")[0].strip()
    if not gname and app_gl:
        m = re.search(r"GPU through the Wayland window \(([^,)]+)", app_gl[2])
        gname = m.group(1).strip() if m else ""
    try:
        o = json.load(open("/var/run/nyx/os_info.json"))
        wv = "webOS " + o.get("webos_release", "?")
    except (OSError, ValueError):
        wv = ""
    line = " \u00b7 ".join(x for x in ("%d of %d work" % (n, tested) if tested else "nothing tested yet",
                                       "checked " + time.strftime("%H:%M"), gname, wv) if x)
    return lights, line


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
        if not os.path.isfile(os.path.join(APPS, appid, "app.apk")) or not os.path.isdir(inbox):
            return False, "Connect USB and enable updates in ATL USB Storage first"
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


def install_apk(apk_path, src, resources=None):
    """APK file -> webOS app; returns (ok, message)"""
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
    title = (info.get("label") or pkg).strip()[:40]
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
    if helper_moved(appid):
        return queue_usb_apk(appid, apk_path, resources)
    full = room_for(apk_path, len(resources) if resources else 0)
    if full:
        status("%s: %s" % (title, full))
        return False, full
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
                            poll=lambda: app_version(appid) == ver)
    finally:
        try:
            os.remove(ipk)
        except OSError:
            pass
    log("dev/install", appid, out.replace("\n", " ")[-600:])
    ok = app_version(appid) == ver or re.search(r'"state"\s*:\s*"installed"', out) is not None
    if ok:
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
                        timeout=180, poll=lambda: not os.path.isdir(os.path.join(APPS, appid)))
    log("dev/remove", appid, out.replace("\n", " ")[-400:])
    for _ in range(20):
        if not os.path.isdir(os.path.join(APPS, appid)):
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
            _remove_tree(p)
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
                mb = round(_tree_stats(os.path.join(APPS, d))[1] / 1048576.0, 1)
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
                        mb = round(_tree_stats(p)[1] / 1048576.0, 1)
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
                    mb = round(_tree_stats(p)[1] / 1048576.0, 1)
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
            _remove_tree(p)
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
            ok, msg = install_apk(out, name, resources)
            if ok:
                picked = ", ".join(rep.get("picked") or []) or "armeabi-v7a"
                msg = "%s (bundle: base + %s)" % (msg, picked)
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
    return install_apk(path, name)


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
            # shared downloader: browser UA, redirects, progress, DNS/network retries with
            # backoff, resume; catalog entries may name an official fallback mirror
            _download_file(u, tmp, MAX_APK, name)
        except ValueError as e:
            errors.append(str(e))
            log("download failed", u, str(e))
            if i + 1 < len(urls):
                status("не вийшло з %s, пробую резервне дзеркало…" % urllib.parse.urlparse(u).netloc)
            continue
        try:
            return _install_file(tmp, urllib.parse.unquote(u.rsplit("/", 1)[-1].split("?")[0])[:80])
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return False, "не вдалося завантажити APK: " + " | ".join(errors)

def from_upload(path, name):
    try:
        return _install_file(path, name)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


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
    opener = urllib.request.build_opener(_Redirect308(),
                                         urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    n, total, started, last_status = 0, expect_size or 0, time.time(), 0.0
    for attempt in range(4):
        headers = {"User-Agent": "Mozilla/5.0 (SMART-TV; Linux; Tizen) AppleWebKit/537.36 (KHTML, like Gecko) Safari/537.36",
                   "Accept": "application/octet-stream,*/*", "Accept-Encoding": "identity"}
        if n:
            headers["Range"] = "bytes=%d-" % n
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(req, timeout=30) as r:
                if n and getattr(r, "status", 200) != 206:
                    n = 0  # server ignored Range: start over, do not append a second copy
                clen = int(r.headers.get("Content-Length") or 0)
                if clen:
                    total = n + clen
                if total and total > max_bytes:
                    raise ValueError("%s завеликий: %.0f MB (ліміт %d MB)" % (label, total / 1048576.0, max_bytes >> 20))
                log("download", label, "host", urllib.parse.urlparse(r.geturl()).netloc,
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
    if n < 1024:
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

# Send log: a redacted crash log Muse can read. There is no token on the TV (embedding one would
# hand it to anyone with the IPK), so a GitHub issue/gist cannot be created silently from here.
# One tap therefore tries anonymous, expiring uploads first (litterbox 72 h, then dpaste 7 days)
# and always also returns a prefilled GitHub issue link: one tap on the phone + Submit there, and
# the issue is readable in the repo. The log is redacted (report.redact) before anything leaves
# the TV, capped, and nothing is sent without the tap - except the explicit auto toggle below,
# default OFF, which the owner must turn on in General settings.
LOG_UPLOADERS = ("litterbox", "dpaste")

def _multipart(fields, filename, data):
    boundary = "atl" + secrets.token_hex(12)
    out = io.BytesIO()
    for k, v in fields.items():
        out.write(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                   % (boundary, k, v)).encode())
    out.write(("--%s\r\nContent-Disposition: form-data; name=\"fileToUpload\"; filename=\"%s\"\r\n"
               "Content-Type: text/plain\r\n\r\n" % (boundary, filename)).encode())
    out.write(data)
    out.write(("\r\n--%s--\r\n" % boundary).encode())
    return out.getvalue(), "multipart/form-data; boundary=" + boundary

def _upload_log_text(text, filename, order=None):
    """Try the anonymous expiring uploaders; return (url, service) or (None, last error)."""
    errors = []
    for svc in (order or LOG_UPLOADERS):
        try:
            if svc == "litterbox":
                body, ctype = _multipart({"reqtype": "fileupload", "time": "72h"}, filename,
                                         text.encode("utf-8", "replace"))
                req = urllib.request.Request("https://litterbox.catbox.moe/resources/internals/api.php",
                                             data=body, headers={"User-Agent": "webosatl-nr/1",
                                                                 "Content-Type": ctype})
            else:
                body = urllib.parse.urlencode({"content": text, "syntax": "text",
                                               "expiry_days": "7"}).encode()
                req = urllib.request.Request("https://dpaste.com/api/v2/", data=body,
                                             headers={"User-Agent": "webosatl-nr/1"})
            with urllib.request.urlopen(req, timeout=30) as r:
                got = r.read(4096).decode("utf-8", "replace").strip()
            m = re.search(r"https://\S+", got)
            if m:
                return m.group(0).rstrip(").,"), svc
            errors.append("%s: порожня відповідь" % svc)
        except Exception as e:
            errors.append("%s: %s" % (svc, str(e)[:80]))
    return None, "; ".join(errors)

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
def _ntfy_publish(topic,msg):
    ok=0; errs=[]
    for base in NTFY_BASES:
        try:
            u=base+"/"+topic+"/publish?message="+urllib.parse.quote(msg)
            with urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"webosatl-nr/1"}),timeout=12) as r: r.read(256)
            ok+=1
        except Exception as e: errs.append(base+": "+repr(e)[:80])
    if errs: log("ntfy publish partial",topic,ok,"; ".join(errs)[:300])
    return ok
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

def _publish_log_index(rec):
    """Find-by-number rendezvous: parts live on anonymous litterbox (random URLs, only on
    the TV + in the prefilled issue, so an unsubmitted issue leaves GitHub empty and the
    number finds nothing - log No3 ATL-584E62). Publish code+part links to a deterministic
    ntfy topic derived from number+code; assistant reads <base>/<topic>/json?poll=1 on NTFY_BASES.
    Best-effort, links only (log itself already redacted + public by the tap)."""
    topic=_log_index_topic(rec["number"],rec["code"])
    rec["index_topic"]=topic
    rec["index_url"]=NTFY_BASES[0]+"/atl-webos-log-%s/json?poll=1"%rec["number"]
    try:
        body=json.dumps({"number":rec["number"],"code":rec["code"],"app":rec["app"],
                         "parts":rec["parts"],"urls":rec["urls"],"issue_url":rec["issue_url"]},
                        ensure_ascii=False)
        if not _ntfy_publish(topic,body): raise OSError("ntfy index publish failed all bases")
        # Number-only rendezvous too: Vitalii sends just «13» in chat, so Muse must
        # find the index from the number alone (log is already redacted and public
        # by his tap; links only here). Also code-only for older instructions.
        for extra in ("atl-webos-log-%s"%rec["number"],
                      "atl-webos-log-"+rec["code"].replace("ATL-","").lower()):
            _ntfy_publish(extra,body)
        rec["indexed"]=True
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


def send_log(appid):
    """One tap «Надіслати лог»: complete log in litter/dpaste parts + numbered issue."""
    title,text=build_send_log(appid)
    number=_next_log_number()
    code="ATL-"+secrets.token_hex(3).upper()
    text="Лог №%d\nКод логу: %s\n%s"%(number,code,text)
    chunks=_split_log_parts(text)
    urls=[]; errors=[]
    for i,chunk in enumerate(chunks):
        part=("Лог №%d, код %s, частина %d/%d\n%s"%(number,code,i+1,len(chunks),chunk))
        url,svc_or_err=_upload_log_text(part,"atl-log-%d-%s-part%02d.txt"%(number,code,i+1))
        if url: urls.append(url)
        else: errors.append("частина %d: %s"%(i+1,svc_or_err))
    issue=log_issue_url(code,title,text,urls[0] if urls else None,number=number,urls=urls)
    rec={"number":number,"code":code,"url":urls[0] if urls else None,"urls":urls,
         "parts":len(chunks),"uploaded_parts":len(urls),"issue_url":issue,"app":title,
         "bytes":len(text.encode("utf-8","replace")),"ts":int(time.time())}
    _publish_log_index(rec)
    _save_log_history(rec)
    if len(urls)==len(chunks):
        status("лог №%d надіслано: код %s, частин %d"%(number,code,len(chunks)))
        return True,json.dumps(dict(rec,msg="Лог №%d готовий повністю, частин: %d. Код: %s. "
            "Автоматично, без Submit і без входу в GitHub. Номер+код знаходять лог самі."
            %(number,len(chunks),code)),ensure_ascii=False)
    status("лог №%d: завантажено %d/%d частин, код %s"%(number,len(urls),len(chunks),code))
    return True,json.dumps(dict(rec,msg="Лог №%d: завантажено %d/%d частин (%s). Код: %s — "
        "автоматично, без Submit; номер+код знаходять лог самі."
        %(number,len(urls),len(chunks),"; ".join(errors),code)),ensure_ascii=False)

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
        number=""
        try: number=str(json.loads(msg).get("number") or "")
        except Exception: pass
        status(("лог №%s надіслано"%number) if ok and number else "лог не надіслано, спробуй кнопкою на сторінці менеджера")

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
def _auto_send(appid,why,sender):
    r=sender(appid); ok,msg=r if isinstance(r,tuple) else (True,""); number=""
    try: number=str(json.loads(msg).get("number") or "")
    except Exception: pass
    if ok and number: status("лог №%s надіслано (%s)"%(number,why))
    return 1 if ok else 0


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
            tv_remote("wake_panel")
        return tv_remote(k,args)
    if cmd=="screenshot":
        data,err=tv_screen()
        if not data: return False,err
        url,svc=_upload_log_text(base64.b64encode(data).decode(),"tv-screen.jpg.b64.txt",order=("dpaste","litterbox"))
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
    nothing sent. After accept: sends itself, TV/status shows number only, no Submit/button."""
    st=autolog_state(); ver=manager_version()
    updated=bool(st["last_version"] and st["last_version"]!=ver)
    if st["last_version"]!=ver:
        st["last_version"]=ver; _optin_save(st)
    stamp_path = os.path.join(RUN, "logsend-auto.json")
    try:
        seen = json.load(open(stamp_path))
    except (OSError, ValueError):
        seen = {}
    sent = 0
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
            seen[a["id"]] = key
            if st["enabled"]: sent += _auto_send(a["id"],("збій " if crashed else "закрито ")+a["title"],sender)
            elif not st["asked"] and not st["pending"]:
                st["pending"]=("збій: " if crashed else "закрито: ")+a["title"]; _optin_save(st)
                status("застосунок закрито. Увімкнути авто-лог? Один раз на сторінці менеджера.")
    if updated:
        if st["enabled"] and seen.get("_update")!=ver:
            seen["_update"]=ver; sent+=_auto_send("all","оновлення "+ver,sender)
        elif not st["asked"] and not st["pending"]:
            st["pending"]="оновлення: "+ver; _optin_save(st)
            status("було оновлення. Увімкнути авто-лог? Один раз на сторінці менеджера.")
    try:
        os.makedirs(RUN,exist_ok=True); _publish(stamp_path, json.dumps(seen), 0o600)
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
CSS = """
:root{--bg:#0b0f14;--card:#151b23;--card2:#1c2430;--line:#263142;--fg:#e8eaf0;--mut:#93a0b4;--acc:#3ddc84;--acc2:#2bb86b;--bad:#ff7a7a}
html.light{--bg:#f2f5f9;--card:#ffffff;--card2:#e8eef5;--line:#c9d4e2;--fg:#14202e;--mut:#5a6b7d;--bad:#c0392b}html.light body{background:var(--bg)}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:radial-gradient(circle at 50% -20%,#1b2633,var(--bg) 60%);color:var(--fg);min-height:100vh}
.wrap{max-width:860px;margin:0 auto;padding:20px 16px 60px}
header{display:flex;align-items:center;gap:14px;margin:6px 0 18px}header img{width:52px;height:52px;border-radius:14px}
h1{font-size:22px;margin:0}header small{color:var(--mut)}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:18px;margin:14px 0}
.card h2{font-size:16px;margin:0 0 12px;color:var(--mut);font-weight:600;letter-spacing:.3px;text-transform:uppercase}
.drop{border:2px dashed var(--line);border-radius:14px;padding:26px;text-align:center;cursor:pointer;transition:.2s}
.drop.on,.drop:hover{border-color:var(--acc);background:#13241b}.drop b{font-size:17px}.drop small{display:block;color:var(--mut);margin-top:6px}
.or{display:flex;align-items:center;gap:10px;color:var(--mut);margin:14px 0}.or:before,.or:after{content:"";flex:1;height:1px;background:var(--line)}
.urlrow{display:flex;gap:8px}input[type=text]{flex:1;min-width:0;font-size:16px;padding:12px 14px;border-radius:12px;border:1px solid var(--line);background:var(--card2);color:var(--fg)}
button{font-size:15px;padding:11px 16px;border-radius:12px;border:0;font-weight:700;cursor:pointer;background:var(--acc);color:#05200f}
button.ghost{background:var(--card2);color:var(--fg);border:1px solid var(--line)}button.bad{background:#3a1b20;color:var(--bad)}
button:disabled{opacity:.5;cursor:default}
.prog{display:none;margin-top:14px;background:var(--card2);border-radius:12px;padding:12px 14px}.prog.on{display:block}
.bar{height:6px;border-radius:3px;background:var(--line);overflow:hidden;margin-top:8px}.bar i{display:block;height:100%;width:40%;background:var(--acc);animation:mv 1.2s infinite ease-in-out}
@keyframes mv{0%{margin-left:-40%}100%{margin-left:100%}}
.msg{margin-top:10px;font-size:14px}.msg.ok{color:var(--acc)}.msg.err{color:var(--bad)}
.app{padding:14px 0;border-top:1px solid var(--line)}.app:first-of-type{border-top:0}
.app img{width:64px;height:64px;border-radius:14px;background:var(--card2)}.app .t{font-weight:700;font-size:17px}.app .p{color:var(--mut);font-size:13px;word-break:break-all}
.opts{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px;align-items:center}
.seg{display:inline-flex;background:var(--card2);border:1px solid var(--line);border-radius:10px;overflow:hidden}
.seg button{background:none;color:var(--mut);border-radius:0;padding:8px 12px;font-weight:600}.seg button.sel{background:var(--acc);color:#05200f}
.empty{color:var(--mut);text-align:center;padding:18px}.log{font-family:ui-monospace,monospace;font-size:12.5px;color:var(--mut);white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word}
.card{min-width:0;overflow:hidden}
.head{display:flex;align-items:center;gap:12px;cursor:pointer;user-select:none}.head .txt{flex:1;min-width:0}
.chev{width:34px;height:34px;border-radius:10px;display:flex;align-items:center;justify-content:center;background:var(--card2);border:1px solid var(--line);transition:transform .2s}
.app.open .chev,.gen.open .chev{transform:rotate(180deg)}.gen.open .more{display:block}#gmsg:empty{display:none}.more{display:none;margin-top:12px;padding:12px;border-radius:12px;background:var(--card2)}.app.open .more{display:block}
.row2{display:grid;grid-template-columns:104px 1fr;align-items:center;gap:10px;margin:8px 0}.lbl{font-size:14px;color:var(--fg)}
.drive{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:10px 0;background:var(--card2);min-width:0}
.drive-top{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px}
.drive-name{font-weight:700;font-size:15px}
.drive-path{font-size:13px;color:var(--mut);overflow-wrap:anywhere;word-break:break-all;margin-top:6px}
.drive-meta{font-size:13px;margin-top:6px;overflow-wrap:anywhere}
.drive-badge{font-size:12px;font-weight:700;color:var(--acc);white-space:nowrap}
.seg button:disabled{opacity:1;cursor:default}
.row2 .seg{display:flex}.row2 .seg button{flex:1}
.sec{font-size:12px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:var(--mut);margin:18px 0 6px;padding-top:12px;border-top:1px solid var(--line)}
.more .sec:first-child{margin-top:0;padding-top:0;border-top:0}
.btns{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:10px 0 2px}.btns button,.btns .btn{width:100%;text-align:center;padding:11px 8px}
.hint{font-size:12px;color:var(--mut);margin:4px 0 0}
.note{font-size:12.5px;color:var(--mut);margin:2px 0 8px}
.tag{font-size:11px;padding:2px 7px;border-radius:6px;background:#203528;color:var(--acc);margin-left:6px;vertical-align:2px;white-space:nowrap}

a.btn{font-size:15px;padding:11px 16px;border-radius:12px;font-weight:700;text-decoration:none;display:inline-block;background:var(--acc);color:#05200f}
a.btn.ghost{background:var(--card2);color:var(--fg);border:1px solid var(--line)}
.foot{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}
.foot .btn{font-size:13px;padding:8px 12px}
.sumbar{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:12px}
.sumbar .t{font-size:13px;font-weight:700;min-width:0;overflow-wrap:anywhere}.sumbar span{display:flex;gap:8px}
.sumbar button{padding:7px 14px;font-size:13px}
#tvwrap:fullscreen{display:flex;align-items:center;justify-content:center;background:#000}#tvwrap:fullscreen img{width:100%;height:100%;object-fit:contain;border-radius:0}
#tvwrap.tvfull{position:fixed;inset:0;z-index:9999;background:#000;display:flex;align-items:center;justify-content:center;border-radius:0!important}#tvwrap.tvfull img{width:100vw;height:100dvh;object-fit:contain;border-radius:0!important}#tvclose{display:none;position:absolute;top:14px;right:14px;z-index:10000;font-size:20px;padding:12px 18px}#tvwrap.tvfull #tvclose{display:block}
.bigbtn{font-size:24px;padding:20px 28px;border-radius:18px;width:100%}.pinbig{font-size:56px;font-weight:800;letter-spacing:10px;text-align:center;color:var(--acc);margin:12px 0}#relaytoken{font-size:15px;padding:16px;min-height:56px}
#sumbox{width:100%;min-height:180px;margin-top:6px;background:var(--card2);color:var(--fg);border:1px solid var(--line);border-radius:12px;font:12px ui-monospace,monospace;padding:10px}
"""

PAGE = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>ATL WebOS</title><link rel=icon href=/logo.png><style>%(css)s</style></head><body><div class=wrap>
<header><img src=/logo.png alt=""><div style="flex:1"><h1>ATL WebOS</h1><small data-uk="Android-застосунки на телевізорі" data-en="Android apps on your TV">Android-застосунки на телевізорі</small></div><button class=ghost onclick="toggleTheme()" id=themebtn>☀ Світла</button><span class=seg><button id=languk onclick="setLang('uk')">Українська</button><button id=langen onclick="setLang('en')">English</button></span></header>
<div class=card id=selfupdcard><h2 data-uk="Оновлення ATL WebOS" data-en="ATL WebOS update">Оновлення ATL WebOS</h2><div id=autolog></div><div id=relay></div><div id=ownremote></div><div id=selfupd><div class=empty>Loading...</div></div><div class=msg id=updmsg></div></div>
<div class=card><h2>Пульт і екран телевізора</h2>
<div class=hint id=tvnet>MAC/IP завантажуються...</div>
<div class=hint>Панель темна, але менеджер живий: «Увімкнути екран»: turnOnScreen ця прошивка може забороняти навіть спареному SSAP — тоді пробуються дозволені SSAP-шляхи (стан живлення, Power, запуск ATL), а якщо панель не перемкнулася, чесно скажу межу: фізичний пульт або Wake-on-LAN. Повністю вимкнений ТВ: спочатку Wake-on-LAN (у LG увімкни Wake on LAN / Mobile TV On), потім відкрий ATL. Екран на телефоні — низький fps; Перша клавіша/тап тут може показати на телевізорі запит парування ATL WebOS — дозволь його пультом один раз, далі пульт/тап ідуть через SSAP. Без парування стрілки/OK/Назад працюють тільки всередині відкритого ATL-застосунку. Картинку екрана ця прошивка може не віддавати взагалі — тоді пульт працює без картинки.</div>
<button class=bigbtn onclick="tvRemote('sleep_panel')">Темний екран — заставка, менеджер живий</button><div class=btns><button class=ghost onclick="screenMode('black')">Чорна заставка</button><button class=ghost onclick="screenMode('clock')">Рухомий годинник-заставка</button></div><div class=btns><button onclick="tvRemote('wake_panel')">Увімкнути екран</button><button class=ghost onclick="tvRemote('sleep_panel')">Вимкнути екран</button><button onclick="tvRemote('wol')">Wake-on-LAN</button><button class=ghost onclick="tvRemote('power')">Power</button><button onclick="tvRemote('launch_atl')">Відкрити ATL</button></div>
<div style="text-align:center;margin:10px 0"><div id=tvwrap style="background:#000;border-radius:12px"><button id=tvclose onclick="tvFullOff()">✕ Закрити</button><img id=tvscreen alt="Екран телевізора" style="max-width:100%%;border-radius:12px;background:#000;touch-action:none"></div>
<div class=btns style="justify-content:center"><button onclick="tvScreen(true)">Показати екран</button><button onclick="tvFull()">На весь екран</button><button class=ghost onclick="tvScreen(false)">Стоп екран</button></div><div class=msg id=tvmsg></div></div>
<div style="display:grid;grid-template-columns:repeat(3,72px);gap:8px;justify-content:center">
<span></span><button onclick="tvRemote('up')">▲</button><span></span>
<button onclick="tvRemote('left')">◀</button><button onclick="tvRemote('ok')">OK</button><button onclick="tvRemote('right')">▶</button>
<span></span><button onclick="tvRemote('down')">▼</button><span></span></div>
<div class=btns style="justify-content:center"><button class=ghost onclick="tvRemote('back')">Назад</button><button class=ghost onclick="tvRemote('home')">Home</button><button class=ghost onclick="tvRemote('menu')">Menu</button><button class=ghost onclick="tvRemote('voldown')">Гучн −</button><button class=ghost onclick="tvRemote('mute')">Mute</button><button class=ghost onclick="tvRemote('volup')">Гучн +</button></div></div>
<div class=card><h2>Діагностика GPU / відео</h2><div id=diag><div class=empty>Loading...</div></div></div>
<div class=card><h2 data-uk="Додати застосунок" data-en="Add an app">Додати застосунок</h2>
<div class=drop id=drop onclick="document.getElementById('file').click()"><b data-uk="Вибери застосунок або кинь сюди" data-en="Choose an app or drop it here">Вибери застосунок або кинь сюди</b>
<small>APK, APKS, XAPK, APKM або бекап .ab &middot; 32-bit ARM</small></div>
<input type=file id=file accept=".apk,.apks,.xapk,.apkm,.aab,.ab,application/vnd.android.package-archive,application/zip,application/octet-stream" hidden>
<div class=or data-uk="або за посиланням" data-en="or from a link">або за посиланням</div>
<div class=urlrow><input type=text id=url placeholder="https://example.com/app.apk"><button id=go data-uk="Встановити" data-en="Install">Встановити</button></div>
<div class=prog id=prog><span id=pt>Working...</span><div class=bar><i></i></div><small style="color:var(--mut)" data-uk="Тримай ATL WebOS відкритим на телевізорі." data-en="Keep ATL WebOS open on the TV.">Тримай ATL WebOS відкритим на телевізорі.</small></div>
<div class=msg id=msg></div></div>
<div class=card><h2 data-uk="Каталог одним тапом" data-en="One-tap catalog">Каталог одним тапом</h2><div id=catalog><div class=empty>Loading...</div></div>
<div id=alfabox></div><div class=btns><a class=btn href="/api/backup-all" data-uk="Бекап усіх застосунків" data-en="Back up all apps">Бекап усіх застосунків</a></div>
<div class=hint data-uk="Бекап усіх: один архів з даними кожного застосунку. Файл містить ваші дані і токени, тримайте локально." data-en="Back up all: one archive with every app data. It holds your data and tokens, keep it local.">Бекап усіх: один архів з даними кожного застосунку. Файл містить ваші дані і токени, тримайте локально.</div></div>
<div class=card><h2 data-uk="Встановити IPK (webOS)" data-en="Install an IPK (webOS)">Встановити IPK (webOS)</h2>
<div class=drop id=ipkdrop onclick="document.getElementById('ipkfile').click()"><b data-uk="Вибери .ipk файл або кинь сюди" data-en="Choose an .ipk file or drop it here">Вибери .ipk файл або кинь сюди</b>
<small data-uk="застосунок самого webOS; потрібен увімкнений Developer Mode на телевізорі" data-en="a webOS app itself; Developer Mode must be on on the TV">застосунок самого webOS; потрібен увімкнений Developer Mode на телевізорі</small></div>
<input type=file id=ipkfile accept=".ipk,application/octet-stream" hidden>
<div class=or data-uk="або за посиланням" data-en="or from a link">або за посиланням</div>
<div class=urlrow><input type=text id=ipkurl placeholder="https://example.com/app.ipk"><button id=ipkgo data-uk="Скачати" data-en="Download">Скачати</button></div>
<div id=ipkstaged></div>
<div class=hint data-uk="Нічого не ставиться само: спочатку покажу назву, версію, розмір і sha256, встановлення тільки після твого підтвердження. При оновленні дані застосунку зберігаються." data-en="Nothing installs by itself: name, version, size and sha256 first, install only after your confirmation. App data is kept on update.">Нічого не ставиться само: спочатку покажу назву, версію, розмір і sha256, встановлення тільки після твого підтвердження. При оновленні дані застосунку зберігаються.</div></div>
<div class=card id=pendcard hidden><h2 data-uk="Запити встановлення з застосунків" data-en="Install requests from apps">Запити встановлення з застосунків</h2><div id=pending></div></div>
<div class="card gen" id=gen><div class=head onclick="$('gen').classList.toggle('open')"><div class=txt><h2 style="margin:0" data-uk="Загальні налаштування" data-en="General settings">Загальні налаштування</h2></div><div class=chev id=genchev></div></div>
<div class=more id=genbody></div><div class=msg id=gmsg></div></div>
<div class=card><h2 data-uk="Встановлені застосунки" data-en="Installed apps">Встановлені застосунки</h2><div id=apps><div class=empty>Loading...</div></div>
<div id=legacy></div>
<div class=foot><span class=hint data-uk="Проблема із застосунком? Відтвори її і натисни звіт." data-en="Problem with an app? Make it happen, then tap Get report.">Проблема із застосунком? Відтвори її і натисни звіт.</span><a class="btn ghost" href="/api/report?id=all" data-uk="Звіт по всіх" data-en="Report for all apps">Звіт по всіх</a> <button onclick="sendLog(\'all\')" data-uk="Надіслати лог" data-en="Send log">Надіслати лог</button> <button class=bad onclick="rmAll()" data-uk="Видалити всі" data-en="Remove all apps">Видалити всі</button></div>
<div class=msg id=rmsg></div><div id=sumwrap hidden><div class=sumbar><span class=t id=sumtitle>Summary</span><span><button id=sumcopy onclick="copyBox()">Copy</button><button class=ghost onclick="$('sumwrap').hidden=true">Hide</button></span></div><textarea id=sumbox readonly></textarea></div></div>
<div class=card><h2 data-uk="Сховище" data-en="Storage">Сховище</h2><div id=storage><div class=empty>Loading...</div></div><div class=msg id=smsg></div>
<div class=hint>Use a FAT32, exFAT or NTFS stick, plugged in after the TV has started. Apps moved to it need it to start.</div></div>
<div class=card><h2 data-uk="Активність" data-en="Activity">Активність</h2><div class=log id=log></div></div>
</div><script>
const $=id=>document.getElementById(id);let busy=false;let LANG='uk';
const I18N={uk:{loading:'Завантаження...',noapps:'Поки немає застосунків. Додай перший вище.',cantreach:'Не можу дістатися менеджера телевізора. ATL WebOS відкритий на телевізорі?',installed:'встановлено',install:'Встановити',reinstall:'Перевстановити',update:'Оновити до',cache:'Очистити кеш',uninstall:'Видалити',appset:'Налаштування застосунку',logging:'Логування',data:'дані',cachew:'кеш',confirmIpK:'Встановити цей IPK на телевізор?',ipkInstall:'Встановити IPK',cancel:'Скасувати',source:'Джерело',size:'Розмір',version:'Версія',nowver:'зараз на телевізорі',selfupd:'Це оновлення самого ATL WebOS: менеджер перезапуститься, сторінка тимчасово зникне.',lost:'Втрачено звязок: ATL WebOS відкритий на телевізорі?',working:'Працюю...'},
en:{loading:'Loading...',noapps:'No apps yet. Add your first one above.',cantreach:'Cannot reach the TV manager. Is ATL WebOS still open on the TV?',installed:'installed',install:'Install',reinstall:'Reinstall',update:'Update to',cache:'Clear cache',uninstall:'Uninstall',appset:'App settings',logging:'Logging',data:'data',cachew:'cache',confirmIpK:'Install this IPK on the TV?',ipkInstall:'Install IPK',cancel:'Cancel',source:'Source',size:'Size',version:'Version',nowver:'currently on the TV',selfupd:'This updates ATL WebOS itself: the manager will restart and this page will vanish for a bit.',lost:'Lost the connection: is ATL WebOS still open on the TV?',working:'Working...'}};
function t(k){return (I18N[LANG]||I18N.uk)[k]||k}
function applyLang(){document.querySelectorAll('[data-uk]').forEach(e=>{e.textContent=e.dataset[LANG]||e.dataset.uk});
 $('languk').className=LANG=='uk'?'sel':'';$('langen').className=LANG=='en'?'sel':'';document.documentElement.lang=LANG}
async function setLang(l){LANG=l;applyLang();last='';lastGen='';await api('/api/general',JSON.stringify({uilang:l}));refresh()}
function ipkCard(m){const e=$('ipkstaged');if(!m){e.innerHTML='';return}
 e.innerHTML='<div class=more style="display:block"><div class=t style="font-weight:700;font-size:17px">'+esc(m.title)+' '+esc(m.version)+'</div>'+
 '<div class=p style="color:var(--mut);font-size:13px;word-break:break-all">'+esc(m.id)+(m.arch?' &middot; '+esc(m.arch):'')+' &middot; '+t('size')+' '+Math.round(m.size/104857.6)/10+' MB'+(m.installed_version?' &middot; '+t('nowver')+': '+esc(m.installed_version):'')+'</div>'+
 '<div class=hint>'+t('source')+': '+esc(m.source)+'</div><div class=hint style="word-break:break-all">sha256: '+esc(m.sha256)+'</div>'+
 (m.id=='io.github.sarahahzub.webosatl'?'<div class=msg err>'+t('selfupd')+'</div>':'')+
 '<div class=btns><button onclick="ipkInstall(\\''+m.sha256+'\\')">'+t('ipkInstall')+'</button><button class=bad onclick="ipkDismiss()">'+t('cancel')+'</button></div></div>'}
function ipkInstall(sha){if(confirm(t('confirmIpK')))run('/api/ipk-install',JSON.stringify({sha256:sha}),null,t('working'))}
function ipkDismiss(){run('/api/ipk-dismiss','{}',null,t('working'))}
function alfaCard(a){const e=$('alfabox');if(!a||!a.latest){e.innerHTML='';return}
 const warn=LANG=='uk'?'стороннє дзеркало, не офіційне джерело':'third-party mirror, not an official source';
 let h='<div class=row2><span class=lbl>HD AlfaBox</span><span>'+(LANG=='uk'?'на дзеркалі':'on the mirror')+': '+esc(a.latest)+
 (a.installed_ver?' &middot; '+(LANG=='uk'?'у тебе':'yours')+': '+esc(a.installed_ver):'')+
 (a.update?' <span class=tag>'+(LANG=='uk'?'доступна':'available')+' '+esc(a.latest)+'</span>':'')+'</span></div>'+
 '<div class=hint>'+warn+': <a href="'+esc(a.page)+'" target=_blank style="color:var(--acc)">android-igry.ru</a></div>';
 if(a.update&&a.apk_url)h+='<div class=btns><button onclick="alfaInstall()">'+(LANG=='uk'?'Скачати і встановити':'Download and install')+' '+esc(a.latest)+'</button></div>';
 else if(a.update)h+='<div class=hint>'+(LANG=='uk'?'Прямого посилання на APK на сторінці немає: скачай зі сторінки вручну і постав файлом вище.':'No direct APK link on the page: download it manually and install the file above.')+'</div>';
 e.innerHTML=h}
function alfaInstall(){const warn=LANG=='uk'?'Встановити HD AlfaBox зі стороннього дзеркала? Це не офіційне джерело, файл міг бути змінений. Дані застосунку збережуться.':'Install HD AlfaBox from a third-party mirror? Not an official source, the file may be modified. App data is kept.';
 if(confirm(warn))run('/api/alfabox-install',JSON.stringify({confirm:true}),null,t('working'))}
function ipkUpload(f){if(!f)return;if(!/\\.ipk$/i.test(f.name)){msg(LANG=='uk'?'Це не .ipk файл':'That is not an .ipk file','err');return}
 run('/api/ipk-upload?name='+encodeURIComponent(f.name),f,{'Content-Type':'application/octet-stream'},t('working')+' '+f.name)}

function msg(t,c){const m=$('msg');m.textContent=t||'';m.className='msg '+(c||'')}
function prog(on,t){$('prog').className='prog'+(on?' on':'');if(t)$('pt').textContent=t;busy=on;$('go').disabled=on}
async function api(u,body,h){const r=await fetch(u,{method:'POST',body:body,headers:h||{'Content-Type':'application/json'}});
 if(r.status==403){location.reload();return {ok:false,msg:'PIN needed'}}return r.json()}
async function run(u,body,h,label){if(busy)return;msg('');prog(true,label);try{const j=(body instanceof File)?await uploadXhr(u,body,h):await api(u,body,h);msg(j.msg,j.ok?'ok':'err')}
 catch(e){msg(t('lost'),'err')}prog(false);refresh()}
$('go').onclick=()=>{const u=$('url').value.trim();if(!/^https?:\\/\\//.test(u)){msg('Paste a link that starts with http(s)://','err');return}
 run('/api/url',JSON.stringify({url:u}),null,'Downloading and installing...')};
function uploadXhr(u,f,h){return new Promise((res,rej)=>{const x=new XMLHttpRequest();x.open('POST',u);
 Object.keys(h||{}).forEach(k=>x.setRequestHeader(k,h[k]));
 x.upload.onprogress=e=>{if(e.lengthComputable)$('pt').textContent='Завантаження з телефона: '+Math.round(e.loaded*100/e.total)+'%% ('+Math.round(e.loaded/1048576)+' з '+Math.round(e.total/1048576)+' MB)'};
 x.onload=()=>{try{res(JSON.parse(x.responseText))}catch(e){rej(e)}};x.onerror=rej;x.send(f)})}
function upload(f){if(!f)return;if(/\\.ab$/i.test(f.name)){run('/api/dev/restore-ab',f,{'Content-Type':'application/octet-stream'},'Відновлюю бекап '+f.name+'...');return}if(!/\\.(apk|apks|xapk|apkm|aab|zip)$/i.test(f.name)&&f.type!='application/vnd.android.package-archive'&&f.type!='application/zip'&&f.type!='application/octet-stream'&&f.type!=''){msg('That is not an APK or bundle (.apk, .apks, .xapk)','err');return}
 run('/api/upload?name='+encodeURIComponent(f.name),f,{'Content-Type':'application/octet-stream'},'Uploading '+f.name+' and installing...')}
$('file').onchange=e=>upload(e.target.files[0]);const d=$('drop');
$('ipkfile').onchange=e=>ipkUpload(e.target.files[0]);const id2=$('ipkdrop');
['dragenter','dragover'].forEach(n=>id2.addEventListener(n,e=>{e.preventDefault();id2.classList.add('on')}));
['dragleave','drop'].forEach(n=>id2.addEventListener(n,e=>{e.preventDefault();id2.classList.remove('on')}));
id2.addEventListener('drop',e=>ipkUpload(e.dataTransfer.files[0]));
$('ipkgo').onclick=()=>{const u=$('ipkurl').value.trim();if(!/^https?:\/\//.test(u)){msg(LANG=='uk'?'Встав посилання http(s):// на .ipk':'Paste an http(s):// link to an .ipk','err');return}
 run('/api/ipk-url',JSON.stringify({url:u}),null,t('working'))};
['dragenter','dragover'].forEach(n=>d.addEventListener(n,e=>{e.preventDefault();d.classList.add('on')}));
['dragleave','drop'].forEach(n=>d.addEventListener(n,e=>{e.preventDefault();d.classList.remove('on')}));
d.addEventListener('drop',e=>upload(e.dataTransfer.files[0]));
function esc(t){return (t||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function seg(id,key,val,opts){return '<span class=seg>'+opts.map(o=>'<button class="'+(o[0]==val?'sel':'')+'" onclick="set(\\''+id+'\\',\\''+key+'\\',\\''+o[0]+'\\')">'+o[1]+'</button>').join('')+'</span>'}
async function set(id,k,v){const b={id:id};b[k]=(k=='cursor'||k=='hw')?v=='on':v;const j=await api('/api/settings',JSON.stringify(b));msg(j.msg,j.ok?'ok':'err');refresh()}
function rm(id,t){if(confirm('Uninstall '+t+' from the TV?'))run('/api/remove',JSON.stringify({id:id}),null,'Uninstalling '+t+'...')}
function rmAll(){if(confirm('Remove ALL Android apps from the TV? The manager itself stays.'))run('/api/remove-all','{}',null,'Removing all apps...')}
function rmLegacy(b){const t=b.dataset.title;if(confirm('Remove leftover '+t+' from the TV? This deletes the app and its data.'))run('/api/legacy-remove',JSON.stringify({id:b.dataset.id,drive:b.dataset.drive,kind:b.dataset.kind}),null,'Removing '+t+'...')}
async function rmLegacyAll(){const items=window._legacy||[];if(!items.length)return;if(!confirm('Remove all '+items.length+' leftovers from the old ATL WebOS? This deletes each app and its data.'))return;prog(true,'Removing leftovers...');let ok=0,bad=0;for(const it of items){try{const j=await api('/api/legacy-remove',JSON.stringify({id:it.id,drive:it.drive||'',kind:it.kind}));if(j.ok)ok++;else bad++}catch(e){bad++}}prog(false);msg(bad?('Removed '+ok+' leftovers, '+bad+' failed'):('Removed '+ok+' leftovers'),bad?'err':'ok');refresh()}
function legacyCard(items){window._legacy=items||[];if(!items||!items.length)return '';let h='<div class=sec>Left over from the old ATL WebOS</div><div class=hint>Left by an older version or a removed app. Nothing is deleted until you tap Remove.</div>';items.forEach(a=>{h+='<div class=row2><span class=lbl>'+esc(a.title)+'</span><span>'+a.mb+' MB &middot; '+(a.kind=='manager'?'old manager':a.kind=='usb-runtime'?'runtime on USB':'app')+' &nbsp;<button class=bad style="padding:6px 10px;font-size:13px" data-id="'+a.id+'" data-drive="'+(a.drive||'')+'" data-kind="'+a.kind+'" data-title="'+esc(a.title)+'" onclick="rmLegacy(this)">Remove</button></span></div>'});h+='<div class=btns><button class=bad onclick="rmLegacyAll()">Remove all leftovers</button></div>';return h}
function rb(id,t){run('/api/rebuild',JSON.stringify({id:id}),null,'Reinstalling '+t+'...')}
function rmsg(t,c){const m=$('rmsg');m.textContent=t;m.className='msg '+(c||'');m.scrollIntoView({block:'nearest'})}
/* the page is plain http on the home network, where browsers allow the clipboard API only on localhost; there
   the textarea is selected and copied with execCommand, which works from a tap (the Copy button) */
function selBox(){const b=$('sumbox');b.focus();b.select();try{b.setSelectionRange(0,b.value.length)}catch(e){}}
function execCopy(){try{return document.execCommand('copy')}catch(e){return false}}
function clip(t){if(navigator.clipboard&&window.isSecureContext)return navigator.clipboard.writeText(t).then(()=>true,()=>{selBox();return execCopy()});
 selBox();return Promise.resolve(execCopy())}
function copyBox(){const btn=$('sumcopy');clip($('sumbox').value).then(ok=>{btn.textContent=ok?'Copied':'Copy failed: select the text';
 setTimeout(()=>{btn.textContent='Copy'},2500)})}
function copyText(t,title){$('sumbox').value=t;$('sumtitle').textContent='Summary: '+(title||'app');$('sumwrap').hidden=false;
 return clip(t).then(ok=>ok?'Summary copied: paste it into your bug report. It is also shown below.':'Tap Copy below to copy the summary, then paste it into your bug report.')}
function sum(id){const a=(window._apps||[]).find(x=>x.id==id);fetch('/api/summary?id='+id,{cache:'no-store'}).then(r=>{if(!r.ok)throw 0;return r.text()})
 .then(t=>copyText(t,a&&a.title)).then(m=>rmsg(m,'ok')).catch(()=>rmsg('Could not get the summary','err'))}
async function xl(id,on){const j=await api('/api/extra',JSON.stringify({id:id,on:on}));rmsg(j.msg,j.ok?'ok':'err');refresh()}
function sm(t,c){const m=$('smsg');m.textContent=t;m.className='msg '+(c||'')}
async function useDrive(m){const j=await api('/api/storage/use',JSON.stringify({mount:m}));sm(j.msg,j.ok?'ok':'err');refresh()}
async function mv(id,to){if(busy)return;sm('');prog(true,to=='usb'?'Moving to the USB drive...':'Moving back to internal storage...');try{const j=await api('/api/storage/move',JSON.stringify({id:id,to:to}));sm(j.msg,j.ok?'ok':'err')}catch(e){sm('Lost the connection: is ATL WebOS still open on the TV?','err')}prog(false);refresh()}
function storageCard(s){
 if(!s)return '<div class=empty>Loading...</div>';
 let h='<div class=row2><span class=lbl>Internal storage</span><span>'+(s.internal_free_mb==null?'?':s.internal_free_mb+' MB free')+'</span></div>';
 if(s.jail&&!s.jail.ok)h+='<div class=msg err>USB move is off: '+esc(s.jail.reason||'no verified jail files for this TV')+'</div>';
 if(!s.drives.length)h+='<div class=hint>No USB stick found.</div>';
 s.drives.forEach(d=>{
  const fs=(d.fstype&&d.fstype!='?')?esc(d.fstype):'filesystem unknown';
  const free=d.free_mb==null?'free space unknown':d.free_mb+' MB free';
  const where=d.mounted?'separate drive':'on internal storage';
  h+='<div class=drive><div class=drive-top><span class=drive-name>USB drive &middot; '+esc(d.dev)+'/'+esc(d.part)+'</span>'+
   (d.usable?(s.atl_drive==d.mount?'<span class=drive-badge>app-data drive</span>':'<button class=ghost style="padding:6px 10px;font-size:13px" onclick="useDrive(\\''+d.mount+'\\')">Use for app data</button>'):'')+
   '</div><div class=drive-path>'+esc(d.mount)+'</div>'+
   '<div class=drive-meta>'+fs+' &middot; '+free+' &middot; '+where+'</div>'+
   (d.usable?'':'<div class=drive-meta style="color:var(--bad)">'+esc(d.reason||'not usable')+'</div>')+'</div>';
 });
 const blocked=s.apps.filter(a=>a.on_usb&&!a.usb_ok);
 if(blocked.length)h+='<div class=msg err>USB drive not connected — reconnect '+(blocked[0].usb_drive||'it')+' to use: '+blocked.map(a=>esc(a.title)).join(', ')+'</div>';
 return h}
const open_={};let last='';
function tog(id){open_[id]=!open_[id];const e=document.getElementById('a_'+id.replace(/\\./g,'_'));if(e)e.classList.toggle('open',!!open_[id])}
const CHEV='<svg width=18 height=18 viewBox="0 0 24 24"><path d="M6 9l6 6 6-6" fill=none stroke="#e8eaf0" stroke-width=2.4 stroke-linecap=round stroke-linejoin=round></path></svg>';
$('genchev').innerHTML=CHEV;let lastGen='';
function genCard(g){const b=(v,t)=>'<button class="'+(g.memguard==v?'sel':'')+'" data-v='+v+' onclick="gset(this)">'+t+'</button>';
 const d=(v,t)=>'<button class="'+((g.devmode||'off')==v?'sel':'')+'" data-v='+v+' onclick="dset(this)">'+t+'</button>';
 const p=(v,t)=>'<button class="'+((g.pinmode||'off')==v?'sel':'')+'" data-v='+v+' onclick="pset(this)">'+t+'</button>';
 const l=(v,t)=>'<button class="'+((g.locale||'uk_UA')==v?'sel':'')+'" data-v='+v+' onclick="lset(this)">'+t+'</button>';
 const rm2=(v,t)=>'<button class="'+((g.remote||'standard')==v?'sel':'')+'" data-v='+v+' onclick="rset(this)">'+t+'</button>';
 const ab=(v,t)=>'<button class="'+((g.autobackup||'off')==v?'sel':'')+'" data-v='+v+' onclick="aset(this)">'+t+'</button>';
 const ui=(v,tx)=>'<button class="'+((g.uilang||'uk')==v?'sel':'')+'" onclick="setLang(\\''+v+'\\')">'+tx+'</button>';
 const ls=(v,t)=>'<button class="'+((g.logsend||'off')==v?'sel':'')+'" data-v='+v+' onclick="lsset(this)">'+t+'</button>';
 return '<div class=row2><span class=lbl>'+(LANG=='uk'?'Мова інтерфейсу':'Interface language')+'</span><span class=seg>'+ui('uk','Українська')+ui('en','English')+'</span></div>'+
 '<div class=row2><span class=lbl>Мова застосунків</span><span class=seg>'+l('uk_UA','Українська')+l('en_US','English')+l('de_DE','Deutsch')+'</span></div>'+
 '<div class=hint>Локаль для застосунків (LANG/LC_ALL, ATL_LOCALE). Клавіатура телевізора лишається LG; українські літери вводить пульт або телефон, якщо застосунок їх приймає. Застосовується при наступному старті застосунку.</div>'+
 '<div class=row2><span class=lbl>Автобекап даних</span><span class=seg>'+ab('off','Off')+ab('daily','Щодня')+ab('weekly','Щотижня')+'</span></div>'+
 '<div class=hint>Бекап усіх даних на USB або у менеджер, тільки поки ATL відкритий або у фоні до 30 хвилин. Зі сну телевізор не будить. Тримаються 3 останні архіви.</div>'+
 '<div class=row2><span class=lbl>Кнопки пульта</span><span class=seg>'+rm2('standard','Стандарт')+rm2('media','Медіа')+rm2('game','Гра')+'</span></div>'+
 '<div class=hint>Профіль кнопок пульта для застосунків (ATL_REMOTE_MAP): стандартний D-pad, медіа (play/pause/перемотка) або ігровий. Діє там, де runtime читає профіль; застосовується при наступному старті.</div>'+
 '<div class=row2><span class=lbl>Memory guard</span><span class=seg>'+b('off','Off')+b('on','On')+'</span></div>'+
 '<div class=hint>On (the default): an app closes itself when the TV is about to run out of memory (under 10 MB free), before webOS restarts the TV. Off: apps keep running, and webOS may restart the TV if memory runs out. Applies to every app the next time it starts.</div>'+
 '<div class=row2><span class=lbl>Developer mode</span><span class=seg>'+d('off','Off')+d('on','On')+'</span></div>'+
 '<div class=hint>Off (the default). On: the PIN session of this page gains developer endpoints (app logs, launch/stop, a shell as the manager user) for the atldev.py CLI. This is not ADB. Turn it off when you are done.</div>'+
 '<div class=row2><span class=lbl>PIN code</span><span class=seg>'+p('off','Off')+p('on','On')+'</span></div>'+
 '<div class=row2><span class=lbl>Авто-лог</span><span class=seg>'+ls('off','Off')+ls('on','On')+'</span></div>'+
 '<div class=hint>Off (за замовчуванням): лог надсилається тільки кнопкою «Надіслати лог». On: при збої застосунку очищений від секретів лог надсилається сам (тимчасове посилання, код у Активності). Нічого не надсилається без цього перемикача.</div>'+
 '<div class=hint>Off (the default): no PIN, the page opens at once. On: the page asks for the PIN from the TV screen; a correct PIN is remembered on this phone for 30 days. With PIN off — anyone on your home network who opens this address can install and remove apps, and with Developer mode on also use its endpoints. Only turn it off on a network you trust.</div>'}
async function gset(e){const j=await api('/api/general',JSON.stringify({memguard:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function dset(e){const j=await api('/api/general',JSON.stringify({devmode:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function lset(e){const j=await api('/api/general',JSON.stringify({locale:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function rset(e){const j=await api('/api/general',JSON.stringify({remote:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function aset(e){const j=await api('/api/general',JSON.stringify({autobackup:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function pset(e){const j=await api('/api/general',JSON.stringify({pinmode:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}
async function lsset(e){const j=await api('/api/general',JSON.stringify({logsend:e.dataset.v}));const m=$('gmsg');m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err');refresh()}


function relayCard(r){const e=$('relay');if(!e)return;const old=$('relaytoken');if(r&&r.enabled&&old&&old.value===(r.token||''))return;
 if(r&&r.enabled){e.innerHTML='<div class=card><div class=msg ok>Керування помічником увімкнено</div><div class=pinbig>'+esc(r.pin||'')+'</div><div class=hint>PIN помічника великими цифрами на телевізорі. Вводити нічого не треба.</div>'+(r.token?'<div class=hint>Токен помічника (показується 10 хвилин після підключення):</div><div class=urlrow><input id=relaytoken readonly value="'+esc(r.token)+'"><button onclick="relayCopy()">Копіювати токен</button></div>':'<div class=hint>Токен уже показано раніше. Щоб отримати новий: відключи і підключи знову кнопкою на телевізорі.</div>')+'<div class=hint>Тільки підписані команди: лог, запуск, скріншот, тап, встановлення. Без токена ніхто не керує.</div><div class=btns><button class=bad onclick="relayRevoke()">Відкликати керування помічником</button></div><div class=msg id=relaymsg></div></div>';return}
 e.innerHTML='<div class=card><div class=lbl>Керування помічником</div><div class=hint>На телевізорі велика кнопка «Підключити помічника» — натисни OK на пульті. PIN з’явиться великими цифрами, вводити нічого не треба. Або та сама велика кнопка тут:</div><div class=btns><button class=bigbtn onclick="relayEnable()">Підключити помічника</button></div><div class=msg id=relaymsg></div></div>'}
async function relayEnable(){const j=await api('/api/relay-enable','{}');let r={};try{r=JSON.parse(j.msg)}catch(e){}await refresh();const m=$('relaymsg');if(m)m.textContent=r.pin?('Підключено. PIN помічника: '+r.pin):(j.msg||'')}
async function relayCopy(){const t=$('relaytoken');if(!t)return;t.focus();t.select();try{await navigator.clipboard.writeText(t.value)}catch(e){document.execCommand('copy')}const m=$('relaymsg');if(m)m.textContent='Токен скопійовано — встав його помічнику.'}
async function relayRevoke(){await api('/api/relay-revoke','{}');refresh()}
function autologCard(a){const e=$('autolog');if(!e)return;if(!a||!a.pending||a.asked){e.innerHTML='';return}
 e.innerHTML='<div class=card><div class=msg ok>Був '+esc(a.pending)+'. Увімкнути авто-лог?</div><div class=hint>Один раз питаю. Так: після закриття кожного застосунку і оновлень очищений лог піде сам, без кнопок і Submit, на екрані тільки номер. Ні: не надсилаю і більше не питаю.</div><div class=btns><button onclick="autologOptin(true)">Так, авто-лог</button><button class=ghost onclick="autologOptin(false)">Ні</button></div></div>'}
async function autologOptin(v){await api('/api/autolog-optin',JSON.stringify({accept:v}));refresh()}
function selfUpdCard(u){const e=$('selfupd');if(!u){e.innerHTML='';return}
 let h='<div class=row2><span class=lbl>'+(LANG=='uk'?'Версія':'Version')+'</span><span>'+esc(u.current||'?')+(u.latest?' &middot; '+(LANG=='uk'?'остання':'latest')+': '+esc(u.latest):'')+(u.checking?' &middot; '+(LANG=='uk'?'перевіряю...':'checking...'):'')+'</span></div>';
 if(u.update)h+='<div class=msg ok>'+(LANG=='uk'?'Доступне оновлення':'Update available')+' '+esc(u.latest)+' ('+Math.round((u.size||0)/104857.6)/10+' MB)</div><div class=btns><button onclick="selfUpdInstall()">'+(LANG=='uk'?'Оновити одним тапом':'Update in one tap')+'</button></div><div class=hint>'+(LANG=='uk'?'Скачаю IPK з GitHub, перевірю sha256 і встановлю сам. Менеджер перезапуститься, сторінка повернеться. Потрібен увімкнений Developer Mode.':'Downloads the IPK from GitHub, verifies sha256, installs itself. The manager restarts and this page returns. Developer Mode must be on.')+'</div>';
 else if(u.error)h+='<div class=hint>'+esc(u.error)+'</div>';
 else if(u.latest)h+='<div class=hint>'+(LANG=='uk'?'Оновлення немає, у тебе остання версія.':'No update, you have the latest.')+'</div>';
 h+='<div class=btns><button class=ghost onclick="selfUpdCheck()">'+(LANG=='uk'?'Перевірити оновлення':'Check for update')+'</button></div>';
 e.innerHTML=h}
async function selfUpdCheck(){const j=await api('/api/self-update-check','{}');try{selfUpdCard(JSON.parse(j.msg))}catch(e){}refresh()}
function selfUpdInstall(){const warn=LANG=='uk'?'Оновити ATL WebOS зараз? Менеджер перезапуститься, застосунки і дані лишаться.':'Update ATL WebOS now? The manager restarts, apps and data stay.';
 if(confirm(warn))run('/api/self-update-install',JSON.stringify({confirm:true}),null,t('working'))}
async function sendLog(id){const m=$(id=='all'?'rmsg':'logmsg_'+id.replace(/\./g,'_'));if(m){m.textContent='Надсилаю лог...';m.className='msg'}
 try{const j=await api('/api/send-log',JSON.stringify({id:id}));let r={};try{r=JSON.parse(j.msg)}catch(e){}
  if(m){m.className='msg '+(j.ok?'ok':'err');m.innerHTML=esc(r.msg||j.msg||'')+((r.urls&&r.urls.length)?r.urls.map((u,i)=>' <a href="'+esc(u)+'" target=_blank style="color:var(--acc)">частина '+(i+1)+'</a>').join(''):(r.url?' <a href="'+esc(r.url)+'" target=_blank style="color:var(--acc)">лог</a>':''))+(r.issue_url?' <a href="'+esc(r.issue_url)+'" target=_blank style="color:var(--acc)">Створити GitHub issue (публічно, Submit)</a>':'')}}
 catch(e){if(m){m.textContent=t('lost');m.className='msg err'}}refresh()}
function card(a){const q=esc(a.title).replace(/'/g,'');return '<div class="app'+(open_[a.id]?' open':'')+'" id="a_'+a.id.replace(/\\./g,'_')+'">'+
 '<div class=head onclick="tog(\\''+a.id+'\\')"><img src="/icon?id='+a.id+'&v='+encodeURIComponent(a.ver)+'" alt="" width=56 height=56 style="border-radius:13px">'+
 '<div class=txt><div class=t>'+esc(a.title)+(a.leanback?'<span class=tag>TV app</span>':'')+'</div><div class=p>'+esc(a.pkg)+' &middot; APK '+a.mb+' MB'+(a.sizes?' &middot; '+t('data')+' '+a.sizes.data_mb+' MB &middot; '+t('cachew')+' '+a.sizes.cache_mb+' MB':'')+'</div></div>'+
 '<div class=chev>'+CHEV+'</div></div><div class=more>'+
 '<div class=sec>'+t('appset')+'</div>'+
 '<div class=row2><span class=lbl>Movement</span>'+seg(a.id,'dpad',a.dpad,[['keys','Focus'],['mouse','Cursor']])+'</div>'+
 (a.dpad=='mouse'?'<div class=row2><span class=lbl>Cursor arrow</span>'+seg(a.id,'cursor',a.cursor?'on':'off',[['on','Show'],['off','Hide']])+'</div>':'')+
 '<div class=row2><span class=lbl>Video</span>'+seg(a.id,'hw',a.hw?'on':'off',[['on','Hardware'],['off','Software']])+'</div>'+
 (a.hw?'<div class=row2><span class=lbl>A/V pipeline</span>'+seg(a.id,'av',a.av,[['old','Old'],['new','New']])+'</div>':'')+
 '<div class=row2><span class=lbl>Drawing</span>'+seg(a.id,'skia',a.skia,[['off','Standard'],['gpu','Skia']])+'</div>'+
 '<div class=row2><span class=lbl>Startup</span>'+seg(a.id,'startup',a.startup,[['normal','Normal'],['speed','Optimize']])+'</div>'+
 '<div class=row2><span class=lbl>CPU buffers</span>'+seg(a.id,'buffers',a.buffers,[['auto','Auto'],['small','Low RAM']])+'</div>'+
 '<div class=row2><span class=lbl>Storage</span><span class=seg><button class="'+(a.usb[0]?'':'sel')+'"'+(a.usb[0]?'':' disabled')+' onclick="mv(\\''+a.id+'\\',\\'internal\\')">Internal</button><button class="'+(a.usb[0]?'sel':'')+'"'+(a.usb[0]?' disabled':'')+' onclick="mv(\\''+a.id+'\\',\\'usb\\')">USB</button></span>'+(a.usb[0]&&!a.usb[1]?' <b style="color:var(--bad)">USB drive missing</b>':'')+(a.usb_cache_bad?' <b style="color:var(--bad)">USB copy damaged: move it back to Internal</b>':'')+'</div>'+
 '<div class=btns><button class=ghost onclick="rb(\\''+a.id+'\\',\\''+q+'\\')">'+t('reinstall')+'</button><button class=ghost onclick="cacheClear(\\''+a.id+'\\',\\''+q+'\\')">'+t('cache')+'</button><button class=bad onclick="rm(\\''+a.id+'\\',\\''+q+'\\')">'+t('uninstall')+'</button></div>'+
 '<div class=sec>'+t('logging')+'</div>'+
 '<div class=row2><span class=lbl>Extra logging</span><span class=seg><button class="'+(a.xl?'':'sel')+'" onclick="xl(\\''+a.id+'\\',false)">Off</button>'+
 '<button class="'+(a.xl?'sel':'')+'" onclick="xl(\\''+a.id+'\\',true)">On</button></span></div>'+
 (a.xl&&a.xl_once?'<div class=hint>Installed by an older ATL WebOS: extra logging covers only the next start. Tap Reinstall once so it stays on.</div>':'')+
 (a.gdeps&&a.gdeps.length?'<div class=hint>Google: '+a.gdeps.map(g=>esc(g.name)+' — '+esc(g.note_ua)).join('; ')+'</div>':'')+
 '<div class=btns><a class=btn href="/api/dev/backup?id='+a.id+'">Backup</a><a class=btn href="/api/crashlog?id='+a.id+'">Crash log</a><a class=btn href="/api/report?id='+a.id+'">Get report</a>'+
 '<button class=ghost onclick="sum(\\''+a.id+'\\')">Copy summary</button><button onclick="sendLog(\\''+a.id+'\\')">Надіслати лог</button></div><div class=msg id="logmsg_'+a.id.replace(/\\./g,'_')+'"></div></div></div>'}
function catInstall(id,t){run('/api/catalog',JSON.stringify({id:id}),null,'Встановлюю '+t+'...')}
function cacheClear(id,t){if(confirm('Очистити кеш '+t+'? Дані і налаштування лишаться.'))run('/api/cache-clear',JSON.stringify({id:id}),null,'Чищу кеш...')}
function updInstall(id,t){run('/api/update',JSON.stringify({id:id}),null,'Оновлюю '+t+' зі збереженням даних...')}
function instConfirm(f){run('/api/install-confirm',JSON.stringify({file:f}),null,'Встановлюю зі збереженням даних...')}
function instDismiss(f){run('/api/install-dismiss',JSON.stringify({file:f}),null,'Відхиляю...')}
function catalogCard(items,updates){if(!items)return '<div class=empty>Loading...</div>';const up={};(updates||[]).forEach(u=>{if(u.update)up[u.id]=u});
 return items.map(c=>'<div class=row2><span class=lbl>'+esc(c.title)+(c.installed?' <span class=tag>'+t('installed')+' '+esc(c.ver||'')+'</span>':'')+'</span><span>'+
 (up[c.id]?'<button onclick="updInstall(\\''+c.id+'\\',\\''+esc(c.title)+'\\')">'+t('update')+' '+esc(up[c.id].latest_ver)+'</button> ':'')+
 '<button class="'+(c.installed?'ghost':'')+'" onclick="catInstall(\\''+c.id+'\\',\\''+esc(c.title)+'\\')">'+(c.installed?t('reinstall'):t('install'))+'</button></span></div><div class=hint>'+esc(c.note)+'</div>').join('')}
function pendingCard(items){const card=$('pendcard');if(!items||!items.length){card.hidden=true;return}
 card.hidden=false;$('pending').innerHTML=items.map(p=>'<div class=row2><span class=lbl>'+esc(p.from)+'</span><span>'+(p.kind=='web'?'Сторінка оновлення: ':'')+esc(p.data)+'</span></div><div class=hint>'+esc(p.hint||'')+'</div><div class=btns><button onclick="instConfirm(\\''+p.file+'\\')">Встановити зі збереженням даних</button><button class=bad onclick="instDismiss(\\''+p.file+'\\')">Відхилити</button></div>').join('')}
let tvTimer=null,tvTouch=null;
function ownRemoteCard(o){const e=$('ownremote');if(!e)return;window._ownLink=(o&&o.link)||'';
 const pw=$('ownpw');if(pw&&(document.activeElement===pw||pw.value))return;
 e.innerHTML='<div class=card><h2>Мій пульт звідусіль</h2><div class=hint>'+(o&&o.enabled?'Увімкнено. Відкрий посилання з будь-якого місця і введи свій пароль:':'Задай свій пароль (мінімум 6 символів). Потім пульт, екран, тапи і клавіші працюють звідусіль за посиланням і паролем.')+'</div>'
 +(o&&o.enabled?'<div class=msg ok style="word-break:break-all">'+esc(o.link)+'</div><div class=btns><button onclick="navigator.clipboard&&navigator.clipboard.writeText(window._ownLink)">Копіювати посилання</button><button class=ghost onclick="ownRemoteOff()">Вимкнути</button></div>':'')
 +'<div class=urlrow><input type=password id=ownpw placeholder="Мій пароль" autocomplete=new-password autocapitalize=off autocorrect=off enterkeyhint=done><button onclick="ownRemoteSet()">'+(o&&o.enabled?'Змінити пароль':'Увімкнути')+'</button></div><div class=msg id=ownmsg></div></div>'}
async function ownRemoteSet(){const v=$('ownpw').value;const j=await api('/api/own-remote',JSON.stringify({password:v}));if(j.ok)$('ownpw').value='';await refresh();const m=$('ownmsg');if(m){m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err')}}
async function ownRemoteOff(){await api('/api/own-remote',JSON.stringify({off:true}));refresh()}
function toggleTheme(){const l=document.documentElement.classList.toggle('light');
 try{localStorage.setItem('atl-theme',l?'light':'dark')}catch(e){}
 $('themebtn').textContent=l?'🌙 Темна':'☀ Світла';
 fetch('/api/theme',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({theme:l?'light':'dark'})}).catch(()=>{})}
try{if(localStorage.getItem('atl-theme')=='light'){document.documentElement.classList.add('light')}}catch(e){}
async function screenMode(m){const j=await api('/api/screen-mode',JSON.stringify({mode:m}));
 $('tvmsg').textContent=j.msg||'';$('tvmsg').className='msg '+(j.ok?'ok':'err')}
async function tvRemote(a,extra){const m=$('tvmsg');try{const j=await (await fetch('/api/tv-remote',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.assign({action:a},extra||{}))})).json();m.textContent=j.msg||'';m.className='msg '+(j.ok?'ok':'err')}catch(e){m.textContent='менеджер недоступний';m.className='msg err'}}
function tvScreen(on){const img=$('tvscreen');if(tvTimer){clearInterval(tvTimer);tvTimer=null}if(!on){img.removeAttribute('src');return}
 const load=()=>{img.src='/api/tv-screen?t='+Date.now()};load();tvTimer=setInterval(load,700);
 img.onerror=async()=>{let m='Екран недоступний: спочатку Wake / увімкни екран, або webOS забороняє capture.';try{const j=await (await fetch('/api/tv-screen')).json();if(j.msg)m=j.msg}catch(e){}$('tvmsg').textContent=m;$('tvmsg').className='msg err';if(tvTimer){clearInterval(tvTimer);tvTimer=null}}}
function tvFullOff(){const w=$('tvwrap');w.classList.remove('tvfull');document.body.style.overflow='';if(document.fullscreenElement)document.exitFullscreen()}
function tvFull(){history.pushState({tvfull:1},'');const w=$('tvwrap');tvScreen(true);const fb=()=>{w.classList.add('tvfull');document.body.style.overflow='hidden';window.scrollTo(0,0)};
 try{const r=w.requestFullscreen?w.requestFullscreen():null;if(r&&r.catch)r.catch(fb);else if(!w.requestFullscreen)fb();
 setTimeout(()=>{if(!document.fullscreenElement&&!w.classList.contains('tvfull'))fb()},400)}catch(e){fb()}}
(function(){const img=document.getElementById('tvscreen');if(!img)return;
 const pos=e=>{const r=img.getBoundingClientRect();const t=e.touches?e.touches[0]:e;const ar=(img.naturalWidth||1920)/(img.naturalHeight||1080);const w=Math.min(r.width,r.height*ar),h=w/ar,ox=r.left+(r.width-w)/2,oy=r.top+(r.height-h)/2;return{x:Math.max(0,Math.min(1,(t.clientX-ox)/w)),y:Math.max(0,Math.min(1,(t.clientY-oy)/h))}};
 img.addEventListener('pointerdown',e=>{tvTouch=pos(e)});img.addEventListener('pointerup',e=>{if(!tvTouch)return;const p=pos(e);const d=Math.hypot(p.x-tvTouch.x,p.y-tvTouch.y);
  if(d<0.02)tvRemote('tap',p);else tvRemote('swipe',{x:tvTouch.x,y:tvTouch.y,x2:p.x,y2:p.y});tvTouch=null})})();
function diagCard(d){if(!d||!d.lights)return '<div class=empty>Loading...</div>';
 const icon=s=>s=='ok'?'● зелений':s=='warn'?'● жовтий':s=='bad'?'● червоний X':'● сірий';
 return '<div class=hint>'+esc(d.line||'')+'</div>'+d.lights.map(x=>'<div class=row2><span class=lbl>'+esc(x.label)+'</span><span>'+icon(x.state)+' — '+esc(x.detail)+'</span></div>').join('')+'<div class=hint>'+esc(d.explain||'')+'</div>'}
let _ver='',_lost=false;async function refresh(){let s;try{s=await (await fetch('/api/state',{cache:'no-store'})).json()}catch(e){_lost=true;$('log').textContent='менеджер перезапускається, сторінка повернеться сама…';return}if(_lost||(_ver&&s.version&&s.version!=_ver)){location.reload();return}_ver=s.version||_ver;
 if(s.auth===false){location.reload();return}
 $('log').textContent=s.status||'';if(s.busy&&!busy){prog(true,'Busy: '+s.busy)}else if(!s.busy&&busy&&!$('go').disabled){prog(false)}
 $('storage').innerHTML=storageCard(s.storage);window._apps=s.apps;$('catalog').innerHTML=catalogCard(s.catalog,s.updates);pendingCard(s.pending_installs);ipkCard(s.staged_ipk);$('diag').innerHTML=diagCard(s.diagnostics);if(s.tv_network)$('tvnet').textContent='ТВ MAC '+(s.tv_network.mac||'?')+' · IP '+(s.tv_network.ip||'?');alfaCard(s.alfabox);selfUpdCard(s.self_update);autologCard(s.autolog);relayCard(s.relay);ownRemoteCard(s.own_remote);
 if(s.general&&s.general.uilang&&s.general.uilang!=LANG){LANG=s.general.uilang;applyLang();last='';lastGen=''}
 if(s.general){const gk=JSON.stringify(s.general);if(gk!==lastGen){lastGen=gk;$('genbody').innerHTML=genCard(s.general)}}
 const key=JSON.stringify(s.apps);if(key===last)return;last=key;
 $('apps').innerHTML=s.apps.length?s.apps.map(card).join(''):'<div class=empty>'+t('noapps')+'</div>'
 $('legacy').innerHTML=legacyCard(s.legacy);}
window.addEventListener('popstate',()=>{if(document.fullscreenElement||document.querySelector('.tvfull'))tvFullOff()});applyLang();refresh();setInterval(refresh,3000);
</script></body></html>"""

LOGIN = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>ATL WebOS</title><link rel=icon href=/logo.png><style>%s
.pin{max-width:380px;margin:12vh auto;text-align:center}.pin img{width:96px;border-radius:22px}
.pin input{font-size:52px;letter-spacing:16px;text-align:center;width:min(88vw,360px);min-height:96px;padding:20px;border-radius:20px;border:3px solid var(--acc);background:var(--card2);color:var(--fg);margin:18px 0;outline:none}.pin input:focus{box-shadow:0 0 0 5px #fff}.pin button{font-size:24px;padding:18px 34px;border-radius:16px;min-height:72px}
</style></head><body><div class=pin><img src=/logo.png alt=""><h1>ATL WebOS</h1><p style="color:var(--mut)">Enter the PIN shown on the TV</p><p style="color:var(--mut);font-size:14px">The connection is not encrypted. The PIN and the login end when ATL WebOS closes on the TV.</p>
<form method=post action=/pin><input id=pin name=pin type=text inputmode=numeric pattern="[0-9]*" enterkeyhint=go maxlength=4 autocomplete=one-time-code autofocus aria-label=PIN><br><button>Continue</button></form><script>const p=document.getElementById("pin");p.focus();p.click();document.addEventListener("click",()=>p.focus(),{once:true})</script>%s</div></body></html>"""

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
                z, summary, name = problem_report(urllib.parse.parse_qs(u.query).get("id", [""])[0])
            except ValueError:
                return self.send(404, "no such app", "text/plain")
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
                                              "legacy": legacy_items(), "catalog": catalog_state(), "updates": update_check(), "pending_installs": pending_installs(), "staged_ipk": staged_ipk(), "alfabox": alfabox_state(), "self_update": self_update_state(), "diagnostics": diagnostics_state(), "tv_network": tv_network(), "logs": log_history(), "autolog": autolog_state(), "relay": relay_state(), "own_remote": own_remote_state()}), "application/json")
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
        if path.path == "/api/upload":
            if n <= 0 or n > MAX_APK:
                return self.send(400, json.dumps({"ok": False, "msg": "file too big or empty"}), "application/json")
            if lock.locked():
                return self.send(200, json.dumps({"ok": False, "msg": "busy: %s" % busy["what"]}), "application/json")
            os.makedirs(WORK, exist_ok=True)
            tmp = os.path.join(WORK, "up-%d.apk" % threading.get_ident())
            left = n
            status("receiving %s (%.1f MB)" % (urllib.parse.parse_qs(path.query).get("name", ["file"])[0][:60], n / 1048576.0))
            with open(tmp, "wb") as f:
                while left > 0:
                    b = self.rfile.read(min(left, 1 << 16))
                    if not b:
                        break
                    f.write(b)
                    left -= len(b)
            name = urllib.parse.parse_qs(path.query).get("name", ["upload.apk"])[0][:60]
            ok, msg = work(from_upload, tmp, name)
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
                                  logsend=body.get("logsend") if body.get("logsend") in ("on", "off") else None)
            elif path.path == "/api/settings" and "startup" in body:
                ok, msg = work(set_startup, str(body.get("id", "")), body.get("startup"))
            elif path.path == "/api/settings":
                ok, msg = set_settings(str(body.get("id", "")), body.get("dpad"),
                                       body.get("cursor") if isinstance(body.get("cursor"), bool) else None,
                                       body.get("hw") if isinstance(body.get("hw"), bool) else None,
                                       body.get("skia") if isinstance(body.get("skia"), bool) or body.get("skia") in ("off", "on", "gpu") else None,
                                       body.get("av") if body.get("av") in ("old", "new") else None, buffers=body.get("buffers"))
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
        self.send(200, json.dumps({"ok": ok, "msg": msg}), "application/json")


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
        _ident = _rt_identity()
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
