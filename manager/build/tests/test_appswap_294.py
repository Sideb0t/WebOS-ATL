#!/usr/bin/env python3
"""294: safe Application swap for packed apps (HD AlfaBox, log #190, ATL-39C7C0).

The Jiagu packer declares its stub Application com.hrx0ig.rsl8o.wi4sgmw in the manifest, decrypts the
app in attachBaseContext, builds the app's real @HiltAndroidApp Application, attaches it with
Application.attach(Context) and swaps it in from its stub onCreate through AOSP internals
(ContextImpl.setOuterContext, ActivityThread.mInitialApplication / mAllApplications,
LoadedApk.mApplication). Without those hooks the real Application stayed unattached
(FirebaseInitProvider / androidx-startup: getApplicationInfo() NullPointerException) and Hilt's
ActivityComponentManager found the stub:
  IllegalStateException: Hilt Activity must be attached to an @HiltAndroidApp Application.
  Found: class com.hrx0ig.rsl8o.wi4sgmw

The ATL patchset is the source of the build, so this test checks the real patch artifact
(zzzzz93638-...patch): the AOSP hooks ATL now provides, ATL's adoption of the swapped Application
(one live Application, stub dropped), the ordinary-app guard, and it simulates the adoption decision
on the three cases (ordinary app, packed app after attachBaseContext, packer swap in onCreate).
Run: python3 manager/build/tests/test_appswap_294.py
"""
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
ATL_DIR = os.path.join(ROOT, "runtime-build", "patchset", "atl")
PATCH_NAME = "zzzzz93638-tv32-Application-swap-for-packers-and-WebView-key-mask.patch"
PATCH = os.path.join(ATL_DIR, PATCH_NAME)

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


def added_file(patch_text, path):
    """the '+' lines of one file in the patch (None when the file is not touched)"""
    m = re.search(r"diff --git a/%s b/%s\n.*?(?=\ndiff --git |\Z)" % (re.escape(path), re.escape(path)),
                  patch_text, re.S)
    if m is None:
        return None
    return "\n".join(l[1:] for l in m.group(0).splitlines()
                     if l.startswith("+") and not l.startswith("+++"))


check("ATL 294 patch exists", os.path.isfile(PATCH))
names = sorted(n for n in os.listdir(ATL_DIR) if n.endswith(".patch"))
check("patch sorts after the 293 InputTrace patch (applied last)",
      os.path.isfile(PATCH) and PATCH_NAME in names and
      names.index(PATCH_NAME) > names.index("zzzzz93637-tv32-InputTrace-click-OK-scroll-key-and-key-masking.patch"))

text = open(PATCH, encoding="utf-8").read() if os.path.isfile(PATCH) else ""
check("patch is a git format-patch", text.startswith("From ") and "\ndiff --git " in text)

# ---- the AOSP hooks the packer reflects on ------------------------------------------------------------
app = added_file(text, "src/api-impl/android/app/Application.java") or ""
ctx = added_file(text, "src/api-impl/android/app/ContextImpl.java") or ""
at = added_file(text, "src/api-impl/android/app/ActivityThread.java") or ""
loaded = added_file(text, "src/api-impl/android/atl/ATLLoadedApp.java") or ""
context = added_file(text, "src/api-impl/android/content/Context.java") or ""

check("Application.java adds attach(Context) (AOSP: Instrumentation.newApplication's last step)",
      "public void attach(Context context)" in app and "atl_attach_base_context(context);" in app)
check("Application.attach is what the packer calls reflectively: getDeclaredMethod(\"attach\", Context.class)",
      "attach" in app and "Context context" in app)

check("ContextImpl gains AOSP mOuterContext field", "private Context mOuterContext;" in ctx)
check("ContextImpl.setOuterContext(Context) exists (the packer's first reflection step)",
      "public void setOuterContext(Context context)" in ctx and "this.mOuterContext = context;" in ctx)
check("ContextImpl.getOuterContext() exists", "public Context getOuterContext()" in ctx)

