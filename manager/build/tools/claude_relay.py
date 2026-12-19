#!/usr/bin/env python3
"""Muse side of the TV relay. Token from ATL_RELAY_TOKEN env (never commit it).
Usage: claude_relay.py status|log [id]|launch <id>|stop <id>|screenshot|tap x y|key ok|install catalog:<id>|install <https-url>
Sends HMAC-signed command to the secret outbound topic, waits for signed reply."""
import concurrent.futures, hashlib, hmac, json, os, secrets, sys, time, urllib.parse, urllib.request

# ntfy.sh unreachable from assistant VM (proxy 403); these answered GET publish+poll (2026-12-19)
BASES=("https://ntfy.adminforge.de","https://ntfy.hostux.net","https://ntfy.envs.net")
def _one_publish(base,topic,msg):
    try:
        urllib.request.urlopen(urllib.request.Request(base+"/"+topic+"/publish?message="+urllib.parse.quote(msg),headers={"User-Agent":"atl-relay/1"}),timeout=8).read()
        return 1
    except Exception as e:
        print("publish",base,"failed",repr(e)[:90],file=sys.stderr); return 0
def publish(topic,msg):
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        return sum(ex.map(lambda b:_one_publish(b,topic,msg),BASES))
def _one_poll(base,topic,since):
    msgs=[]
    try:
        r=urllib.request.urlopen(urllib.request.Request("%s/%s/json?poll=1&since=%d"%(base,topic,since),headers={"User-Agent":"atl-relay/1"}),timeout=8)
        for line in r.read().decode("utf-8","replace").splitlines():
            try:
                m=json.loads(line).get("message")
                if m: msgs.append(m)
            except Exception: pass
    except Exception: pass
    return msgs
def poll(topic,since):
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        out=[]
        for m in ex.map(lambda b:_one_poll(b,topic,since),BASES): out+=m
        return out

def topic(token, suffix=""):
    return "atl-relay-" + hashlib.sha256(token.encode()).hexdigest()[:40] + suffix

def main():
    token = os.environ.get("ATL_RELAY_TOKEN", "")
    if not token:
        sys.exit("ATL_RELAY_TOKEN not set (token from manager page after PIN consent)")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    args = {}
    if cmd in ("log", "launch", "stop"):
        args["id"] = sys.argv[2] if len(sys.argv) > 2 else "all"
    elif cmd == "tap":
        args = {"x": float(sys.argv[2]), "y": float(sys.argv[3])}
    elif cmd == "key":
        args = {"key": sys.argv[2]}
    elif cmd == "install":
        v = sys.argv[2]
        args = {"catalog": v[8:]} if v.startswith("catalog:") else {"url": v}
    env = {"cmd": cmd, "args": args, "ts": int(time.time()), "nonce": secrets.token_hex(8)}
    canon = json.dumps({k: env[k] for k in ("cmd", "args", "ts", "nonce")},
                       sort_keys=True, ensure_ascii=False).encode()
    env["sig"] = hmac.new(token.encode(), canon, hashlib.sha256).hexdigest()
    if not publish(topic(token), json.dumps(env, ensure_ascii=False)):
        sys.exit("publish failed on all relay bases")
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            for line in poll(topic(token, "-r"), env["ts"] - 5):
                try:
                    resp = json.loads(line or "{}")
                except Exception:
                    continue
                if resp.get("nonce") != env["nonce"]:
                    continue
                want = hmac.new(token.encode(), json.dumps(
                    {k: resp[k] for k in ("nonce", "ok", "msg", "ts")},
                    sort_keys=True, ensure_ascii=False).encode(), hashlib.sha256).hexdigest()
                if not hmac.compare_digest(str(resp.get("sig") or ""), want):
                    sys.exit("reply HMAC mismatch - not from the TV")
                print(resp["msg"])
                return 0 if resp["ok"] else 1
        except Exception:
            pass
        time.sleep(1)
    sys.exit("no reply from TV (manager alive? relay enabled?)")

if __name__ == "__main__":
    sys.exit(main())
