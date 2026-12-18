#!/usr/bin/env python3
"""atldev: developer-mode CLI for ATL WebOS (not ADB).

Talks to the manager page API (port 8792) with the PIN shown on the TV. Developer mode must be
switched on in the manager page (General settings -> Developer mode); it is off by default and
every /api/dev/* endpoint refuses while it is off. There is no adbd in ATL and no Android system
to attach one to, so this is the honest equivalent: logs, launch/stop, install, and a shell as
the manager user in an app's folder (an app jail cannot be entered from the manager).

  atldev.py --host 192.168.1.20 --pin 1234 apps
  atldev.py --host 192.168.1.20 --pin 1234 log <appid> [app.log] [tail]
  atldev.py --host 192.168.1.20 --pin 1234 launch|stop <appid>
  atldev.py --host 192.168.1.20 --pin 1234 shell [<appid>] <command...>
  atldev.py --host 192.168.1.20 --pin 1234 install <file.apk>
  atldev.py --host 192.168.1.20 --pin 1234 crashlog <appid>
  atldev.py --host 192.168.1.20 --pin 1234 backup <appid> <file.tar.gz> [--cache] [--apk] [--ab]
  atldev.py --host 192.168.1.20 --pin 1234 restore <appid> <file.tar.gz>   (overwrites app data!)
Host/PIN also from ATLDEV_HOST / ATLDEV_PIN. Stdlib only.
"""
import json
import os
import sys
import urllib.parse
import urllib.request


class Client:
    def __init__(self, host, pin):
        self.base = "http://%s:8792" % host
        data = urllib.parse.urlencode({"pin": pin}).encode()
        req = urllib.request.Request(self.base + "/pin", data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                cookie = r.headers.get("Set-Cookie", "")
        except Exception as e:  # redirect to / carries the cookie in some stacks
            cookie = getattr(getattr(e, "headers", None), "get", lambda k, d="": d)("Set-Cookie", "")
            if not cookie:
                raise SystemExit("PIN login failed: %s" % e)
        self.cookie = cookie.split(";")[0]
        if "nrsid=" not in self.cookie:
            raise SystemExit("PIN login failed (wrong PIN or locked)")

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Cookie": self.cookie, "Content-Type": "application/json"},
                                     method="POST" if body is not None else "GET")
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())

    def upload(self, path):
        name = os.path.basename(path)
        with open(path, "rb") as f:
            data = f.read()
        req = urllib.request.Request(self.base + "/api/upload?name=" + urllib.parse.quote(name),
                                     data=data, headers={"Cookie": self.cookie}, method="POST")
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read().decode())


def main(argv):
    host = os.environ.get("ATLDEV_HOST", "")
    pin = os.environ.get("ATLDEV_PIN", "")
    args = []
    i = 0
    while i < len(argv):
        if argv[i] == "--host" and i + 1 < len(argv):
            host, i = argv[i + 1], i + 2
        elif argv[i] == "--pin" and i + 1 < len(argv):
            pin, i = argv[i + 1], i + 2
        else:
            args.append(argv[i])
            i += 1
    if not host or not pin or not args:
        print(__doc__)
        return 2
    c = Client(host, pin)
    cmd, rest = args[0], args[1:]
    if cmd == "apps":
        st = c.call("/api/state")
        for a in st.get("apps", []):
            print("%s\t%s\t%s" % (a["id"], a.get("pkg", ""), a.get("title", "")))
        print("developer mode:", st.get("general", {}).get("devmode", "off"))
        return 0
    if cmd == "install" and rest:
        r = c.upload(rest[0])
    elif cmd == "log" and rest:
        q = urllib.parse.urlencode({"id": rest[0], "file": rest[1] if len(rest) > 1 else "app.log",
                                    "tail": rest[2] if len(rest) > 2 else "200"})
        r = c.call("/api/dev/log?" + q)
    elif cmd == "crashlog" and rest:
        req = urllib.request.Request(c.base + "/api/crashlog?id=" + urllib.parse.quote(rest[0]),
                                     headers={"Cookie": c.cookie})
        with urllib.request.urlopen(req, timeout=60) as r:
            print(r.read().decode())
        return 0
    elif cmd == "backup" and len(rest) >= 2:
        q = urllib.parse.urlencode({"id": rest[0], "cache": "0" if "--no-cache" in rest else "1"})
        req = urllib.request.Request(c.base + ("/api/dev/backup-ab?id=" + urllib.parse.quote(rest[0]) if "--ab" in rest else "/api/dev/backup?" + q), headers={"Cookie": c.cookie})
        with urllib.request.urlopen(req, timeout=600) as r:
            data = r.read()
        if data[:1] == b"{":
            print(data.decode()); return 1
        open(rest[1], "wb").write(data)
        print("backup written: %s (%d bytes). It may contain tokens/accounts -- keep it local, never upload." % (rest[1], len(data)))
        return 0
    elif cmd == "restore" and len(rest) == 1 and rest[0].endswith(".ab"):
        print("Restore .ab into the matching installed app (overwrites its data). Type yes:")
        if input().strip() != "yes":
            print("cancelled"); return 1
        data = open(rest[0], "rb").read()
        req = urllib.request.Request(c.base + "/api/dev/restore-ab", data=data,
                                     headers={"Cookie": c.cookie}, method="POST")
        with urllib.request.urlopen(req, timeout=600) as r:
            r = json.loads(r.read().decode())
        print(r.get("msg", "")); return 0 if r.get("ok") else 1
    elif cmd == "restore" and len(rest) >= 2:
        print("Restore overwrites the app data of %s. Type yes to continue:" % rest[0])
        if input().strip() != "yes":
            print("cancelled"); return 1
        data = open(rest[1], "rb").read()
        req = urllib.request.Request(c.base + "/api/dev/restore?id=" + urllib.parse.quote(rest[0]),
                                     data=data, headers={"Cookie": c.cookie}, method="POST")
        with urllib.request.urlopen(req, timeout=600) as r:
            r = json.loads(r.read().decode())
        print(r.get("msg", "")); return 0 if r.get("ok") else 1
    elif cmd in ("launch", "stop") and rest:
        r = c.call("/api/dev/" + cmd, {"id": rest[0]})
    elif cmd == "shell" and rest:
        appid = rest[0] if rest[0].startswith("io.github.") else ""
        r = c.call("/api/dev/shell", {"id": appid, "cmd": " ".join(rest[1:] if appid else rest)})
    else:
        print(__doc__)
        return 2
    print(r.get("msg", ""))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
