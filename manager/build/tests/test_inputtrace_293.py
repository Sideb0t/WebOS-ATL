#!/usr/bin/env python3
"""293: InputTrace (one line per click/OK/scroll/key, bounded 4000 lines, on by default) and its
privacy masking (Pally seq 647, Cue seq 649, Instinct seq 653).

The ATL InputTrace lives in the ATL patchset (a Java class plus native hooks) and cannot run on the
host, so this test checks the real patch artifact: it extracts InputTrace.java from the patch,
compiles its redaction regex table with Python's re and runs sample view texts/tokens/exceptions
through the exact patterns, checks the password/PIN/OTP detection words, the bounded budget and
that KeyTrace (DpadFocus) and the native hooks suppress/feed the trace. The manager toggle
(general.conf INPUTTRACE + ENV_ATL_INPUT_TRACE) is executed against a temporary general.conf.
Run: python3 manager/build/tests/test_inputtrace_293.py
"""
import codecs
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
PATCH = os.path.join(ROOT, "runtime-build", "patchset", "atl",
                     "zzzzz93637-tv32-InputTrace-click-OK-scroll-key-and-key-masking.patch")
sys.path.insert(0, os.path.join(ROOT, "manager", "build", "manager"))

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


patch_text = open(PATCH, encoding="utf-8").read()

# ---- the added InputTrace.java (new file of the patch) ----
m = re.search(r"diff --git a/src/api-impl/android/atl/InputTrace\.java b/src/api-impl/android/atl/InputTrace\.java"
              r".*?(?=\ndiff --git |\Z)", patch_text, re.S)
check("ATL patch adds InputTrace.java", m is not None)
java = "\n".join(l[1:] for l in m.group(0).splitlines() if l.startswith("+") and not l.startswith("+++"))
check("InputTrace is in package android.atl", "package android.atl;" in java)
check("InputTrace logs under tag InputTrace", 'TAG = "InputTrace"' in java and "Log.i(TAG, safe)" in java)

# ---- budget: 4000 lines per process by default, on when ATL_INPUT_TRACE is unset ----
default_budget = re.search(r"DEFAULT_LINES = (\d+)", java)
check("InputTrace default budget is 4000", default_budget is not None and default_budget.group(1) == "4000")
check("env var is ATL_INPUT_TRACE", "System.getenv(\"ATL_INPUT_TRACE\")" in java)
check("unset ATL_INPUT_TRACE keeps the 4000 default (on by default)",
      re.search(r"budget = DEFAULT_LINES;\s*\n\s*String s = null;", java) is not None)
check("ATL_INPUT_TRACE=0 / off disables", '"off"' in java and '"0"' not in java or "n > 0 ? n : 0" in java)
check("bounded emit stops after the budget", "if (left <= 0)\n\t\t\treturn;" in java or "if (left <= 0)" in java)
check("last line says the budget is used up", "--left == 0" in java and "InputTrace budget used up" in java)
check("one line per action: click/OK/scroll/key",
      all(k in java for k in ('" type="', 'type=scroll', '"click"', '"OK"', 'type=key')))

# ---- redaction regexes: extract the exact Java table and apply the real patterns ----
rules = re.findall(r'\{"(<[^"]+>)"\s*,\s*"((?:[^"\\]|\\.)*)"\}', java)
check("redaction table parsed (email/token/jwt/secret/url)", len(rules) >= 5)


def jdecode(s):
    return codecs.decode(s, "unicode_escape")


def redact(text):
    for rep, pat in rules:
        text = re.compile(jdecode(pat)).sub(rep, text)
    return text


samples = [
    ("email", "write to user.name+tag@example.co.uk now", "user.name+tag@example.co.uk", "<email>"),
    ("github token", "token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", "<token>"),
    ("bearer token", "Authorization: Bearer abcdefgh12345678", "abcdefgh12345678", "<"),
    ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
     "eyJhbGciOiJIUzI1NiJ9", "<jwt>"),
    ("password=...", "password=hunter2", "hunter2", "<secret>"),
    ("url query token", "https://example.com/login?token=abc123456&x=1", "abc123456", "<"),
    ("long mixed token", "id=AbCdEfGhIjKlMnOpQrStUvWxYz0123456789", "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789", "<token>"),
]
for name, raw, secret, expect in samples:
    out = redact(raw)
    check("redacts %s" % name, secret not in out and expect in out)
check("plain UI text stays readable", redact("ОТМЕНА") == "ОТМЕНА")
check("plain https URL without query stays", redact("https://example.com/plain") == "https://example.com/plain")

# ---- masking happens before writing: password fields show *** ----
check("secret field text becomes ***", 'if (isSecretView(v))\n\t\t\treturn "***";' in java.replace("\r", ""))
check("password inputType variations checked", all(k in java for k in ("0x80", "0x90", "0xe0", "0x10")))
check("password heuristics on class/id/hint", "looksSecret(cls)" in java and "looksSecret(id)" in java and "looksSecret(hs)" in java)
check("numeric one-time code in an input field is secret", "DIGITS_CODE" in java and "[0-9]{4,8}" in java)
check("TextView stores inputType (setInputType/getInputType/raw + android:inputType)",
      all(k in patch_text for k in ("atlInputType", "TextView_inputType", "public void setInputType(int type)",
                                    "public void setRawInputType(int type)", "public int getInputType()")))

words_m = re.search(r"SECRET_WORDS = \{(.*?)\};", java, re.S)
secret_words = re.findall(r'"([^"]+)"', words_m.group(1)) if words_m else []


