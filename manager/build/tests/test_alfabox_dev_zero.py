#!/usr/bin/env python3
"""Synthetic tests for the HD AlfaBox /dev/zero fix (2026-12-19, rc=255 packer exit):
the webOS dev-mode jail has no /dev/zero (LG's jail_app.conf copies only urandom, null, console, fb0, ...;
/dev/zero is in the Realtek "$rtk" branch only, this TV is LX O22N). Android 5-7 packers (SDK_INT 21 from
the app's minSdk 21) get the protected dex ByteBuffer from open("/dev/zero", O_RDWR) + mmap(MAP_PRIVATE)
and call exit(-1) when mmap returns MAP_FAILED. The runtime patch emulates /dev/zero with a memfd and maps
it anonymously.
Run: python3 manager/build/tests/test_alfabox_dev_zero.py"""
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..")
BIONIC = os.path.join(ROOT, "runtime-build", "patchset", "bionic")
PATCH = "90101-tv32-dev-zero-memfd-fallback-in-the-webos-jail.patch"

fails = 0


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


names = sorted(os.listdir(BIONIC))
check("dev-zero patch is in patchset/bionic", PATCH in names)
if PATCH not in names:
    print("FAILURES:", fails)
    sys.exit(1)

# sorted order of the patch set is the apply order: after the ashmem memfd patch, before 90120
check("patch applies after 90100 ashmem", names.index(PATCH) > names.index(
    "90100-tv32-ashmem-memfd-emulation-ashmem1.patch"))
check("patch applies before 90120", names.index(PATCH) < names.index(
    "90120-tv32-dlsym-dlclose-never-forward-unvalidated-handle-to-glibc.patch"))

with open(os.path.join(BIONIC, PATCH), encoding="utf-8", errors="replace") as f:
    p = f.read()
added = "\n".join(line[1:] for line in p.splitlines() if line.startswith("+") and not line.startswith("+++"))

check("patch touches only libc-open-overrides.c",
      p.count("diff --git ") == 1 and "a/libc/libc-open-overrides.c" in p and "b/libc/libc-open-overrides.c" in p)
check("patch defines /dev/zero handling", '"/dev/zero"' in added)
check("real /dev/zero is still opened first", "real_fd = open(path, oflag" in added and "if (real_fd >= 0)" in added)
check("memfd fallback named dev-zero", "SYS_memfd_create" in added and '"dev-zero"' in added)
check("memfd is grown to a sparse size", "ftruncate(zero_fd" in added and "0x40000000LL" in added
      and "0x04000000LL" in added)
check("memfd fallback is logged with the open error", "ATL dev-zero:" in added and "saved_errno" in added)
check("original error is kept when memfd fails", "errno = saved_errno" in added)
check("path override allocation is freed on the new paths", added.count("if (free_path)") >= 2)
check("glibc bionic_mmap and bionic_mmap64 exist", "bionic_mmap(" in added and "bionic_mmap64(" in added
      and "#ifdef __GLIBC__" in added)
check("fake-zero fd is recognised by its memfd name", '"/proc/self/fd/%d"' in added
      and 'memfd:dev-zero' in added and "readlink(" in added)
check("fake-zero mapping becomes anonymous", "flags | MAP_ANONYMOUS, -1, 0" in added)
check("other mappings pass through", "return mmap(address, length, protect, flags, filedes" in added)
check("32-bit off_t ABI kept (off32_t / mmap64 long long)", "bionic_off32_t offset" in added
      and "long long offset" in added)

check("patch adds no new files", "new file mode" not in p)

print("FAILURES:", fails)
sys.exit(1 if fails else 0)
