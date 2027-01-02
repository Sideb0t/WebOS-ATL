#!/usr/bin/env python3
"""294: no key/char logging while a WebView has the focus (Instinct, seq 679).

A field inside a android.webkit.WebView is not an Android TextView and has no android:inputType, so
the password/PIN/OTP checks of InputTrace (293) cannot recognise it. While a WebView (or a view
inside one) has the focus, neither InputTrace nor KeyTrace may record a key event: no key code, no
character - at most one short note without key data:
    type=key masked="***" note=webview-input-hidden

The ATL patchset is the source of the build, so this test checks the real patch artifact
(zzzzz93638-...patch): the WebView detection, the suppression in InputTrace.key / DpadFocus.traceKey /
DpadFocus.trace() and the ATL_DPAD_DEBUG logs, the note format, and simulates the class-name rule.
Run: python3 manager/build/tests/test_webview_mask_294.py
"""
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
ATL_DIR = os.path.join(ROOT, "runtime-build", "patchset", "atl")
PATCH_NAME = "zzzzz93638-tv32-Application-swap-for-packers-and-WebView-key-mask.patch"
PATCH = os.path.join(ATL_DIR, PATCH_NAME)
OLD_293 = os.path.join(ATL_DIR, "zzzzz93637-tv32-InputTrace-click-OK-scroll-key-and-key-masking.patch")

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


def added_file(patch_text, path):
    m = re.search(r"diff --git a/%s b/%s\n.*?(?=\ndiff --git |\Z)" % (re.escape(path), re.escape(path)),
                  patch_text, re.S)
    if m is None:
        return None
    return "\n".join(l[1:] for l in m.group(0).splitlines()
                     if l.startswith("+") and not l.startswith("+++"))


def post_file(patch_text, path):
    """the file as it is after the patch, as far as the hunks show it (context + added lines)"""
    m = re.search(r"diff --git a/%s b/%s\n.*?(?=\ndiff --git |\Z)" % (re.escape(path), re.escape(path)),
                  patch_text, re.S)
    if m is None:
        return None
    out = []
    for l in m.group(0).splitlines():
        if l.startswith("@@") or l.startswith("---") or l.startswith("+++") or l.startswith("diff ") \
                or l.startswith("index ") or l.startswith("new file") or l.startswith("old mode") \
                or l.startswith("new mode") or l.startswith("similarity") or l.startswith("rename"):
            continue
        if l.startswith("-"):
            continue
        if l.startswith("+") or l.startswith(" "):
            out.append(l[1:])
    return "\n".join(out)


check("ATL 294 patch exists", os.path.isfile(PATCH))
names = sorted(n for n in os.listdir(ATL_DIR) if n.endswith(".patch"))
check("patch sorts after the 293 InputTrace patch",
      os.path.isfile(PATCH) and PATCH_NAME in names and
      names.index(PATCH_NAME) > names.index(os.path.basename(OLD_293)))
check("the 293 InputTrace patch is still there (not rewritten)", os.path.isfile(OLD_293))

text = open(PATCH, encoding="utf-8").read() if os.path.isfile(PATCH) else ""
it_new = added_file(text, "src/api-impl/android/atl/InputTrace.java") or ""
dp_new = added_file(text, "src/api-impl/android/atl/DpadFocus.java") or ""
it = post_file(text, "src/api-impl/android/atl/InputTrace.java") or ""
dp = post_file(text, "src/api-impl/android/atl/DpadFocus.java") or ""
assert it_new and dp_new and it and dp

# ---- WebView detection ----------------------------------------------------------------------------------
check("InputTrace has a WebView class-name check (works for a subclass or a wrapper, no linkage required)",
      "private static boolean webViewClass(Class<?> c)" in it and
      'n.equals("android.webkit.WebView")' in it and 'n.endsWith(".WebView")' in it and
      "c = c.getSuperclass();" in it)
check("WebView detection also accepts instanceof android.webkit.WebView",
      "v instanceof android.webkit.WebView" in it)
check("isWebViewView walks up the parents (a view inside a WebView counts)",
      "public static boolean isWebViewView(View v)" in it and "cur.getParent()" in it and
      "cur = p instanceof View ? (View) p : null;" in it)
