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
var APP = 'io.github.sarahahzub.webosatl';
var RUN = '/media/developer/apps/usr/palm/applications/' + APP + '/run/';
function relayEnabled() {
	try {
		var a = JSON.parse(fs.readFileSync(RUN + 'claude-relay.json', 'utf8'));
		if (a.enabled && a.token) return true;
	} catch (e) {}
	try {
		var b = JSON.parse(fs.readFileSync(RUN + 'own-remote.json', 'utf8'));
		if (b.enabled && b.token) return true;
	} catch (e) {}
	return false;
}
function managerAlive() {
	var paths = ['/tmp/atl-manager-alive', RUN + 'manager-alive'];
	for (var i = 0; i < paths.length; i++) {
		try { var t = parseInt(fs.readFileSync(paths[i], 'utf8'), 10); if (t > 0 && (Date.now() / 1000 - t) < 90) return true; } catch (e) {}
	}
	return false;
}
function alog(s) {
	try { fs.appendFileSync(RUN + 'autostart.log', new Date().toISOString() + ' ' + s + '\n'); } catch (e) {}
}
function autostart(cb) {
	if (!relayEnabled()) { if (cb) cb(false, 'relay off'); return; }
	if (managerAlive()) { if (cb) cb(true, 'manager alive in background (heartbeat)'); return; }
	// Heartbeat is the only liveness proof: webOS keeps listing the manager app as
	// "running" after its process died in the background (2026-12-19, 0.2.276:
	// VideoBox foreground, relay silent, autostart never relaunched). Launching
	// an already-running manager is harmless; a stale heartbeat means dead.
	alog('heartbeat stale, launching manager');
	callWhileActive('luna://com.webos.applicationManager/launch', { id: APP }, function (r2) {
		alog('launch reply ' + JSON.stringify(r2.payload || {}));
		if (cb) cb(!!(r2.payload && r2.payload.returnValue), 'launch ' + JSON.stringify(r2.payload || {}));
	});
}
S.register('autostart', function (m) {
	// A scheduled activity that is never completed never fires again (the clean
	// helper completes with restart:true for the same reason): without this the
	// first tick consumed the activity and 277 never relaunched the manager.
	var act = (m.payload && m.payload.$activity) || {};
	if (act.activityId)
		S.call('luna://com.palm.activitymanager/complete', { activityId: act.activityId, restart: true }, function () {});
	autostart(function (ok, msg) { m.respond({ returnValue: ok, msg: msg }); });
});
function armAutostart() {
	var act = {
		name: ID + '.autostart',
		description: 'ATL WebOS manager autostart after update',
		type: { background: true, persist: true },
		schedule: { interval: '1m' },
		callback: { method: 'luna://' + ID + '/autostart', params: {} }
	};
	callWhileActive('luna://com.palm.activitymanager/create', { activity: act, start: true, replace: true }, function (r) {
		alog('arm activity ' + JSON.stringify(r.payload || {}));
	});
}
// arm on service start and on every manager arm call
armAutostart();
setTimeout(function () { autostart(null); }, 15000);
// Belt and braces while this service process lives: check every minute too, so a
// lost activity does not strand the relay until a manual launch.
setInterval(function () { autostart(null); }, 60000);
