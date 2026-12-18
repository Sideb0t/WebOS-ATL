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
src=open(os.path.join(ROOT,"manager","build","manager","nrmgr.py"),encoding="utf-8").read()
for token in ("turnOnScreen","turnOffScreen","Wake-on-LAN","getPointerInputSocket","executeOneShot",
              "pending_installs_watch","createToast","diagnostics_state","Mali-G52","Starfish/NDL",
              "/api/tv-remote","/api/tv-screen","tvRemote('tap'","tvRemote('swipe'"):
 check("manager "+token,token in src)
p=open(os.path.join(ROOT,"runtime-build","patchset","atl","zz95135-tv32-stream-view-to-player-not-web-update.patch"),encoding="utf-8").read()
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
nrmgr.tv_network=lambda:{"mac":"aa:bb:cc:dd:ee:ff","ip":"192.168.68.54"}
check("wake panel",nrmgr.tv_remote("wake_panel")[0] and "turnOnScreen" in calls[-1][0])
check("ok key",nrmgr.tv_remote("ok")[0] and calls[-1][1].get("key")=="ENTER")
check("volume",nrmgr.tv_remote("volup")[0] and "volumeUp" in calls[-1][0])
# video opened no frame = warn not grey
check("video no-frame warn",nrmgr._video_outcome("x ] atlvdec: OPEN codec=h264 y")[0]=="warn")
# pending web hint
tmp=tempfile.mkdtemp(); nrmgr.INSTALL_REQ_DIR=tmp
open(os.path.join(tmp,"install-test.req"),"w").write("kind=web\ndata=https://example.com/update.html\npackage=com.example\n")
pend=nrmgr.pending_installs()
check("pending web hint",pend and "підтвердження" in pend[0]["hint"])
print("FAILURES",len(fails)); sys.exit(1 if fails else 0)
