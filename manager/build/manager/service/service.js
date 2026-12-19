// io.github.sarahahzub.webosatl.service: the uninstall marker of the ATL WebOS manager.
// "arm" keeps one object in a DB8 kind marked private, owned by this service: webOS deletes the kind when the
// manager is uninstalled (not when it is updated), and the cleanup helper (io.github.sarahahzub.webosatl.clean)
// watches it through the Activity Manager, so the manager's uninstall starts the helper, which then removes the
// manager's Android apps. Tested on an LG webOS 10.3.2 TV.
var Service = require('webos-service');
var ID = 'io.github.sarahahzub.webosatl.service';
var KIND = ID + '.alive:1';
var HELPER = 'io.github.sarahahzub.webosatl.clean.service';
var S = new Service(ID);

// On a cold start, a pending LS2 reply may leave no referenced Node handles.
// An Activity Manager hold alone cannot prevent Node exiting in that gap.
// Keep the loop alive only until the reply, bounded if the bus goes away.
function callWhileActive(uri, params, cb) {
	var pending = setTimeout(function () {}, 30000);
	try {
		S.call(uri, params, function (r) {
			clearTimeout(pending);
			cb(r);
		});
	} catch (e) {
		clearTimeout(pending);
		throw e;
	}
}

S.register('arm', function (m) {
	armAutostart();
	var r = {};
	callWhileActive('luna://com.palm.db/putKind', { id: KIND, owner: ID, private: true, indexes: [{ name: 'alive', props: [{ name: 'alive' }] }] }, function (a) {
		r.putKind = a.payload;
		callWhileActive('luna://com.palm.db/putPermissions', { permissions: [{ type: 'db.kind', object: KIND, caller: HELPER, operations: { read: 'allow' } }] }, function (b) {
			r.putPermissions = b.payload;
			callWhileActive('luna://com.palm.db/find', { query: { from: KIND } }, function (c) {
				var have = c.payload && c.payload.results ? c.payload.results.length : 0;
				if (have > 0) {
					r.marker = 'present';
					m.respond({ returnValue: !!(a.payload && a.payload.returnValue), result: r });
					return;
				}
				callWhileActive('luna://com.palm.db/put', { objects: [{ _kind: KIND, alive: true }] }, function (d) {
					r.put = d.payload;
					m.respond({ returnValue: !!(d.payload && d.payload.returnValue), result: r });
				});
			});
		});
	});
});

