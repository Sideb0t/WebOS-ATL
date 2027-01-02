#!/bin/sh
# atl-launcher-version: 289
# bin/run.sh of a ATL WebOS no-root app (made by the manager io.github.sarahahzub.webosatl): starts the manager's shared ATL runtime
# with this app's APK. Data and logs are in this app's run/ folder. bin/run is atlvdec (the hardware video helper):
# started by SAM it execs this script; started here with a socket path it is the helper. LG's media pipeline only
# accepts (and shows the picture of) a player whose exe is the app's bin/run, the exe of the app's luna role.
D=$(cd "$(dirname "$0")/.." && pwd)
ID=$(basename "$D")
M=$(dirname "$D")/@MANAGER@
R=$D/run
ulimit -c 0
umask 022  # manager reads the launcher logs
# the state of an app that was removed from this folder (nrmgr.py, _run_afresh)
for f in "$D"/run.old-*; do [ -d "$f" ] && rm -rf "$f" 2>/dev/null < /dev/null & done
# a toast names the problem on the TV (best effort: luna-send may be absent in the jail); the log line stays either way
toast() { for b in luna-send-pub luna-send; do command -v $b >/dev/null 2>&1 && $b -n 1 luna://com.webos.notification/createToast "{\"sourceId\":\"$ID\",\"message\":\"$1\"}" >/dev/null 2>&1 && return 0; done; return 0; }
title() { T=$(sed -n 's/.*"title"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$D/appinfo.json" 2>/dev/null | head -1); [ -n "$T" ] || T="$ID"; printf '%s' "$T" | tr -d '"\'; }
@PRIVATE_STATE@
# 289: a short path to the app's private data. Android code builds paths from the app data dir;
# some packers sprintf them into char[128] stack buffers (HD AlfaBox / Jiagu: --dex-file/--oat-file).
# The real /media/.../run/private/data path is 112 chars and <dir>/app.apk_/.ffv5ui/vm.odex is 137,
# so the second sprintf overwrote the first path buffer with "i/vm.odex" (log 133: ATL-2D3B7F).
# Real files stay in run/private/data; this symlink points there and is made again on every start.
AD="$P/data"
SD="/tmp/atld-$(id -u)-${ID##*.}"
if [ -L "$SD" ]; then
	[ "$(readlink "$SD" 2>/dev/null)" = "$P/data" ] && [ "$(stat -c %u "$SD" 2>/dev/null)" = "$(id -u)" ] && AD="$SD"
elif [ ! -e "$SD" ]; then
	ln -s "$P/data" "$SD" 2>/dev/null && [ -d "$SD" ] && AD="$SD"
fi
# problem reports (manager page "Get report", report.py): the last 3 runs' logs are kept (<log>, .run1, .run2) and
# run/runs.log records each start and how it ended
rot() {
	[ -f "$1.run1" ] && mv -f "$1.run1" "$1.run2"
	if [ ! -f "$1" ]; then rm -f "$1.run1"; return; fi
	cat "$1.1" "$1" > "$1.t" 2>/dev/null; rm -f "$1" "$1.1"
	if [ "$(wc -c < "$1.t")" -gt 1048576 ]; then  # like report.rotate: the first 256 KB and the last 768 KB
		{ dd if="$1.t" bs=262144 count=1 2>/dev/null; printf '\n[... ATL WebOS: the middle of this run left out ...]\n'; tail -c 786432 "$1.t"; } > "$1.run1"
		rm -f "$1.t"
	else
		mv -f "$1.t" "$1.run1"
	fi
}
for f in nr app shim vdec; do [ -f "$R/$f.log.prev" ] && [ ! -f "$R/$f.log.run1" ] && mv -f "$R/$f.log.prev" "$R/$f.log.run1"; rot "$R/$f.log"; done
# the TV web engine helper's logs (run/cbe) get every run appended (each starts with a "---- helper start" line):
# their last 256 KB stay, rewritten in place (the engine appends to cbe.log while it runs)
cbetrim() { for f in "$R/cbe/cbe.log" "$R/cbe/atlcbe.log"; do
	[ -f "$f" ] && [ "$(wc -c < "$f")" -gt 262144 ] && tail -c 262144 "$f" > "$f.t" && cat "$f.t" > "$f"
	rm -f "$f.t"
done; }
# Some TVs do not let the manager write into this app's folder. What its page sets then waits in the manager's own
# folder and is taken over here; the folder is opened for the next time where it is this app's to open.
W=$M/run/apps/$ID
if [ -d "$W" ]; then
	[ -O "$R" ] && chmod 777 "$R" 2>/dev/null
	[ -f "$W/settings.conf" ] && cp "$W/settings.conf" "$R/settings.conf.new" && mv -f "$R/settings.conf.new" "$R/settings.conf"
	[ -f "$W/extra-logging-on" ] && touch "$R/extra-logging-on" 2>/dev/null
	[ -f "$W/extra-logging-off" ] && rm -f "$R/extra-logging-on" "$R/extra-logging-next"
	[ -f "$W/gpu-again" ] && rm -f "$W/gpu-again" 2>/dev/null && rm -f "$R/gpu-off" "$R/gpu-failed"
fi
up() { cut -d' ' -f1 /proc/uptime; }
rec() { [ -f "$R/runs.log" ] && tail -n 29 "$R/runs.log" > "$R/runs.log.tmp" && mv -f "$R/runs.log.tmp" "$R/runs.log"; echo "$1" >> "$R/runs.log"; }
# extra logging (the page's switch: extra-logging-on stays until it is turned off; extra-logging-next is an older
# page's request for one start): debug logs only, no behaviour change; logs may grow 4x before they are trimmed
LIM=524288; XENV=; XL=false
if [ -f "$R/extra-logging-on" ] || [ -f "$R/extra-logging-next" ]; then
	rm -f "$R/extra-logging-next"; : > "$R/extra-logging"; LIM=2097152; XL=true
	XENV="XDGSHIM_DEBUG=1 ATL_KEY_TRACE=4000 ATL_DPAD_DEBUG=1 ATL_SKIA_ROOT_STATS=1 ATL_TOUCH_DEBUG=1 ATL_HWDEC_DEBUG=1 ATLVDEC_SF_DEBUG=1 ATL_SWAPDIAG=1 ATLCBE_DEBUG=1"
else
	rm -f "$R/extra-logging"
fi
L=$R/nr.log
o() { echo "$(up) $*" >> "$L"; }
o "start $ID uid $(id -u) $(awk '/MemAvailable/{printf "avail=%dMB", $2/1024}' /proc/meminfo)${XENV:+ extra logging}"
rec "{\"ev\": \"start\", \"t\": $(date +%s), \"up\": $(up), \"extra\": $XL}"
# not started: the toast, and the end of this run in runs.log (without it the manager takes the app for running)
refuse() { toast "ATL WebOS: $1"; rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"how\": \"not started: $1\"}"; exit 1; }
if [ ! -x "$M/rt/AppRun" ]; then
	o "the ATL WebOS manager (@MANAGER@) with the runtime is not installed"
	refuse "$(title) needs the manager — reinstall ATL WebOS to use it"
fi
# the shared runtime link is a singleton in sticky /tmp: a removed manager can leave it dangling at a deleted rt,
# and this app's user cannot unlink another user's link. AppRun would fail on a missing ld-linux; say so instead.
if [ -L /tmp/atlnr/atl ] && [ ! -e /tmp/atlnr/atl ]; then
	rm -f /tmp/atlnr/atl 2>/dev/null
	if [ -L /tmp/atlnr/atl ]; then
		o "/tmp/atlnr/atl is dangling (a removed manager's runtime link) and cannot be replaced — restart the TV"
		refuse "$(title) cannot start — restart the TV, then open ATL WebOS"
	fi
fi
# USB storage (rules 2 and 3): app.apk and the ART cache may live on a USB stick, as symlinks to it.
# The drive must be mounted before the app starts — a drive plugged in while the TV booted may be
# listed but not mounted. Refuse with a toast instead of letting ATL fail with "file doesn't seem
# to exist".
if [ -L "$D/app.apk" ] && [ ! -e "$D/app.apk" ]; then
	o "app.apk is a dangling symlink (the USB drive is not mounted)"
	refuse "$(title) is on a USB drive — plug the USB drive in again"
fi
# Rule 2 safety net: ART writing straight onto USB makes 0-byte cache files. If the USB cache holds
# any, the cache is unusable — refuse so the manager page can offer the move back to internal.
if [ -L "$R/home/.cache/art/arm" ]; then
	ZERO=$(find -L "$R/home/.cache/art/arm" -type f -size 0c 2>/dev/null | head -1)
	if [ -n "$ZERO" ]; then
		o "USB ART cache holds 0-byte files ($ZERO) — refusing to start; move the app back to internal storage"
		refuse "$(title) needs moving back to internal storage — open ATL WebOS"
	fi
fi
# install-time preparation: the manager compiled this app's code at install (run/home/.cache/art/arm/.atl-prep names
# the runtime). After a manager update those files belong to another runtime: drop them, ART compiles again now.
C=$R/home/.cache/art/arm
if [ -f "$C/.atl-prep" ]; then
	B=$M/rt/atl/lib/java/dex/art/oat/arm
	# stat, not wc -c: busybox wc reads the whole file (boot.oat is 19 MB), 0.39 s of every start on a 1.2 GB TV
	NOW="$(stat -c %s "$B/boot.art" 2>/dev/null) $(stat -c %s "$B/boot.oat" 2>/dev/null)"
	OLD="$(cat "$C/.atl-prep" 2>/dev/null)"
	case "$OLD" in "$NOW"|*" $NOW") OLD="$NOW";; esac
	if [ "$OLD" != "$NOW" ]; then
		o "prepared ART cache is for another runtime: removed, ART compiles again"
		rm -f "$C"/* "$C/.atl-prep" 2>/dev/null
	fi
fi
# the install also unpacked the native libraries (run/private/data/app.apk_/.atl-libs, before the move into
# run/private: run/data/app.apk_/.atl-libs; app.apk's size and mtime, the number of libraries). While app.apk is that file and the libraries are there, ATL skips its walk through the APK.
SKIPLIB=
LB=$P/data/app.apk_
if [ -f "$LB/.atl-libs" ] && [ ! -L "$D/app.apk" ]; then
	read -r LS LT LN < "$LB/.atl-libs"
	HAVE=$(ls "$LB/lib" 2>/dev/null | grep -v '\.atl-tmp$' | wc -l)
	AS=$(stat -c %s "$D/app.apk" 2>/dev/null); AM=$(stat -c %Y "$D/app.apk" 2>/dev/null)
	# size + the install's libraries present is the match: mtime changes on every reinstall/copy, and a
	# packer app extracts its own random-named .so files into lib/ at run time (HD AlfaBox), which only
	# raises HAVE. Requiring the exact mtime made every such start re-walk the APK for nothing.
	if [ "$LS" = "$AS" ] && [ "${LN:-x}" -le "$HAVE" ] 2>/dev/null; then
		SKIPLIB=1
		o "native libraries: unpacked at install ($LN, $HAVE in lib/ incl. any the app extracted), ATL does not look through the APK"
	else
		o "native libraries: the install's list does not match (marker size=$LS mtime=$LT libs=$LN; app.apk size=$AS mtime=$AM; lib/ has $HAVE); ATL looks through the APK"
	fi
fi
# room to start: ATL writes caches, logs and app data from its first second; a full flash fails the start half way
FREE=$(df -k "$R" 2>/dev/null | awk 'NR==2 {print int($4/1024)}')
if [ -n "$FREE" ] && [ "$FREE" -lt 8 ]; then
	o "only $FREE MB free on the app storage: not starting"
	refuse "not enough free space to start $(title) ($FREE MB free) - remove an app in ATL WebOS"
fi
# settings: run/settings.conf (written by the manager's page) over the defaults in apk.conf
cv() { v=$(sed -n "s/^$1=//p" "$R/settings.conf" 2>/dev/null | head -1); [ -n "$v" ] || v=$(sed -n "s/^$1=//p" "$D/apk.conf" 2>/dev/null | head -1); echo "$v"; }
DP=$(cv DPAD); [ -n "$DP" ] || DP=keys; [ "$DP" = mouse ] && DP=
SC=$(cv SOFTCURSOR)
HW=$(cv HWDEC)
# An app's views draw through Skia (libatlskia.so) on the GPU unless its settings say otherwise: SKIA=0 for GTK's own
# drawing. SKIA=1 (Skia on the CPU, from before the two Skia choices were merged) draws as the default now. GTK's
# renderer asks the driver for a fresh full-screen texture about every frame while an app redraws (a 1.2 GB TV,
# scrolling a React Native app: 88.4 MB/s of GPU memory, and the app closed for low memory within 16-25 s); Skia
# draws a window whole into one surface it reuses (5.4 MB/s on the same path, and it ran for over six minutes).
# On a TV whose GTK does not render with GL, ATL_SKIA_GPU falls back to Skia on the CPU.
SKIAENV="ATL_SKIA=1 ATL_SKIA_GPU=1"
if [ "$(cv SKIA)" = 0 ]; then SKIAENV=; fi
mkdir -p /tmp/xdg 2>/dev/null
S=/tmp/xdg/wayland-$(echo "$ID" | tr . -)
rm -f "$S"  # the last run's: it stays, and the wait below would take it for the new bridge's (app without a display)
# hardware video (HWDEC=0 in the app's settings: software decoding): atlvdec = this app's bin/run, socket V; the
# window is exported (XDGSHIM_EXPORT) so the helper can place the video plane under it and xdgshim cuts the hole
V=/tmp/xdg/atlvdec-$(echo "$ID" | tr . -)
VDEC=
if [ "$HW" != 0 ] && [ -x "$D/bin/run" ] && [ -f "$D/bin/run.sh" ] && [ "$(head -c 4 "$D/bin/run")" = "$(printf '\177ELF')" ]; then
	rm -f "$V.winid" "$V.winid.region"
	# what the TV's decoder takes (codecs, sizes, HDR/Dolby Vision/DTS flags): the helper writes it at every start,
	# keeping the TV's flags from the last start on the same firmware; ATL advertises from it (AtlHwCaps)
	env $XENV APPID=$ID SDL_WEBOS_ACCESS_POLICY_KEYS_BACK=true ATLVDEC_SDL=1 ATLVDEC_WINID_FILE="$V.winid" ATLVDEC_CAPS="$R/hwcaps.json" \
		"$D/bin/run" "$V" 2>> "$R/vdec.log" &
	VDEC=$!
	o "hardware video helper pid $VDEC"
	HWENV="ATL_AWAKE=$V.awake ATL_HWDEC=1 ATL_HWDEC_SOCK=$V ATL_HWDEC_CAPS=$R/hwcaps.json"
	SHENV="XDGSHIM_EXPORT=$V.winid XDGSHIM_NOOPAQUE=1"
	if grep -q '^video-hole=clear' "$M/rt/atl/FEATURES" 2>/dev/null; then SHENV="$SHENV XDGSHIM_HOLE=clear"; fi
else
	HWENV=; SHENV=
	o "hardware video off"
	if [ "$(head -c 4 "$D/bin/run" 2>/dev/null)" = "$(printf '\177ELF')" ]; then  # still the screen saver guard
		env APPID=$ID ATLVDEC_GUARD_ONLY=1 "$D/bin/run" "$V" 2>> "$R/vdec.log" &
		VDEC=$!
		HWENV="ATL_AWAKE=$V.awake"
	fi
fi
# WebViews on the TV's own web engine (LG's libcbe.so, the Chromium webOS runs its web apps on): the app's bin/run
# with libatlcbe.so next to it is the engine helper, started by ATL at the first WebView (android.webkit.CbeEngine);
# its window joins the surface group xdgshim makes this window own. Every WebView of every app uses it.
CBEENV=
cbetrim
if [ -f /usr/lib/libcbe.so ] && [ -f "$D/bin/libatlcbe.so" ] && \
   [ "$(head -c 4 "$D/bin/run")" = "$(printf '\177ELF')" ]; then
	mkdir -p "$R/cbe" || exit 1
	if [ ! -d "$R/cbe/user-data" ]; then
		(umask 077; mkdir "$R/cbe/user-data") || exit 1
	fi
	CBEENV="ATL_WEBVIEW_ENGINE=lg ATL_CBE_EXE=$D/bin/run ATL_CBE_DATA=$R/cbe ATL_CBE_GROUP=$ID ATL_CBE_LDPATH=/mnt/bsppart/bsp/lib:/mnt/bsppart/bsp/usr/lib:/mnt/license/usr/lib"
	# the engine shows its window only once this ATL window is on screen (xdgshim writes the file then)
	CBEENV="$CBEENV ATLCBE_SHOWN=$R/cbe/owner.shown"
	SHENV="$SHENV XDGSHIM_GROUP=$ID XDGSHIM_SHOWN=$R/cbe/owner.shown"
	o "WebView engine: the TV's (LG)"
fi
# extractNativeLibs="false" (apk.conf LIBS_IN_APK=lib/<abi>/): Android loads the libraries from the APK and dladdr
# names them "<apk>!/lib/<abi>/<name>"; bionic's dladdr does the same for the unpacked ones (runtime 0.2.141+)
LIBENV=
LA=$(sed -n 's/^LIBS_IN_APK=//p' "$D/apk.conf" 2>/dev/null | head -1)
[ -n "$LA" ] && LIBENV="ATL_NATIVE_LIB_DIR=$P/data/app.apk_/lib ATL_NATIVE_LIB_APK=$D/app.apk!/$LA"
# the start splash (runtime compat17+, ATL zzz93533): LG's launch picture stays in the window until the app has
# drawn its content (LG removes its own at the window's first frame, often seconds before the app draws)
SPENV=
[ -f "$D/splash.png" ] && SPENV="ATL_START_SPLASH=$D/splash.png"
# XDGSHIM_TI: run/ti.in takes phone typing and test keys ("k <evdev code> <1|0>": no LG input, the screen can stay off)
env $XENV XDG_RUNTIME_DIR=/tmp/xdg XDGSHIM_APPID=$ID XDGSHIM_TI="$R/ti" $SHENV ${DP:+XDGSHIM_DPAD=$DP} ${SC:+XDGSHIM_SOFTCURSOR=$SC} "$M/bin/xdgshim" -1 "$S" 2>> "$R/shim.log" &
SHIM=$!
# the bridge makes its socket at once, but on a TV short of memory (apps in swap) its start can take more than the
# 4 s this waited (the manager failed that way), and the app then started without a display: up to 20 s while it runs
i=0; while [ ! -S "$S" ] && [ $i -lt 1000 ] && kill -0 $SHIM 2>/dev/null; do sleep 0.02; i=$((i+1)); done
o "wayland socket $( [ -S "$S" ] && echo ok || echo missing) after $i polls"
# the manager's General settings (run/general.conf) first: the app's own ENV_ lines, later, win
EXTRA=$( (sed -n 's/^ENV_//p' "$M/run/drm/active.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$M/run/general.conf" 2>/dev/null; sed -n 's/^ENV_//p' "$D/apk.conf"; sed -n 's/^ENV_//p' "$R/settings.conf" 2>/dev/null) | tr '\n' ' ' )
# per-app private storage for DRM provider persistent data (licences/certificates); no /tmp paths
mkdir -p "$P/data/drm" 2>/dev/null
chmod 700 "$P/data/drm" 2>/dev/null
DRMENV="ATL_DRM_STORAGE_DIR=$P/data/drm"
# the chosen app locale (uk_UA.UTF-8) is usually not in the TV's C library: GTK then warns "Locale not
# supported by C library. Using the fallback 'C' locale" on every start (HD AlfaBox log). Keep ATL_LOCALE
# for the app, but give the C library a locale it has. Later env assignments win, so LOCENV goes after $EXTRA.
LOCENV=
WANTLOC=$(sed -n 's/^ENV_LANG=//p' "$M/run/general.conf" 2>/dev/null | head -1)
if [ -n "$WANTLOC" ] && [ ! -d "/usr/lib/locale/$WANTLOC" ] && [ ! -d "/usr/lib/locale/${WANTLOC%%.*}" ]; then
	LOCENV="LANG=C.UTF-8 LC_ALL=C.UTF-8"
	o "locale $WANTLOC is not in the TV C library: C.UTF-8 for GTK, ATL_LOCALE stays for the app"
fi
# atlfix32.so is optional. If the TV's loader can't load a preload (e.g. a symbol version is missing),
# the process dies at exec, so test it with /bin/true first and leave it out if it fails.
PRELOAD=
if [ -f "$M/bin/atlfix32.so" ] && LD_PRELOAD="$M/bin/atlfix32.so" /bin/true 2>/dev/null; then
	PRELOAD="$M/bin/atlfix32.so"
else
	o "atlfix32.so does not load under this TV's loader; starting without the preload (LG PulseAudio fix + crash backtrace off)"
fi
# webOS 4's Widevine CDM (libwvcdm_shared) needs libgmp.so.3, which asks for an executable
# stack. When the app starts without the GPU path (ATL_GL=sw, run/gpu-off), the loader has
# not made the stack executable early and dlopen(libwvcdm) fails (EINVAL). Preload it with
# the app whenever a DRM provider is configured.
case " $EXTRA " in
*" ATL_DRM_PROVIDER="*)
	[ -f /usr/lib/libgmp.so.3 ] && PRELOAD="${PRELOAD:+$PRELOAD:}/usr/lib/libgmp.so.3" ;;
esac
# sound goes to the TV's PulseAudio; without its socket ALSA's default falls back to a hardware device that takes the
# audio without playing it (no sound, an underrun at every write). Where the socket is differs between webOS versions.
PS=
for ps_s in /var/run/pulse/native /run/pulse/native /tmp/pulse/native /var/run/pulse-system/native /tmp/pulseaudio/native \
	/var/run/user/*/pulse/native /run/user/*/pulse/native; do
	[ -S "$ps_s" ] && { PS=$ps_s; break; }
done
# LG webOS 3.9 (PulseAudio 2.1 / protocol 26) rejects the extra boolean
# atlfix adds for LG PulseAudio 15. Query the actual running server, with a
# bounded timeout; leave unknown/newer servers and explicit settings alone.
PAENV=
if [ -n "$PS" ]; then
	o "sound: PulseAudio at $PS"
	case " $EXTRA " in
		*" ATLFIX_NOPA="*) ;;
		*)
			if command -v pactl >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1; then
				painfo=$(LC_ALL=C PULSE_SERVER="unix:$PS" timeout 2 pactl info 2>/dev/null) ||
					painfo=$(LC_ALL=C PULSE_SERVER="unix:$PS" timeout -t 2 pactl info 2>/dev/null) || painfo=
				if printf '%s\n' "$painfo" | grep -Eq '^Server Protocol Version:[[:space:]]*26$' &&
				   printf '%s\n' "$painfo" | grep -Eq '^Server Version:[[:space:]]*2[.]1($|[.-])'; then
					PAENV=ATLFIX_NOPA=1
					o "sound: legacy PulseAudio 2.1/protocol 26; skipping newer-server extra boolean"
				fi
				unset painfo
			fi ;;
	esac
else
	o "sound: no PulseAudio socket found ($(ls -d /var/run/pulse* /run/pulse* /tmp/pulse* /var/run/user/*/pulse* 2>/dev/null | tr '\n' ' ')); ALSA plays on the hardware device"
	PS=/var/run/pulse/native