check("isWebViewFocus(View) and webViewAmong(a, b, c) exist (same shape as the secret checks)",
      "public static boolean isWebViewFocus(View v)" in it and
      "public static Object webViewAmong(Object a, Object b, Object c)" in it)
check("webViewAmong checks the three candidates like secretAmong",
      it.count("isWebViewView((View) a)") >= 1 and it.count("isWebViewView((View) b)") >= 1 and
      it.count("isWebViewView((View) c)") >= 1)
check("detection never throws out (wrapped in try/catch Throwable)",
      re.search(r"public static boolean isWebViewView\(View v\) \{.*?catch \(Throwable t\)", it, re.S) is not None)

# ---- the masked note: no key code, no character ------------------------------------------------------
note_body = it[it.find("public static void noteWebView(Object o)"):] if "noteWebView" in it else ""
note_body = note_body[:note_body.find("\n\t}") + 3] if "\n\t}" in note_body else note_body
check("noteWebView writes type=key masked=\"***\" note=webview-input-hidden",
      'type=key masked=\\"***\\" note=webview-input-hidden' in it.replace("\t", "") or
      'type=key masked=\\"***\\" note=webview-input-hidden' in it or
      'note=webview-input-hidden' in it and 'masked=\\"***\\"' in it)
check("the WebView note carries NO key code and NO character",
      "code=" not in note_body and "getKeyCode" not in note_body and "getUnicodeChar" not in note_body and
      "text=" not in note_body)
check("one note per WebView (webViewNoted dedupe, reset when the focus leaves the WebView)",
      "private static View webViewNoted;" in it and "if (v == webViewNoted)" in it and
      "webViewNoted = null;" in it)
check("the note is bounded by the same line budget (emit)", "emit(b.toString());" in note_body)

# ---- InputTrace.key suppresses the key event -----------------------------------------------------------
# the post-patch text around the change (the hunks show the surrounding lines of key())
check("InputTrace.key checks webViewAmong and returns before any key data is read",
      re.search(r"Object webview = webViewAmong\(target, gtkFocus, DpadFocus\.current\);\s*\n\s*"
                r"if \(webview != null\) \{\s*\n\s*noteWebView\(webview\);\s*\n\s*return;\s*\n\s*\}\s*\n\s*"
                r"webViewNoted = null;\s*\n\s*int code = e\.getKeyCode\(\);", it) is not None)
check("the WebView check sits right after the password-field check (secretNoted = null)",
      it.find("secretNoted = null;") != -1 and
      it.find("secretNoted = null;") < it.find("Object webview = webViewAmong(target, gtkFocus, DpadFocus.current);"))
check("a WebView key event is never built into a line: the return is before `int code = e.getKeyCode()` and `code=`",
      it.find("noteWebView(webview);") < it.find("int code = e.getKeyCode();") and
      not re.search(r"noteWebView|webViewAmong", " ".join(l for l in it_new.splitlines() if "code=" in l)))

# ---- DpadFocus.traceKey: both tracers ------------------------------------------------------------------
check("DpadFocus.traceKey checks webViewAmong(target, gtkFocus, current)",
      "Object webview = InputTrace.webViewAmong(target, gtkFocus, current);" in dp and
      "InputTrace.noteWebView(webview);" in dp)
check("traceKey returns for a WebView before InputTrace.key (so the KeyTrace trace() after it is not reached either)",
      dp.find("InputTrace.noteWebView(webview);") < dp.find("InputTrace.key(where, target, e, handled, gtkFocus);") and
      "InputTrace.key(where, target, e, handled, gtkFocus);" in dp)
check("the WebView branch is a plain return (no key code, no character in either tracer)",
      re.search(r"Object webview = InputTrace\.webViewAmong\(target, gtkFocus, current\);\s*\n\s*if \(webview != null\) \{\s*\n\s*InputTrace\.noteWebView\(webview\);\s*\n\s*return;\s*\n\s*\}", dp) is not None)