// Autostart after update/boot: the manager app is killed by its own IPK update and
// webOS does not relaunch it, so the relay died until a manual launch. This service
// registers a repeating Activity Manager activity; every tick, if relay/own-remote
// is enabled and the manager is not running, it launches the manager (overlay/dark
// state is restored by the manager itself, no power toggle).
var fs = require('fs');
var cp = require('child_process');
var APP = 'io.github.sarahahzub.webosatl';
var RUN = '/media/developer/apps/usr/palm/applications/' + APP + '/run/';
function relayEnabled() {
	// Permanent access (283): the jailed service may be unable to read the
	// manager's run/*.json (282 watchdog never revived the manager live, and a
	// failed read here silently disabled it). Revive unless the manager wrote
	// an explicit watchdog-off flag (both relay and own remote disabled).
	try { fs.statSync('/tmp/atl-watchdog-off'); return false; } catch (e) {}
	try { fs.statSync(RUN + 'watchdog-off'); return false; } catch (e) {}
	return true;
}
// Close/launch through luna-send-pub, not S.call: a jailed developer service
// is denied applicationManager methods on the bus ("Denied method call", the
// same reason the clean helper uses luna-send-pub for appInstallService).
// 282 used S.call here, so close/launch likely never reached webOS.
function lunaPub(uri, params, cb) {
	cp.execFile('/usr/bin/luna-send-pub', ['-n', '1', '-w', '10000', uri, JSON.stringify(params)],
		{ timeout: 20000 }, function (e, so, se) {
			var out = String(so || '') + String(se || '');
			if (/returnValue.: ?true/.test(out)) { cb({ payload: { returnValue: true, via: 'luna-send-pub', out: out.slice(0, 200) } }); return; }
			callWhileActive(uri, params, function (r) {
				var pl = r.payload || {}; pl.via = 'bus'; pl.pubOut = out.slice(0, 200);
				cb({ payload: pl });
			});
		});
}
function heartbeatAge() {
	var best = -1, paths = ['/tmp/atl-manager-alive', RUN + 'manager-alive'];
	for (var i = 0; i < paths.length; i++) {
		try { var t = parseInt(fs.readFileSync(paths[i], 'utf8'), 10); if (t > 0) { var age = Date.now() / 1000 - t; if (age < 0) age = 0; if (best < 0 || age < best) best = age; } } catch (e) {}
	}
	return best;
}
// 285: a heartbeat timestamp in the future (TV clock jumped back, e.g. NTP
// correction after boot) counts as alive (age clamped to 0 above), not dead:
// before, managerAlive() required age >= 0, so a future heartbeat read as
// stale and the watchdog closed a healthy manager.
function managerAlive() { var age = heartbeatAge(); return age >= 0 && age < 90; }
// webos-service ends this process 5 s after its last activity; a watchdog pass
// (close zombie, launch, verify heartbeat) takes longer, so hold an activity.
function hold(name) {
	var a = null, released = false;
	function complete() { try { if (a) S.activityManager.complete(a); } catch (e) {} }
	try { S.activityManager.create(name, function (x) { a = x; if (released) complete(); }); } catch (e) {}
	return function () { if (released) return; released = true; complete(); };
}
function alog(s) {
	try { fs.appendFileSync(RUN + 'autostart.log', new Date().toISOString() + ' ' + s + '\n'); } catch (e) { try { fs.appendFileSync('/tmp/atl-autostart.log', new Date().toISOString() + ' ' + s + '\n'); } catch (e2) {} }
}
var watchdogRunning = false;
function autostart(cb) {
	if (!relayEnabled()) { if (cb) cb(false, 'relay off'); return; }
	if (managerAlive()) { if (cb) cb(true, 'manager alive in background (heartbeat)'); return; }
	if (watchdogRunning) { if (cb) cb(true, 'watchdog pass already running'); return; }
	watchdogRunning = true;
	var done = hold('atl-watchdog');
	var finish = function (ok, msg) { watchdogRunning = false; done(); if (cb) cb(ok, msg); };
	// Permanent access, root cause 2026-12-19 (0.2.276-281): webOS keeps listing
	// the manager as "running" after its process died behind another app, and
	// applicationManager/launch on that zombie is a no-op bring-to-front: the
	// relay stayed dead until a manual launch. So: close the zombie first,
	// then launch, then verify the heartbeat actually revives; retry once.
	var age = heartbeatAge();
	alog('heartbeat stale age=' + Math.round(age) + 's, closing zombie then launching manager');
	var launch = function (tries) {
		lunaPub('luna://com.webos.applicationManager/launch', { id: APP }, function (r2) {
			alog('launch reply ' + JSON.stringify(r2.payload || {}));
			setTimeout(function () {
				if (managerAlive()) { alog('manager revived, heartbeat fresh'); finish(true, 'manager revived'); return; }
				if (tries > 0) { alog('heartbeat still stale after launch, retrying close+launch'); closeThenLaunch(tries - 1); return; }
				alog('manager did not revive after close+launch retries');
				finish(false, 'manager did not revive');
			}, 20000);
		});
	};
	var closeThenLaunch = function (tries) {
		lunaPub('luna://com.webos.applicationManager/dev/closeByAppId', { id: APP }, function (r1) {
			alog('close zombie reply ' + JSON.stringify(r1.payload || {}));
			setTimeout(function () { launch(tries); }, 3000);
		});
	};
	closeThenLaunch(1);
}
S.register('autostart', function (m) {
	// A scheduled activity that is never completed never fires again (the clean
	// helper completes with restart:true for the same reason): without this the
	// first tick consumed the activity and 277 never relaunched the manager.
	var act = (m.payload && m.payload.$activity) || {};
	if (act.activityId)
		S.call('luna://com.palm.activitymanager/complete', { activityId: act.activityId, restart: true }, function () {});
	// 285: respond immediately, then do the close/launch/verify work under a
	// hold. Before, m.respond waited for the whole pass (close + launch +
	// 20 s verify + retry): Activity Manager saw an unanswered callback for
	// ~a minute and could treat the activity/service as stuck, and answering
	// is what ends the request's own activity, so the hold must be taken
	// before responding. The result goes to autostart.log instead.
	var done = hold('atl-autostart-callback');
	m.respond({ returnValue: true, msg: 'watchdog pass started' });
	autostart(function (ok, msg) { alog('watchdog pass result ok=' + ok + ' ' + msg); done(); });
});
// 284 root cause: a bare {interval:'1m'} is a *smart* interval, and smart
// intervals are only allowed in multiples of days, 1/3/6/12h and 5/10/15m
// (Activity Manager Schedule data type). '1m' smart is invalid, so the
// activity was most likely rejected / never fired and the watchdog never
// revived the manager after the 283 self-update. A 1-minute repeat must be
// precise: precise:true + a local start time + interval. Belt and braces:
// also arm a valid smart '5m' activity (same callback, which completes with
// restart:true for either activity) so revival still happens at least every
// 5 minutes if LG rejects the precise form.
function preciseSchedule() {
	var d = new Date(Date.now() + 70000);
	function p(n) { return (n < 10 ? '0' : '') + n; }
	var start = d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' +
		p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
	return { precise: true, start: start, interval: '1m', local: true };
}
function armAutostart() {
	// 285: type foreground, not background. A background activity may be
	// deferred/coalesced by Activity Manager (it is meant for work that can
	// wait), so the 1m watchdog tick could simply not run; foreground+persist
	// is what the clean helper's uninstall activity already used successfully.
	var acts = [
		{
			name: ID + '.autostart',
			description: 'ATL WebOS manager autostart after update',
			type: { foreground: true, persist: true },
			schedule: preciseSchedule(),
			callback: { method: 'luna://' + ID + '/autostart', params: {} }
		},
		{
			name: ID + '.autostart5',
			description: 'ATL WebOS manager autostart after update (5m fallback)',
			type: { foreground: true, persist: true },
			schedule: { interval: '5m' },
			callback: { method: 'luna://' + ID + '/autostart', params: {} }
		}
	];
	acts.forEach(function (act) {
		callWhileActive('luna://com.palm.activitymanager/create', { activity: act, start: true, replace: true }, function (r) {
			alog('arm activity ' + act.name + ' ' + JSON.stringify(act.schedule) + ' ' + JSON.stringify(r.payload || {}));
		});
	});
}
// arm on service start and on every manager arm call
armAutostart();
var _t1 = setTimeout(function () { autostart(null); }, 15000); if (_t1.unref) _t1.unref();
// Belt and braces while this service process lives: check every minute too, so a
// lost activity does not strand the relay until a manual launch.
var _t2 = setInterval(function () { autostart(null); }, 60000); if (_t2.unref) _t2.unref();