fi
# the GPU through the Wayland window (Mali TVs, see AppRun): off for this app after it ended within a minute on it
GPUENV=ATL_GPU_WL=1
# run/gpu-off holds the versions of ATL WebOS and the TV's software it was written with: another version of either
# may have fixed it, so the app gets one more try. ATL_GPU_SKIP: only this start, right after a failure
GPUVER=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$M/appinfo.json" 2>/dev/null; cat /etc/os-release /proc/version 2>/dev/null)
if [ -f "$R/gpu-off" ] && [ "$(cat "$R/gpu-off")" != "$GPUVER" ]; then
	mv -f "$R/gpu-off" "$R/gpu-failed"
	o "GPU off since another version of ATL WebOS or the TV's software: trying it again"
fi
if [ -f "$R/gpu-off" ] || [ -n "${ATL_GPU_SKIP:-}" ]; then GPUENV=ATL_GPU_WL=0; fi
# ATL accepts multiple APKs. Keep app.apk first for data and native libraries.
RESAPK=
if grep -qx 'DENSITY_SPLIT=1' "$D/apk.conf"; then
    RESAPK="$D/density.apk"
fi
# external-player bridge: the runtime writes a peer launch request (key=value lines: package, class,
# action, data, type, extras) to $R/launch.req (ATL_LAUNCH_REQ); the watcher below hands the intent to
# the peer app through /tmp/atlnr (shared, sticky) and starts it with Luna. A request left for this app
# by a peer becomes ATL_START_INTENT for this start. Discovery data: $M/run/installed-apps.json.
rm -f "$R/launch.req" "$R/install.req"
# SharedPreferences repair (HD VideoBox logs ATL-6AF9C9/ATL-F6B55B: XmlPullParserException
# "Map value without name attribute: long/int"): an element without name= makes the whole prefs
# file unreadable, so session/search state is lost and search can hang on a broken prefs read.
# Real prefs live under data/app.apk_/shared_prefs (not data/shared_prefs); repair every typed
# element there and in the old location, with unique recovered names, keep a .bak, log it.
# Session persistence (HD VideoBox forgot its session after close): a prefs
# snapshot is kept in run/prefs-snapshot while the app runs (watcher below)
# and on exit; restore any missing/empty prefs file from it before start.
# 285: snapshot and restore are atomic and validated. Before, a plain cp -f
# could copy a prefs file while the app was rewriting it (or be killed
# mid-copy), leaving a truncated snapshot that then overwrote the good one -
# and the session was lost anyway. Now: copy to a tmp file in the same
# folder, validate the XML (SharedPreferences <map>...</map>, non-empty),
# then mv over the target; an invalid/truncated file never replaces the
# previous snapshot, and every file + byte size is logged. Scope is
# shared_prefs only; databases/WebView storage are not snapshotted (known
# remaining gap, not in this pass).
xml_ok() {
	[ -s "$1" ] || return 1
	head -c 512 "$1" 2>/dev/null | grep -q '<map' || return 1
	tail -c 64 "$1" 2>/dev/null | grep -q '</map>' || return 1
	return 0
}
snap_prefs() {
	mkdir -p "$R/prefs-snapshot" 2>/dev/null
	for pf in "$P"/data/app.apk_/shared_prefs/*.xml; do
		[ -f "$pf" ] || continue
		bn=$(basename "$pf"); dst="$R/prefs-snapshot/$bn"; tmp="$dst.tmp.$$"
		if xml_ok "$pf" && cp -f "$pf" "$tmp" 2>/dev/null && xml_ok "$tmp" && mv -f "$tmp" "$dst" 2>/dev/null; then
			o "shared_prefs snapshot ($1): $bn $(stat -c %s "$dst" 2>/dev/null) bytes"
		else
			rm -f "$tmp" 2>/dev/null
			o "shared_prefs snapshot ($1) skipped $bn: invalid/truncated XML or copy failed, previous snapshot kept"
		fi
	done
	sync 2>/dev/null
}
mkdir -p "$R/prefs-snapshot" "$P/data/app.apk_/shared_prefs" 2>/dev/null
for sf in "$R"/prefs-snapshot/*.xml; do
	[ -f "$sf" ] || continue
	df="$P/data/app.apk_/shared_prefs/$(basename "$sf")"
	if [ ! -s "$df" ]; then
		tmp="$df.tmp.$$"
		if xml_ok "$sf" && cp -f "$sf" "$tmp" 2>/dev/null && xml_ok "$tmp" && mv -f "$tmp" "$df" 2>/dev/null; then
			o "shared_prefs restored from snapshot: $(basename "$sf") $(stat -c %s "$df" 2>/dev/null) bytes (session kept)"
		else
			rm -f "$tmp" 2>/dev/null
			o "shared_prefs restore skipped $(basename "$sf"): snapshot invalid/truncated XML, not restored"
		fi
	fi
done
for pf in "$P"/data/app.apk_/shared_prefs/*.xml "$P"/data/shared_prefs/*.xml; do
	[ -f "$pf" ] || continue
	if grep -qE '<(long|int|float|boolean|string|set) (value=|>)' "$pf" 2>/dev/null; then
		cp -f "$pf" "$pf.bak-long" 2>/dev/null
		for t in long int float boolean string set; do
			sed -i "s/<$t value=/<$t name=\"atl_recovered_$t\" value=/g; s/<$t>/<$t name=\"atl_recovered_$t\">/g" "$pf" 2>/dev/null
		done
		o "shared_prefs repaired: $pf had typed element without name (backup $pf.bak-long)"
	fi
done
# stable machine-id for apps/portals that refuse to start without one (HD AlfaBox log:
# xdp_portal "Cannot spawn a message bus without a machine-id"); per-app, generated once
if ! grep -qE '^[0-9a-f]{32}$' "$R/machine-id" 2>/dev/null; then head -c 16 /dev/urandom 2>/dev/null | od -An -tx1 | tr -d ' \n' > "$R/machine-id" 2>/dev/null; echo >> "$R/machine-id"; fi
o "machine-id: per-app id ready (atlfix redirects /etc/machine-id and /var/lib/dbus/machine-id to it)"
STARTENV=
if [ -f "/tmp/atlnr/launch-$ID.intent" ]; then
	mv -f "/tmp/atlnr/launch-$ID.intent" "$R/start-intent" 2>/dev/null && STARTENV="ATL_START_INTENT=$R/start-intent"
	o "start intent from a peer app: $(head -c 200 "$R/start-intent" 2>/dev/null | tr '\n' ' ')"
fi
# Match xdgshim's initial TV surface before the first layout. Leanback apps
# such as Anilife can position startup dialogs before GTK's first resize.
TVSIZE=
if grep -qx 'LEANBACK=1' "$D/apk.conf"; then
    export ATL_LEANBACK=1 ATL_FORCE_FULLSCREEN=1 ATL_DISABLE_WINDOW_DECORATIONS=1
    TVSIZE="-w 1920 -h 1080"
fi
GT0=$(up)
env $XENV XDG_RUNTIME_DIR=/tmp/xdg WAYLAND_DISPLAY="$S" HOME="$P/home" ANDROID_APP_DATA_DIR="$AD" $GPUENV \
	GSK_RENDERER=cairo PULSE_SERVER=unix:$PS $PAENV \
	SHARUN_ALLOW_LD_PRELOAD=1 LD_PRELOAD="$PRELOAD" \
	GLIBC_TUNABLES="glibc.malloc.tcache_count=0${GLIBC_TUNABLES:+:$GLIBC_TUNABLES}" \
	ATL_INPUT_FIFO="$R/ti.in" ATL_IS_TELEVISION=1 ATL_DENSITY=320 WEBOSATL_RUNTIME="$M/rt" ${SKIPLIB:+ATL_SKIP_NATIVES_EXTRACTION=1} \
	DBUS_MACHINE_ID_FILE="$R/machine-id" ATL_MACHINE_ID_FILE="$R/machine-id" ATL_LAUNCH_REQ="$R/launch.req" ATL_INSTALLED_REGISTRY="$M/run/installed-apps.json" ATL_PEER_APPS="$M/run/peer-apps.txt" $STARTENV \
	GIO_EXTRA_MODULES= $HWENV $SKIAENV $CBEENV $SPENV $LIBENV $DRMENV $EXTRA $LOCENV \
	sh "$M/rt/AppRun" $TVSIZE "$D/app.apk" ${RESAPK:+"$RESAPK"} >> "$R/app.log" 2>&1 &
ATL=$!
o "ATL pid $ATL (kernel $(uname -r))"
# launch-bridge watcher: every decision lands in nr.log AND the manager's launch-bridge.log, so a
# silent external-player failure is diagnosable from send-log even if the app then crashes (ATL-6AF9C9:
# no launch lines at all). tcache_count=0 above: HD VideoBox died in tcache_thread_shutdown
# (unaligned tcache chunk, OkHttp Dispatch thread) - no per-thread cache, no shutdown abort.
blog() { o "launch bridge: $*"; mkdir -p "$M/run" 2>/dev/null; echo "$(date '+%F %T' 2>/dev/null) $ID $*" >> "$M/run/launch-bridge.log" 2>/dev/null; }
blog "watcher started pid=$$ atl=$ATL req=$R/launch.req"
( SELF=$(sed -n 's/^PKG=//p' "$D/apk.conf" | head -1); PRE=${ID%"$SELF"}; SNAP=0
  while kill -0 $ATL 2>/dev/null; do
	SNAP=$((SNAP+1)); if [ $((SNAP % 30)) -eq 0 ]; then snap_prefs running; fi
	if [ -f "$R/install.req" ]; then
		mkdir -p /tmp/atlnr 2>/dev/null
		mv -f "$R/install.req" "/tmp/atlnr/install-$ID.req" 2>/dev/null
		o "in-app install request handed to the manager (confirm on the manager page)"
	fi
	if [ -f "$R/launch.req" ]; then
		mv -f "$R/launch.req" "$R/launch.done" 2>/dev/null
		blog "request seen: $(head -c 300 "$R/launch.done" 2>/dev/null | tr '\n' ' ')"
		PKG=$(sed -n 's/^package=//p' "$R/launch.done" | head -1)
		case "$PKG" in *[!A-Za-z0-9_.]*|"") blog "request refused (bad package: $PKG)"; toast "ATL WebOS: не вдалося відкрити зовнішній плеєр (поганий пакет $PKG)" ;;
		*)
			mkdir -p /tmp/atlnr 2>/dev/null
			# package -> webOS app id from the manager registry (authoritative). The old code
			# built $PRE$PKG where PRE=${ID%$SELF}: app ids carry the package WITHOUT dots
			# (...app.dkcvideo...), so PRE stayed the whole own id and Luna was asked to launch
			# a nonexistent id - selecting MPV in HD VideoBox silently did nothing (2026-12-18).
			TARGET=$(sed -n "s/.*\"package\": \"$PKG\", \"appid\": \"\([A-Za-z0-9._-]*\)\".*/\1/p" "$M/run/installed-apps.json" 2>/dev/null | head -1)
			if [ -z "$TARGET" ]; then
				BASE=${ID%%.app.*}.app.
				TARGET=$BASE$(printf '%s' "$PKG" | tr -d '.')
			fi
			cp -f "$R/launch.done" "/tmp/atlnr/launch-$TARGET.intent" 2>/dev/null
			blog "launching peer app $TARGET (package $PKG, external player bridge)"
			OUT=""; RC=1
			for b in luna-send-pub luna-send; do
				command -v $b >/dev/null 2>&1 || continue
				OUT=$($b -n 1 luna://com.webos.applicationManager/launch "{\"id\":\"$TARGET\"}" 2>&1); RC=$?
				case "$OUT" in *'"returnValue":true'*|*'"returnValue": true'*) RC=0; break;; esac
				[ $RC -eq 0 ] && break
			done
			if [ $RC -ne 0 ]; then
				blog "launch peer FAILED rc=$RC target=$TARGET package=$PKG luna: $(printf '%s' "$OUT" | head -c 300 | tr '\n' ' ')"
				toast "ATL WebOS: плеєр $PKG не відкрився (ціль $TARGET). Деталі у логі застосунку"
			else
				blog "launch peer ok target=$TARGET package=$PKG luna: $(printf '%s' "$OUT" | head -c 200 | tr '\n' ' ')"
			fi
			;;
		esac
	fi
	sleep 1
  done; blog "watcher ended (app exited)" ) < /dev/null >> "$R/watcher.log" 2>&1 &