check("ActivityThread.mInitialApplication is the AOSP static field",
      re.search(r"private static Application mInitialApplication;", at) is not None)
check("ActivityThread has the AOSP mAllApplications ArrayList",
      "ArrayList<Application> mAllApplications = new java.util.ArrayList<Application>()" in at)
check("ActivityThread.atlReplaceApplication keeps mInitialApplication / mAllApplications on the new one",
      "public static void atlReplaceApplication(Application replacement, Application previous)" in at and
      "mAllApplications.remove(previous);" in at and "mAllApplications.add(replacement);" in at)
check("ActivityThread exposes mInitialApplication read-only to ATLLoadedApp",
      "public static Application atlGetInitialApplication()" in at)
check("Context.this_application (what native code uses as the context) follows the swap",
      "public static void atl_set_application(Application application)" in context and
      "this_application = application;" in context)

# ---- the stub must not take the LoadedApk back after the real Application attached ---------------------
check("Application.atl_attach_base_context keeps an Application attached during its own attachBaseContext",
      "Application attached = mLoadedApk.getApplication();" in app and
      "if (attached == null || attached == this)" in app and
      "mLoadedApk.setApplication(this);" in app)
check("ordinary app still gets LoadedApk.mApplication = this (attached == null on its first attach)",
      "attached == null || attached == this" in app)

# ---- ATL adopts the swapped Application (single live Application) --------------------------------------
check("ATLLoadedApp.adoptSwappedApplication() exists and is called from getApplicationUnsafe()",
      "private Application adoptSwappedApplication()" in loaded and
      "return this.adoptSwappedApplication();" in loaded)
check("getApplicationUnsafe's cached path also calls it (late swap is visible at once)",
      re.search(r"if \(this\.application != null\)\s*\n-\s*return application;\s*\n\+\s*return this\.adoptSwappedApplication\(\);",
                text) is not None)
check("adoption reads LoadedApk.getApplication() (packer's LoadedApk.mApplication)",
      "LoadedApk apk = current.mLoadedApk;" in loaded and "replacement = apk.getApplication();" in loaded)
check("adoption falls back to ActivityThread.mInitialApplication for the primary application only",
      "this == primary_application" in loaded and "ActivityThread.atlGetInitialApplication()" in loaded)
check("adoption is skipped while attachBaseContext runs (application_attaching)",
      "if (current == null || application_attaching)" in loaded)
check("adoption is skipped when LoadedApk.mApplication is still the attached Application (no swap)",
      "if (replacement == null || replacement == current)" in loaded)

check("adoptApplication sets ATLLoadedApp.application to the replacement",
      "private synchronized Application adoptApplication(Application replacement, Application previous)" in loaded
      and "this.application = replacement;" in loaded)
check("adoptApplication replaces LoadedApk.mApplication",
      "apk.setApplication(replacement);" in loaded)
check("adoptApplication replaces ContextImpl's outer context",
      "base.setOuterContext(replacement);" in loaded)
check("adoptApplication replaces ActivityThread's Application",
      "ActivityThread.atlReplaceApplication(replacement, previous);" in loaded)
check("adoptApplication moves Context.this_application", "Context.atl_set_application(replacement);" in loaded)
check("adoptApplication moves the native window and lifecycle callbacks (ATLMemory) to the real one",
      "replacement.native_window = previous.native_window;" in loaded and
      "replacement.atl_take_over_lifecycle_callbacks(previous);" in loaded)
check("adoptApplication records the real class in ApplicationInfo.className (as the packer does)",
      "this.pkg.applicationInfo.className = replacement.getClass().getName();" in loaded)
check("adoption is logged once with both class names",
      'Slog.i(TAG, "Application swap: "' in loaded and "previous.getClass().getName()" in loaded and
      "replacement.getClass().getName()" in loaded)
check("adoption is guarded: never leaves the old Application on failure and never adopts twice",
      "if (this.application != previous)" in loaded and "catch (Throwable t)" in loaded and
      '"Application swap could not be adopted"' in loaded)