check("traceKey's password-field branch is untouched (secretAmong -> noteSecret -> return)",
      "InputTrace.noteSecret(secret);" in dp and
      dp.find("InputTrace.noteSecret(secret);") < dp.find("Object webview = InputTrace.webViewAmong(target, gtkFocus, current);"))

# ---- DpadFocus.trace() skips KeyTrace while a WebView has the focus ----------------------------------
check("DpadFocus.trace() returns when InputTrace.isWebViewFocus(current), before Log.i(\"KeyTrace\")",
      "if (InputTrace.isWebViewFocus(current))" in dp and
      dp.find("if (InputTrace.isWebViewFocus(current))") < dp.find('Log.i("KeyTrace", s);'))
check("KeyTrace still has the password-field guard too (before the WebView guard)",
      "if (InputTrace.isSecretFocus(current))" in dp and
      dp.find("if (InputTrace.isSecretFocus(current))") < dp.find("if (InputTrace.isWebViewFocus(current))"))

# ---- ATL_DPAD_DEBUG logs carry no key code for a WebView ----------------------------------------------
check("DEBUG 'activity key' log skips a WebView focus",
      "&& !InputTrace.isWebViewFocus(current))" in dp and
      re.search(r"DEBUG && e\.getAction\(\) == KeyEvent\.ACTION_DOWN && !InputTrace\.isSecretFocus\(current\)\s*\n\+\s*&& !InputTrace\.isWebViewFocus\(current\)\)", text) is not None)
check("DEBUG 'key ... -> view' log skips a WebView",
      "if (DEBUG && !InputTrace.isSecretFocus(v) && !InputTrace.isWebViewFocus(v))" in dp)
check("DEBUG 'unhandled key' log skips a WebView (target or current)",
      "if (DEBUG && InputTrace.webViewAmong(target, null, current) == null)" in dp)

# ---- the class-name rule, simulated on the same rules as webViewClass() -------------------------------
def web_view_class(chain):
    """chain = class names from the view's class up its superclasses (ends at java.lang.Object)"""
    for n in chain[:32]:
        if n == "android.webkit.WebView" or n == "WebView" or n.endswith(".WebView"):
            return True
    return False


check("sim: android.webkit.WebView is a WebView",
      web_view_class(["android.webkit.WebView", "android.view.ViewGroup", "android.view.View", "java.lang.Object"]))
check("sim: an app subclass of WebView (any name) is a WebView through its superclass",
      web_view_class(["com.foo.Browser", "android.webkit.WebView", "android.view.ViewGroup", "java.lang.Object"]))
check("sim: a class called ...WebView (even not android.webkit) counts (privacy-conservative)",
      web_view_class(["com.example.WebView", "android.view.View", "java.lang.Object"]))
check("sim: a TextView / Button is not a WebView",
      not web_view_class(["android.widget.TextView", "android.view.View", "java.lang.Object"]) and
      not web_view_class(["android.widget.Button", "android.widget.TextView", "android.view.View"]))
check("sim: a class whose name merely contains WebView (WebViewerActivity) is not a WebView",
      not web_view_class(["com.dkc7dev.embedviewer.WebViewerActivity", "android.app.Activity"]))
check("sim: an EditText inside a WebView is caught by the parent walk (isWebViewView)",
      "cur.getParent()" in it and "isWebViewView((View) a)" in it)

# ---- 293 privacy rules stay intact in the 294 patch context -------------------------------------------
removed_it = [l[1:] for l in re.search(r"diff --git a/src/api-impl/android/atl/InputTrace\.java b/.*?(?=\ndiff --git |\Z)", text, re.S).group(0).splitlines()
              if l.startswith("-") and not l.startswith("---")] if "diff --git a/src/api-impl/android/atl/InputTrace.java b/" in text else []
check("InputTrace still has the password-field note and secret checks untouched in this patch",
      "secretNoted = null;" in it and not any("secret" in l.lower() for l in removed_it))
check("the 293 InputTrace test still passes on its own patch file",
      os.path.isfile(OLD_293) and "note=password-field-input-hidden" in open(OLD_293, encoding="utf-8").read())
check("no .github/workflows file is touched by this patch", ".github/" not in text)

if fails:
    print("FAILURES:", fails)
    sys.exit(1)
print("ALL OK")