WATCH=$!
# extra logging: where the app stands 20 s after its start (AppRun execs the loader, so $ATL is the app). An app that
# never writes to app.log and never shows a window (webOS 3.9, issue 19) is then caught in the act: its state, the
# kernel call each thread waits in (first number of syscall), sandbox flags, and what app.log holds by then.
if [ "$XL" = true ]; then
	( sleep 20
	  kill -0 $ATL 2>/dev/null || exit 0
	  {
		echo "$(up) app at 20 s: app.log $(wc -c < "$R/app.log" 2>/dev/null) bytes"
		grep -E '^(Name|State|Threads|VmRSS|Seccomp|NoNewPrivs|CapEff):' /proc/$ATL/status 2>&1 | tr '\n\t' '  '; echo
		for t in /proc/$ATL/task/*; do
			echo "  thread ${t##*/} $(cat $t/comm 2>/dev/null) wchan=$(cat $t/wchan 2>/dev/null) syscall=$(cut -d' ' -f1 $t/syscall 2>/dev/null)"
		done | head -40
		echo "  exe $(readlink /proc/$ATL/exe 2>/dev/null); maps: $(grep -c . /proc/$ATL/maps 2>/dev/null) lines, $(grep -o '[^/ ]*\.so[.0-9]*$' /proc/$ATL/maps 2>/dev/null | sort -u | wc -l) libraries"
	  } >> "$L" 2>&1 ) < /dev/null > /dev/null 2>&1 &