check("lifecycle callbacks are moved by Application, not duplicated",
      "public void atl_take_over_lifecycle_callbacks(Application previous)" in app and
      "if (!activityLifecycleCallbacks.contains(c))" in app)
check("callApplicationOnCreateOnce adopts after onCreate (a packer that swaps in its stub onCreate)",
      re.search(r"app\.onCreate\(\);\s*\n\+\s*\} catch \(Throwable t\) \{\s*\n\+\s*System\.err\.println\(\"ATLLoadedApp: Application\.onCreate\(\) threw, continuing: \" \+ t\);\s*\n\+\s*t\.printStackTrace\(\);\s*\n\+\s*\}\s*\n\+\s*/\* 0\.2\.294", text) is not None
      or "this.adoptSwappedApplication();\n\t}" in loaded)

# ---- the adoption rule, simulated: same decision as the Java code -------------------------------------
class App:  # minimal model: the attached Application and its LoadedApk
    def __init__(self, name, apk=None):
        self.name = name
        self.mLoadedApk = apk
        self.loaded_application = None


class LoadedApk:
    def __init__(self):
        self.mApplication = None


def adoption(current, apk, initial_application, primary, attaching):
    """the rule of ATLLoadedApp.adoptSwappedApplication()/adoptApplication()"""
    if current is None or attaching:
        return current
    replacement = apk.mApplication if apk is not None else None
    if replacement is None and primary:
        replacement = initial_application
    if replacement is None or replacement is current:
        return current
    return replacement


stub = App("com.hrx0ig.rsl8o.wi4sgmw")
real = App("com.hd.videoboxalfa.HDVideoBoxApplication")
plain = App("com.example.PlainApplication")

# ordinary app: ATL created it, its attach set LoadedApk.mApplication = itself
apk = LoadedApk()
apk.mApplication = plain
plain.mLoadedApk = apk
check("sim: ordinary app (Application == LoadedApk.mApplication) is not swapped",
      adoption(plain, apk, None, True, False) is plain)

# packed app: the real Application attached during the stub's attachBaseContext
apk = LoadedApk()
stub.mLoadedApk = apk
real.mLoadedApk = apk
apk.mApplication = real
check("sim: packed app adopts the real Application attached during attachBaseContext",
      adoption(stub, apk, None, True, False) is real)
check("sim: no adoption while attachBaseContext still runs", adoption(stub, apk, None, True, True) is stub)

# packer swaps later (in its stub onCreate): LoadedApk.mApplication / mInitialApplication becomes real
apk2 = LoadedApk()
stub2 = App("com.hrx0ig.rsl8o.wi4sgmw")
stub2.mLoadedApk = apk2
apk2.mApplication = stub2
check("sim: before the packer's swap nothing changes", adoption(stub2, apk2, None, True, False) is stub2)
apk2.mApplication = real
check("sim: after the packer's swap (LoadedApk.mApplication = real) ATL adopts real",
      adoption(stub2, apk2, None, True, False) is real)
apk3 = LoadedApk()
stub3 = App("com.hrx0ig.rsl8o.wi4sgmw")
stub3.mLoadedApk = apk3
check("sim: a packer that only sets ActivityThread.mInitialApplication (primary app) is adopted too",
      adoption(stub3, apk3, real, True, False) is real)
check("sim: a secondary package never adopts the primary's mInitialApplication",
      adoption(stub3, apk3, real, False, False) is stub3)

# ---- the manifest/APK facts this fix was built on ---------------------------------------------------------
m = re.search(r"getDeclaredMethod\(\"setOuterContext\", Context\.class\)|setOuterContext", text)
check("the crash facts are documented in the patch message (log #190, Hilt message, stub class)",
      "log #190" in text and "com.hrx0ig.rsl8o.wi4sgmw" in text and
      "@HiltAndroidApp" in text and "FirebaseInitProvider" in text and "androidx-startup" in text)
check("no .github/workflows file is touched by this patch", ".github/" not in text)

if fails:
    print("FAILURES:", fails)
    sys.exit(1)
print("ALL OK")
