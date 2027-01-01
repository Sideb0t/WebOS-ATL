#!/usr/bin/env python3
"""v253: TV remote/screen/touch, stream-to-player, web-update visibility, GPU/AV diagnostics."""
import os, sys, tempfile
ROOT=os.path.join(os.path.dirname(os.path.abspath(__file__)),"..","..","..")
sys.path.insert(0,os.path.join(ROOT,"manager","build","manager"))
import nrmgr
fails=[]
def check(n,c):
 print(("ok  " if c else "FAIL"),n)
 if not c:fails.append(n)
src=(open(os.path.join(ROOT,"manager","build","manager","nrmgr.py"),encoding="utf-8").read()
     + open(os.path.join(ROOT,"manager","build","manager","assets","launcher.sh"),encoding="utf-8").read()
     + open(os.path.join(ROOT,"manager","build","manager","assets","manager.js"),encoding="utf-8").read())
for token in ("clock.req","Wake-on-LAN","getPointerInputSocket","executeOneShot",
              "pending_installs_watch","createToast","diagnostics_state","Mali-G52","Starfish/NDL",
              "/api/tv-remote","/api/tv-screen","tvRemote('tap'","tvRemote('swipe'"):
 check("manager "+token,token in src)
p=open(os.path.join(ROOT,"runtime-build","patchset","atl","zzzz9999-tv32-fork-merged-delta-external-launch-identity-peer-players.patch"),encoding="utf-8").read()
for token in ("boolean media","!media &&","atlMatchesType(intent.getType())","peer candidate","tryLaunch action="):
 check("patch "+token,token in p)
# WoL packet via fake socket
sent=[]
class FakeSock:
 def setsockopt(self,*a):pass
 def sendto(self,pkt,addr):sent.append((pkt,addr))
 def close(self):pass
real=nrmgr.socket.socket; nrmgr.socket.socket=lambda *a,**k:FakeSock()
try: ok,msg=nrmgr.wol_send("aa:bb:cc:dd:ee:ff","192.168.68.54")
finally: nrmgr.socket.socket=real
check("wol magic packet",ok and sent and len(sent[0][0])==102 and sent[0][0][6:12]==bytes.fromhex("aabbccddeeff"))
# remote key mapping via fake luna
calls=[]; nrmgr._luna_try=lambda uri,payload,timeout=8:(calls.append((uri,payload)),(True,'{"returnValue":true}'))[1]
def _no_ssap(*a,**k): raise OSError("SSAP парування: no ssap in test")
nrmgr.ssap_request=_no_ssap; nrmgr._ssap_button=_no_ssap; nrmgr._ssap_pointer=_no_ssap; nrmgr._atl_fifo_key=lambda code:0
nrmgr.tv_network=lambda:{"mac":"aa:bb:cc:dd:ee:ff","ip":"192.168.68.54"}
nrmgr.RUN=tempfile.mkdtemp()
check("wake overlay",nrmgr.tv_remote("wake_panel")[0] and not nrmgr.dark_mode())
check("sleep overlay no power",nrmgr.tv_remote("sleep_panel")[0] and nrmgr.dark_mode())
check("relay tap wakes",nrmgr.relay_exec({"cmd":"tap","args":{"x":0.5,"y":0.5}})[0] and not nrmgr.dark_mode())
check("ok key",nrmgr.tv_remote("ok")[0] and calls[-1][1].get("key")=="ENTER")
check("volume",nrmgr.tv_remote("volup")[0] and "volumeUp" in calls[-1][0])
# video opened no frame = warn not grey
check("video no-frame warn",nrmgr._video_outcome("x ] atlvdec: OPEN codec=h264 y")[0]=="warn")
# pending web hint
tmp=tempfile.mkdtemp(); nrmgr.INSTALL_REQ_DIR=tmp
open(os.path.join(tmp,"install-test.req"),"w").write("kind=web\ndata=https://example.com/update.html\npackage=com.example\n")
pend=nrmgr.pending_installs()
check("pending web hint",pend and "підтвердження" in pend[0]["hint"])
print("FAILURES",len(fails))

# SSAP websocket frame encode/decode (masked client frame, unmasked server frame)
import socket as _sock
a,b=_sock.socketpair(); ws=object.__new__(nrmgr._WS); ws.sock=a; ws.buf=b""
ws.send_text("type:button\nname:ENTER\n\n"); raw=b.recv(4096)
check("ws masked frame",raw[0]==0x81 and raw[1]&0x80 and len(raw)>6)
b.sendall(bytes([0x81,5])+b"hello"); check("ws recv text",ws.recv_text(timeout=2)=="hello"); a.close(); b.close()
# SSAP button route first, FIFO fallback inside ATL
nrmgr._ssap_button=lambda name: True
check("ssap ok key",nrmgr.tv_remote("ok")[0] and "SSAP" in nrmgr.tv_remote("ok")[1])
nrmgr._ssap_button=_no_ssap; nrmgr._luna_try=lambda uri,payload,timeout=8:(False,"denied")
nrmgr._atl_fifo_key=lambda code:1
ok,msg=nrmgr.tv_remote("down"); check("fifo fallback nav",ok and "всередину ATL" in msg)
nrmgr._atl_fifo_key=lambda code:0
ok,msg=nrmgr.tv_remote("down"); check("nav honest limit UA",not ok and "парування" in msg)
# tap honest limit mentions pairing
ok,msg=nrmgr.tv_remote("tap",{"x":0.5,"y":0.5}); check("tap honest limit",not ok and "SSAP" in msg)
# once-only cache: stamp is boot sizes only, old IMAGE stamp accepted
check("prep stamp sizes only",len(nrmgr.prep_stamp().split())<=2)
tmp2=tempfile.mkdtemp(); cache=os.path.join(tmp2,nrmgr.PREFIX+"x",nrmgr.ART_CACHE); os.makedirs(cache)
open(os.path.join(cache,".atl-prep"),"w").write("oldimage.img 111 222")
real_apps=nrmgr.APPS; nrmgr.APPS=tmp2
check("old stamp accepted",not nrmgr._cache_stale(nrmgr.PREFIX+"x","111 222"))
check("new runtime stale",nrmgr._cache_stale(nrmgr.PREFIX+"x","999 222"))
nrmgr.APPS=real_apps
for token in ("prep-attempts.json","кожен один раз","оновлюю застосунок","tv_sendlog_loop","лог №%s надіслано","ssap-client-key","getPointerInputSocket"):
 check("once/log/ssap "+token,token in src)
nrui=open(os.path.join(ROOT,"manager","build","manager","nrui.c"),encoding="utf-8").read()
for token in ("Надіслати лог","sendlog.req","button.sendlog","on_sendlog"):
 check("nrui "+token,token in nrui)
print("FAILURES2",len(fails)); sys.exit(1 if fails else 0)