fi
@LOG_TRIM@
# a GPU whose driver refuses GTK's programs paints nothing, and the window shows what was in the memory before. The app
# itself runs on, so it is ended here and the rule below starts it again on the CPU.
if [ "$GPUENV" = ATL_GPU_WL=1 ]; then
	case " $EXTRA" in *" ATL_GL=lg "*) ;; *)
		( for t in 5 5 10 20; do
			sleep $t
			kill -0 $ATL 2>/dev/null || exit 0
			if grep -a -q "Failed to load shader program" "$R/app.log" 2>/dev/null; then
				o "the TV's GPU driver refuses GTK's programs"
				kill $ATL; sleep 2; kill -9 $ATL
				exit 0
			fi
		done ) < /dev/null > /dev/null 2>&1 &
	esac
fi
( while sleep 60; do trim; cbetrim; [ "$GPUENV" = ATL_GPU_WL=1 ] && rm -f "$R/gpu-failed"; done ) < /dev/null > /dev/null 2>&1 &
TRIM=$!
# the helper must not outlive the app: one stuck in NDL holds the TV's only video decoder
vstop() { [ -n "$VDEC" ] || return; kill $VDEC 2>/dev/null; i=0; while kill -0 $VDEC 2>/dev/null && [ $i -lt 30 ]; do sleep 0.2; i=$((i+1)); done; kill -9 $VDEC 2>/dev/null; rm -f "$V" "$V.a" "$V.awake" "$V.playing" "$V.winid" "$V.winid.region"; }
stop() { kill $WATCH 2>/dev/null; o "$1"; rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"how\": \"closed (stopped by webOS: $1)\"}"; kill $TRIM 2>/dev/null; kill $ATL 2>/dev/null; i=0; while kill -0 $ATL 2>/dev/null && [ $i -lt 25 ]; do sleep 0.2; i=$((i+1)); done; kill -9 $ATL 2>/dev/null; snap_prefs close; o "shared_prefs snapshot saved on close (session kept)"; kill $SHIM 2>/dev/null; vstop; exit 0; }
trap 'stop TERM' TERM
trap 'stop INT' INT
trap 'stop HUP' HUP
wait $SHIM
o "shim exited rc=$?"
if kill -0 $ATL 2>/dev/null; then
	rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"how\": \"the window helper (xdgshim) ended first\"}"
	BADEND=1
	kill $ATL 2>/dev/null
	wait $ATL 2>/dev/null
	o "ATL exited rc=$?"