def looks_secret(s):
    t = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s).lower()
    tokens = re.findall(r"[^\W_]+", t, re.UNICODE)
    for w in tokens:
        for k in secret_words:
            if w == k or (len(k) >= 5 and (w.startswith(k) or w.endswith(k))):
                return True
    return False


for s, want in [("EditTextPassword", True), ("PinView", True), ("sms_code", True), ("otp_input", True),
                ("Введите пароль", True), ("input_pin", True), ("mapping", False), ("button_ok", False),
                ("android.widget.TextView", False), ("com.dkc7dev.embedviewer:id/button_ok", False)]:
    check("secret heuristic %s -> %s" % (s, want), looks_secret(s) is want)

# ---- one line format carries time, type, coords, target, handled, activity, first exception ----
for field in ("t=", "type=", " x=", " y=", "view=", "id=", "text=\"", "handled=", "activity=", "exc="):
    check("line has %r" % field, field in java)
check("click result traces the exception thrown by the click listener", "clickResult(this, false, ex)" in patch_text)
check("exception + Activity are on the click line", 'append(" exc=")' in java and 'append(" activity=")' in java)
check("clickResult catches RuntimeException and Error (IllegalAccessError)", patch_text.count("clickResult(this, false, ex)") >= 2)
check("pointer click kinds: click from native pointer(), OK from onKeyUp", "pendingKind = \"click\"" in java and "pendingKind = \"OK\"" in java)

# ---- KeyTrace suppression in password/PIN/OTP fields (Instinct seq 653) ----
check("DpadFocus.traceKey checks InputTrace.secretAmong and notes without key data",
      "InputTrace.secretAmong(target, gtkFocus, current)" in patch_text and "InputTrace.noteSecret(secret)" in patch_text)
check("DpadFocus.trace skips KeyTrace lines while a secret field has focus",
      "if (InputTrace.isSecretFocus(current))" in patch_text)
check("DpadFocus DEBUG key logs skip secret fields too",
      "DEBUG && !InputTrace.isSecretFocus(v)" in patch_text and "DEBUG && e.getAction() == KeyEvent.ACTION_DOWN && !InputTrace.isSecretFocus(current)" in patch_text)
check("secret key note has no key code or character (masked *** note only)",
      'note=password-field-input-hidden' in java and 'masked=\\"***\\"' in java)

# ---- native hooks: pointer point before performClick, scroll line ----
check("native pointer hook before on_click performClick",
      patch_text.count("atl_input_trace_pointer(env, widget, x, y);") >= 1)
check("native pointer hook in redirect tap and group tap and custom performClick",
      "atl_input_trace_pointer(env, from, fx, fy);" in patch_text and
      "atl_input_trace_pointer(env, widget, x, y);" in patch_text and
      "atl_input_trace_pointer(env, gtk_event_controller_get_widget(GTK_EVENT_CONTROLLER(gesture)), x, y);" in patch_text)
check("scroll controller writes one scroll line with the handled result",
      "atl_input_trace_scroll(env, trace_view, raw_x, raw_y, ret);" in patch_text)
check("native helpers cache pointer/scroll signatures", '"(DD)V"' in patch_text and '"(Landroid/view/View;DDZ)V"' in patch_text)
check("View.onTouchEventInternal sets the pointer point", "InputTrace.pointer(event.getRawX(), event.getRawY())" in patch_text)
check("AdapterView item clicks traced too", "performItemClick" in patch_text and "InputTrace.clickResult(target, result, null)" in patch_text)

# ---- manager toggle: on by default, off writes ENV_ATL_INPUT_TRACE=0 ----
import nrmgr  # noqa: E402

old_general = nrmgr.GENERAL
try:
    with tempfile.TemporaryDirectory() as td:
        nrmgr.GENERAL = os.path.join(td, "general.conf")
        g = nrmgr.read_general()
        check("manager default INPUTTRACE is on", g.get("inputtrace") == "on")
        text = nrmgr._general_text(g)
        check("general.conf on writes ENV_ATL_INPUT_TRACE=4000",
              "INPUTTRACE=1" in text and "ENV_ATL_INPUT_TRACE=4000" in text)
        ok, _ = nrmgr.set_general(inputtrace="off")
        check("set_general(inputtrace=off) saves", ok)
        saved = open(nrmgr.GENERAL).read()
        check("general.conf off writes INPUTTRACE=0 and ENV_ATL_INPUT_TRACE=0",
              "INPUTTRACE=0" in saved and "ENV_ATL_INPUT_TRACE=0" in saved)
        check("read_general reads off back", nrmgr.read_general().get("inputtrace") == "off")
        nrmgr.set_general(inputtrace="on")
        check("toggle back on writes 4000", "ENV_ATL_INPUT_TRACE=4000" in open(nrmgr.GENERAL).read())
finally:
    nrmgr.GENERAL = old_general

nrmgr_src = open(os.path.join(ROOT, "manager", "build", "manager", "nrmgr.py"), encoding="utf-8").read()
js = open(os.path.join(ROOT, "manager", "build", "manager", "assets", "manager.js"), encoding="utf-8").read()
check("manager API accepts inputtrace on/off",
      'inputtrace=body.get("inputtrace") if body.get("inputtrace") in ("on", "off") else None' in nrmgr_src)
check("manager page has the InputTrace On/Off buttons and handler",
      "itset(this)" in js and "g.inputtrace" in js and "function itset(e)" in js and "InputTrace" in js)
node = shutil.which("node")
if node:
    r = subprocess.run([node, "--check", os.path.join(ROOT, "manager", "build", "manager", "assets", "manager.js")],
                       capture_output=True, text=True)
    check("manager.js parses (node --check)", r.returncode == 0)

if fails:
    print("FAILURES:", fails)
    sys.exit(1)
print("ALL OK")
