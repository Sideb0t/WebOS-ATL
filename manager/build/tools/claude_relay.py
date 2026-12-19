#!/usr/bin/env python3
"""Muse side of the TV relay. Token from ATL_RELAY_TOKEN env (never commit it).
Usage: claude_relay.py status|log [id]|launch <id>|stop <id>|screenshot|tap x y|key ok|install catalog:<id>|install <https-url>
Sends HMAC-signed command to the secret outbound topic, waits for signed reply."""
import hashlib, hmac, json, os, secrets, sys, time, urllib.request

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
    req = urllib.request.Request("https://ntfy.sh/" + topic(token),
                                 data=json.dumps(env, ensure_ascii=False).encode(),
                                 headers={"User-Agent": "claude-relay/1"})
    urllib.request.urlopen(req, timeout=15).read()
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            r = urllib.request.urlopen(
                "https://ntfy.sh/%s/json?poll=1&since=%d" % (topic(token, "-r"), env["ts"] - 5),
                timeout=20)
            for line in r.read().decode("utf-8", "replace").splitlines():
                try:
                    resp = json.loads(json.loads(line).get("message") or "{}")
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
        time.sleep(3)
    sys.exit("no reply from TV (manager alive? relay enabled?)")

if __name__ == "__main__":
    sys.exit(main())