else
	wait $ATL 2>/dev/null
	RC=$?
	[ $RC -ne 0 ] && BADEND=1
	o "ATL exited rc=$RC"
	rec "{\"ev\": \"end\", \"t\": $(date +%s), \"up\": $(up), \"rc\": $RC}"
fi
# exit diagnostics (HD AlfaBox: rc=255 after 2 s with no Java exception and no crash line): what the app
# last said, and which native libraries its packer had extracted by then, straight into nr.log
if [ -n "${BADEND:-}" ]; then
	o "exit diagnostics: last lines of app.log:"
	tail -n 30 "$R/app.log" 2>/dev/null | sed 's/^/  app| /' >> "$L"
	o "exit diagnostics: native libraries in lib/ now: $(ls "$P/data/app.apk_/lib" 2>/dev/null | tr '\n' ' ')"
	# 289: where the packer's temporary dex/odex landed (Jiagu puts vm.dex in app.apk_/.ffv5ui;
	# a long app data path corrupted the second path into <cwd>/i/vm.odex, log 133)
	fv() { stat -c %s "$1" 2>/dev/null || echo -; }
	o "exit diagnostics: packer dex files: .ffv5ui/vm.dex=$(fv "$P/data/app.apk_/.ffv5ui/vm.dex") .ffv5ui/vm.odex=$(fv "$P/data/app.apk_/.ffv5ui/vm.odex") i/vm.odex=$(fv "$D/i/vm.odex") i/vm.dex=$(fv "$D/i/vm.dex")"
	[ -d "$D/i" ] && o "exit diagnostics: app i/: $(ls -la "$D/i" 2>/dev/null | tr '\n' '|' | cut -c1-300)"
