#!/usr/bin/env python3
"""293: ART nestmate access for HD VideoBox's Alloha dialog (log #172):
java.lang.IllegalAccessError: Field 'com.dkc7dev.embedviewer.WebViewerActivity.audioLabels' is
inaccessible to class 'com.dkc7dev.embedviewer.WebViewerActivity$k'.

The patchset is the source of the build, so this test checks the ART patch
zzz93637-tv32-nestmate-inner-class-access.patch: Class::CanAccessMember's private branch now asks
Class::IsInSameNest, and IsInSameNest allows access only inside one nest - same package and class
loader, same DexFile, same top-level class name before the first '$' (at least one nested), never
across packages or APKs. It also simulates the descriptor rule on the failing pair and on
cross-package/cross-dex pairs.
Run: python3 manager/build/tests/test_nestmate_293.py
"""
import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
ART_DIR = os.path.join(ROOT, "runtime-build", "patchset", "art")
PATCH = os.path.join(ART_DIR, "zzz93637-tv32-nestmate-inner-class-access.patch")

fails = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        fails.append(name)


check("nestmate patch exists", os.path.isfile(PATCH))
names = sorted(n for n in os.listdir(ART_DIR) if n.endswith(".patch"))
if os.path.isfile(PATCH):
    check("patch sorts after 93636 (applied last, 44th patch of the art series)",
          names.index("zzz93637-tv32-nestmate-inner-class-access.patch") >
          names.index("zzz93636-tv32-DexFile-OpenMemory-compat.patch"))
    text = open(PATCH, encoding="utf-8").read()
    check("patch is a git format-patch", text.startswith("From ") and "\ndiff --git " in text)
    check("touches class-inl.h, class.cc and class.h",
          all(("diff --git a/art/runtime/mirror/" + f) in text for f in ("class-inl.h", "class.cc", "class.h")))

    # CanAccessMember: private branch asks IsInSameNest (this = referring/accessing class,
    # access_to = declaring class - same argument order as the protected subclass test above it)
    check("private branch calls this->IsInSameNest(access_to)",
          re.search(r"if \(member_flags & kAccPrivate\) \{\s*\n\+?\s*return this->IsInSameNest\(access_to\);",
                    text) is not None or
          "return this->IsInSameNest(access_to);" in text)
    check("patch removes the unconditional return false and adds the nest check",
          "-    return false;" in text and "+    return this->IsInSameNest(access_to);" in text)

    # IsInSameNest implementation and its bounds
    body = text[text.find("bool Class::IsInSameNest"):] if "bool Class::IsInSameNest" in text else ""
    check("IsInSameNest declared in class.h", "bool IsInSameNest(ObjPtr<Class> that)" in text)
    check("null and same class handled", "if (that == nullptr)" in body and "if (this == that)" in body)
    check("arrays/primitives/proxies refused",
          all(k in body for k in ("IsArrayClass()", "IsPrimitive()", "IsProxyClass()")))
    check("same package and class loader (IsInSamePackage checks the loader)",
          "if (!IsInSamePackage(that))" in body)
    check("same DexFile required", "if (&GetDexFile() != &that->GetDexFile())" in body)
    check("dex cache null guarded", "GetDexCache() == nullptr" in body)
    check("top-level class is the part before the first '$' of the class name",
          "descriptor.rfind('/') + 1" in body and "descriptor.find('$', name_start)" in body)
    check("at least one class must be nested and top-level names must match",
          "!top1.empty() && (nested1 || nested2) && top1 == top2" in body)
    check("only valid class descriptors (L...;) accepted",
          "descriptor.front() != 'L'" in body and "descriptor.back() != ';'" in body)
    check("package/loader and DexFile gates run before the descriptor match",
          body.find("IsInSamePackage(that)") < body.find("top_level") and
          body.find("GetDexFile() !=") < body.find("top_level"))

    # Simulate the exact rule on the failing case and neighbours.
    def is_in_same_nest(d1, d2):
        def top(d):
            if len(d) < 3 or d[0] != "L" or d[-1] != ";":
                return "", False
            start = d.rfind("/") + 1
            dollar = d.find("$", start)
            if dollar == -1:
                return d[:-1], False
            if dollar == start:
                return "", False
            return d[:dollar], True

        t1, n1 = top(d1)
        t2, n2 = top(d2)
        return bool(t1) and (n1 or n2) and t1 == t2

    wva = "Lcom/dkc7dev/embedviewer/WebViewerActivity;"
    wvak = "Lcom/dkc7dev/embedviewer/WebViewerActivity$k;"
    check("HD VideoBox crash pair is allowed (same nest)",
          is_in_same_nest(wvak, wva) and is_in_same_nest(wva, wvak))
    check("two inner classes of the same outer class are allowed",
          is_in_same_nest(wvak, "Lcom/dkc7dev/embedviewer/WebViewerActivity$1;"))
    check("different top-level class in same package is refused",
          not is_in_same_nest(wvak, "Lcom/dkc7dev/embedviewer/OtherActivity;"))
    check("same-named class in another package is refused (IsInSamePackage gates it)",
          not is_in_same_nest("Lcom/other/WebViewerActivity$k;", wva))
    check("unrelated obfuscated class with '$' is refused",
          not is_in_same_nest("Lcom/other/A$b;", "Lcom/other/C$d;"))
    check("top-level class of a different dex is refused by the DexFile check (source)",
          "&GetDexFile() != &that->GetDexFile()" in body)
    check("a class name starting with '$' is refused", not is_in_same_nest("Lcom/pkg/$X;", "Lcom/pkg/$Y;"))

if fails:
    print("FAILURES:", fails)
    sys.exit(1)
print("ALL OK")