fi
kill $TRIM 2>/dev/null; kill $WATCH 2>/dev/null
vstop
# 285: final atomic prefs snapshot on normal exit too (before, only the
# 30 s watcher and the trap stop() saved one, so a clean close could lose
# up to 30 s of session state). Runs before the autotry/GPU restarts below.
snap_prefs exit
# ATL closed the app itself because the TV was about to run out of memory (ATLMemoryGuard): webOS would have restarted
# the whole TV. Say so, the app just disappeared otherwise
if tail -n 200 "$R/app.log" 2>/dev/null | grep -a -q "ATLMemory: closing the app"; then
	o "closed by ATL: the TV was out of memory"
	toast "ATL WebOS: $(title) was closed because the TV ran out of memory. Closing other apps leaves it more room."
fi
# the web engine's automatic window test (webOS 11.2 hides the app when the page's window joins it; native/atlcbe
# autotry): the helper wrote "shown <n> <uptime> <name>" to run/cbe/autotry.txt. Hidden by webOS within 8 s of that
# -> "result <n> hidden" and the app starts again with the next setting (up to 8 times per open); on screen for
# 15 s -> "result <n> ok", which the helper keeps from then on
AT=$R/cbe/autotry.txt
if [ -f "$AT" ]; then
	LS=$(grep '^shown ' "$AT" | tail -n 1)
	TI=$(echo "$LS" | cut -d' ' -f2); TT=$(echo "$LS" | cut -d' ' -f3); TN=$(echo "$LS" | cut -d' ' -f4-)
	if [ -n "$TI" ] && ! grep -q "^result $TI " "$AT"; then
		MIN=$(awk -v t="$TT" '/ window minimized/ { if ($2 + 0 >= t - 1 && $2 + 0 <= t + 8) { print $2; exit } }' "$R/shim.log" 2>/dev/null)
		if [ -n "$MIN" ]; then
			echo "result $TI hidden" >> "$AT"
			o "web engine window test: setting $TI ($TN) hidden by webOS after $(awk -v a="$TT" -v b="$MIN" 'BEGIN { printf "%.1f", b - a }') s"
			if [ "${ATL_AUTOTRY_N:-0}" -lt 8 ]; then
				ATL_AUTOTRY_N=$((${ATL_AUTOTRY_N:-0} + 1)); export ATL_AUTOTRY_N
				o "web engine window test: starting again with the next setting"
				exec sh "$0" "$@"
			fi
		elif awk -v a="$TT" -v b="$(up)" 'BEGIN { exit !(b - a >= 15) }'; then
			echo "result $TI ok" >> "$AT"
			o "web engine window test: setting $TI ($TN) stayed on screen: kept for this app"
		fi
	fi
fi
# a crash or failure within a minute on the GPU: the app starts again on the CPU. The first time (run/gpu-failed) the
# next start tries the GPU again, a second failure in a row turns it off for the app (run/gpu-off). The Wayland-window
# GPU path (Mali), or any GPU start where GTK lost the display at its first GL flush (LG C1, webOS 6.5.3: "Error
# flushing display: Invalid argument"). Not when the app's own code failed: a missing ATL native (UnsatisfiedLinkError)
# or a JNI abort ends the app on the CPU too (issue #17), and so does its own uncaught exception (exit code 10),
# unless that is about EGL or OpenGL
early() { awk -v a="$GT0" -v b="$(up)" 'BEGIN { exit !(b - a < 60) }'; }
if [ -n "${BADEND:-}" ] && [ "$GPUENV" = ATL_GPU_WL=1 ] && grep -a -q -E "GPU through the Wayland window|Error flushing display|Failed to load shader program" "$R/app.log" 2>/dev/null &&
   ! grep -a -q -E "ATL: root cause .*UnsatisfiedLinkError|JNI DETECTED ERROR|Failed anonymous mmap|heap.cc:[0-9]+\] Check failed" "$R/app.log" 2>/dev/null &&
   ! { [ "${RC:-}" = 10 ] && grep -a -q "hacky_uncaught_exception_handler: Thread" "$R/app.log" &&
       ! sed -n '/hacky_uncaught_exception_handler: Thread/,$p' "$R/app.log" | grep -a -q -E "EGL|egl[A-Z]|GLES|GLException|opengl|OpenGL|Error flushing display"; } &&
   early; then
	if [ -f "$R/gpu-failed" ]; then
		printf '%s\n' "$GPUVER" > "$R/gpu-off"
		rm -f "$R/gpu-failed"
		o "ended within a minute on the GPU again: GPU off for this app, starting it again on the CPU"
	else
		: > "$R/gpu-failed"
		o "ended within a minute on the GPU: starting it again on the CPU, the next start tries the GPU"
	fi
	toast "ATL WebOS: $(title) could not draw with the TV's GPU. Starting it again without the GPU."
	ATL_GPU_SKIP=1; export ATL_GPU_SKIP
	exec sh "$0" "$@"
fi
# the same early end on the CPU: the GPU was not the cause, so the next start may use it again
if [ "${RC:-0}" -ne 0 ] && [ "$GPUENV" = ATL_GPU_WL=0 ] && early; then
	rm -f "$R/gpu-off" "$R/gpu-failed"
	o "ended within a minute on the CPU too: GPU on again for this app from its next start"
fi
