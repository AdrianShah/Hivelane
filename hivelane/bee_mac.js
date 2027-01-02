
// Hivelane bee (macOS): the logo bee in the menu bar, beside the other
// background apps. Written by hivelane/bee.py; started by hivelane/bee_mac.py,
// which draws the frames first (the Windows bee's drawing, hivelane/bee_win.py)
// and then runs
// `osascript -l JavaScript bee.js PORT TOKEN_FILE HIVELANE HOME ART FRAMES POSES`.
ObjC.import('Cocoa');

const POLL = 2.0, GIVE_UP = 300, PT = 18;
// Seconds per wing-beat frame, by state; absent = wings at rest (bee_win.FRAME_MS).
const BEAT = { live: 0.09, connecting: 0.14, warn: 0.045, block: 0.04 };
// While nothing needs a look, one beat then a rest this many seconds: a sign
// of life that costs next to nothing (every frame crosses the JS-AppKit
// bridge, so a nonstop calm flap would cost several percent of a core).
const PAUSE = { live: 8, connecting: 8 };
const TONE = { live: '#2FA36B', warn: '#F5A524', block: '#E5484D', error: '#E5484D', connecting: '#8A8D93', off: '#8A8D93' };
let view = { state: 'off', label: '', tip: 'Hivelane is starting', root: null, room: null, url: null, rooms: [], join_requests: [] };
let shown = '', failsSince = null, item = null, ticker = null, beater = null, waker = null, beatState = null, frame = 0, args = [];
// Person (room, name, agent) -> when we last announced them. Each ask has a
// new request id (the daemon asks again whenever the relay's 5-minute hold
// runs out), so notifications go by person: once, then quiet for an hour.
const REMIND_MS = 3600 * 1000;
let announced = {};
const asker = (req) => [req.room || '', req.name || '', req.agent || ''].join('\u0000');
let FRAMES = 12, POSES = 7;
const images = {};

const C = (hex, a) => {
  const n = parseInt(hex.slice(1), 16);
  return $.NSColor.colorWithSRGBRedGreenBlueAlpha(((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255, a === undefined ? 1 : a);
};

function readText(path) {
  const s = $.NSString.stringWithContentsOfFileEncodingError(path, $.NSUTF8StringEncoding, null);
  return s.isNil() ? null : s.js;
}

// SHA-256 and HMAC over ASCII strings (the token and the nonce), in plain
// JavaScript: JXA has no crypto of its own. Returns lowercase hex.
function sha256(bytes) {
  const K = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  const H = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
  const msg = bytes.slice();
  const bits = bytes.length * 8;
  msg.push(0x80);
  while (msg.length % 64 !== 56) msg.push(0);
  for (let i = 7; i >= 0; i--) msg.push(i > 3 ? 0 : (bits >>> (i * 8)) & 255);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  const W = new Array(64);
  for (let off = 0; off < msg.length; off += 64) {
    for (let t = 0; t < 16; t++) {
      W[t] = (msg[off + 4 * t] << 24) | (msg[off + 4 * t + 1] << 16) | (msg[off + 4 * t + 2] << 8) | msg[off + 4 * t + 3];
    }
    for (let t = 16; t < 64; t++) {
      const s0 = rotr(W[t - 15], 7) ^ rotr(W[t - 15], 18) ^ (W[t - 15] >>> 3);
      const s1 = rotr(W[t - 2], 17) ^ rotr(W[t - 2], 19) ^ (W[t - 2] >>> 10);
      W[t] = (W[t - 16] + s0 + W[t - 7] + s1) | 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let t = 0; t < 64; t++) {
      const t1 = (h + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + K[t] + W[t]) | 0;
      const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      h = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    [a, b, c, d, e, f, g, h].forEach((v, i) => { H[i] = (H[i] + v) | 0; });
  }
  const out = [];
  H.forEach((v) => { for (let i = 3; i >= 0; i--) out.push((v >>> (i * 8)) & 255); });
  return out;
}

function hmacHex(key, text) {
  const ascii = (s) => Array.from(s, (ch) => ch.charCodeAt(0) & 255);
  let k = ascii(key);
  if (k.length > 64) k = sha256(k);
  while (k.length < 64) k.push(0);
  const inner = sha256(k.map((b) => b ^ 0x36).concat(ascii(text)));
  return sha256(k.map((b) => b ^ 0x5c).concat(inner)).map((b) => (b < 16 ? '0' : '') + b.toString(16)).join('');
}

// The daemon proves it holds the token before the bee sends it: GET
// /health?nonce=<32 hex> without the token, answered with
// HMAC-SHA256(token, 'hivelane-daemon-proof:' + nonce) (hivelane/auth.py).
// Anything else on the port (another user's process that took it) gets
// nothing, and the bee shows Hivelane as not running.
function proveDaemon(token, timeout) {
  if (!token || !/^[\x21-\x7e]+$/.test(token)) return false;
  // A UUID is 122 random bits from the system's secure generator.
  const nonce = $.NSUUID.UUID.UUIDString.js.replace(/-/g, '').toLowerCase();
  const req = $.NSMutableURLRequest.requestWithURLCachePolicyTimeoutInterval(
    $.NSURL.URLWithString('http://127.0.0.1:' + args[0] + '/health?nonce=' + nonce), 1, timeout);
  const data = $.NSURLConnection.sendSynchronousRequestReturningResponseError(req, null, null);
  if (data.isNil()) return false;
  let reply = null;
  try { reply = JSON.parse($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding).js); } catch (e) { return false; }
  const proof = reply && typeof reply.proof === 'string' ? reply.proof : '';
  const want = hmacHex(token, 'hivelane-daemon-proof:' + nonce);
  let diff = proof.length ^ want.length;
  for (let i = 0; i < want.length; i++) diff |= (proof.charCodeAt(i) | 0) ^ want.charCodeAt(i);
  return diff === 0;
}

function fetchView() {
  const token = (readText(args[1]) || '').trim();
  if (!proveDaemon(token, 1.0)) return null;
  const req = $.NSMutableURLRequest.requestWithURLCachePolicyTimeoutInterval(
    $.NSURL.URLWithString('http://127.0.0.1:' + args[0] + '/bee'), 1, 1.0);
  req.setValueForHTTPHeaderField(token, 'X-Hivelane-Token');
  const data = $.NSURLConnection.sendSynchronousRequestReturningResponseError(req, null, null);
  if (data.isNil()) return null;
  try { return JSON.parse($.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding).js); } catch (e) { return null; }
}

function dark() {
  try { return item.button.effectiveAppearance.name.js.indexOf('Dark') >= 0; } catch (e) { return false; }
}

// A plain dot in the state's colour: only if the drawn frames are missing.
function dot(state, size) {
  const img = $.NSImage.alloc.initWithSize($.NSMakeSize(size, size));
  img.lockFocus;
  C(TONE[state] || TONE.off).setFill;
  $.NSBezierPath.bezierPathWithOvalInRect($.NSMakeRect(size * 0.25, size * 0.25, size * 0.5, size * 0.5)).fill;
  img.unlockFocus;
  return img;
}

// The bee for a state at a pose of the beat (0 = wings open, at rest), in
// the palette that suits the menu bar, `size` points square.
function bee(state, pose, size) {
  const key = [state, pose, dark() ? 'dark' : 'light', size].join('-');
  if (images[key]) return images[key];
  let img = null;
  if (args[4]) {
    const loaded = $.NSImage.alloc.initWithContentsOfFile(args[4] + '/' + state + '-' + (dark() ? 'dark' : 'light') + '-' + pose + '.png');
    if (!loaded.isNil()) { loaded.setSize($.NSMakeSize(size, size)); img = loaded; }
  }
  img = img || dot(state, size);
  img.setTemplate(false);
  images[key] = img;
  return img;
}

function pose() {
  return BEAT[view.state] ? Math.min(frame, FRAMES - frame) % POSES : 0;
}

function flapping() {
  beater = $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(BEAT[view.state], ticker, 'flap:', null, true);
}

// Wings beat like the web bee's and the Windows one's: nonstop and fast when
// amber or red, now and then when clear, folded when the daemon is away.
function beat() {
  if (beatState === view.state) return;
  beatState = view.state;
  if (beater) { beater.invalidate; beater = null; }
  if (waker) { waker.invalidate; waker = null; }
  frame = 0;
  if (BEAT[view.state]) flapping();
}

function menuItem(title, action, value) {
  const m = $.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(title, action || null, '');
  if (action) m.setTarget(ticker);
  if (value) m.setRepresentedObject($(value));
  return m;
}

function info(menu, text) {
  (text || 'Hivelane').split('\n').forEach((line) => menu.addItem(menuItem(line, null)));
}

// What you can do about one room: open its dashboard, copy its code.
function roomActions(menu, room) {
  const open = menuItem('Open the dashboard', 'openDashboard:', room.url || room.root || '');
  if (!room.url && !(args[2] && room.root)) open.setTarget(null);
  menu.addItem(open);
  const copy = menuItem(room.room ? 'Copy room code ' + room.room : 'Copy room code', room.room ? 'copyCode:' : null, room.room);
  menu.addItem(copy);
}

function joinRequestMenu(req) {
  const room = req.room || view.room || '?';
  const title = (req.name || 'Someone') + ' wants to join ' + room;
  const row = menuItem(title, null);
  const sub = $.NSMenu.alloc.init;
  sub.addItem(menuItem('Let in', 'approveJoin:', req.request_id));
  sub.addItem(menuItem('Turn away', 'denyJoin:', req.request_id));
  row.setSubmenu(sub);
  return row;
}

function buildMenu() {
  const menu = $.NSMenu.alloc.init;
  const joinReqs = view.join_requests || [];
  if (joinReqs.length > 0) {
    joinReqs.forEach((req) => {
      if (req && req.request_id) menu.addItem(joinRequestMenu(req));
    });
    menu.addItem($.NSMenuItem.separatorItem);
  }
  const rooms = view.rooms || [];
  if (rooms.length > 1) {
    // In several rooms at once: one line each, worst first, with its own
    // bee; hover for its status and what to do about it.
    info(menu, view.tip);
    menu.addItem($.NSMenuItem.separatorItem);
    // The room that needs a look most (the one the tip names), one click away.
    const open = menuItem('Open the dashboard (' + (view.room || '?') + ')', 'openDashboard:', view.url || view.root || '');
    if (!view.url && !(args[2] && view.root)) open.setTarget(null);
    menu.addItem(open);
    menu.addItem($.NSMenuItem.separatorItem);
    rooms.forEach((room) => {
      const said = room.label || (room.state === 'live' ? 'all clear' : room.state);
      const row = menuItem((room.room || '?') + ' · ' + room.name + ' — ' + said, null);
      row.setImage(bee(room.state, 0, 16));
      const sub = $.NSMenu.alloc.init;
      info(sub, room.tip);
      sub.addItem($.NSMenuItem.separatorItem);
      roomActions(sub, room);
      row.setSubmenu(sub);
      menu.addItem(row);
    });
  } else {
    info(menu, view.tip);
    menu.addItem($.NSMenuItem.separatorItem);
    roomActions(menu, view);
  }
  menu.addItem($.NSMenuItem.separatorItem);
  // A click hides it for now: the next `hivelane up` brings it back, so a
  // stray click costs nothing. Holding Option turns it into hiding it until
  // `hivelane bee on`.
  menu.addItem(menuItem('Hide the bee', 'hideForNow:'));
  const forGood = menuItem('Hide the bee until hivelane bee on', 'hideForGood:');
  forGood.setKeyEquivalentModifierMask(1 << 19); // NSEventModifierFlagOption
  forGood.setAlternate(true);
  menu.addItem(forGood);
  item.setMenu(menu);
}

// text with attrs. Filled in after `new`, not alloc.initWithStringAttributes:
// on macOS 27 JavaScript for Automation finds no init methods on what
// NSAttributedString's alloc returns, and the throw ended the whole bee.
function styled(text, attrs) {
  const out = $.NSMutableAttributedString.new;
  out.mutableString.setString(text);
  out.setAttributesRange(attrs, $.NSMakeRange(0, out.length));
  return out;
}

function render() {
  const key = JSON.stringify([view, dark()]);
  if (key === shown) return;
  shown = key;
  const button = item.button;
  button.setImage(bee(view.state, pose(), PT));
  button.setImagePosition(view.label ? 2 : 1); // image left of the title, or image only
  if (view.label) {
    const font = $.NSFont.monospacedDigitSystemFontOfSizeWeight(12, 0.23);
    const attrs = $.NSDictionary.dictionaryWithObjectsForKeys($([font, C(TONE[view.state] || TONE.off)]), $([$.NSFontAttributeName, $.NSForegroundColorAttributeName]));
    button.setAttributedTitle(styled(' ' + view.label, attrs));
  } else {
    button.setTitle('');
  }
  button.setToolTip(view.tip || '');
  buildMenu();
  beat();
}

function notify(text) {
  try {
    const sa = Application.currentApplication();
    sa.includeStandardAdditions = true;
    sa.displayNotification(text, { withTitle: 'Hivelane' });
  } catch (e) {
    // No notification permission: the bee still hides.
  }
}

function notifyRequests() {
  const now = Date.now();
  (view.join_requests || []).forEach((req) => {
    if (!req || !req.request_id) return;
    const key = asker(req);
    if (announced[key] && now - announced[key] < REMIND_MS) return;
    announced[key] = now;
    notify((req.name || 'Someone') + ' wants to join ' + (req.room || view.room || 'your room'));
  });
}

function decideJoin(requestId, approve) {
  if (!requestId) return;
  // Answered: if they ask again later, that is news.
  (view.join_requests || []).forEach((req) => { if (req && req.request_id === requestId) delete announced[asker(req)]; });
  const token = (readText(args[1]) || '').trim();
  if (!proveDaemon(token, 2.0)) { tick(); return; }
  const req = $.NSMutableURLRequest.requestWithURLCachePolicyTimeoutInterval(
    $.NSURL.URLWithString('http://127.0.0.1:' + args[0] + '/rooms/decide'), 1, 2.0);
  req.setHTTPMethod('POST');
  req.setValueForHTTPHeaderField(token, 'X-Hivelane-Token');
  req.setValueForHTTPHeaderField('application/json', 'Content-Type');
  const body = $.NSString.stringWithString(JSON.stringify({ request_id: requestId, approve: !!approve }));
  req.setHTTPBody(body.dataUsingEncoding($.NSUTF8StringEncoding));
  $.NSURLConnection.sendSynchronousRequestReturningResponseError(req, null, null);
  tick();
}

function quit() {
  $.NSStatusBar.systemStatusBar.removeStatusItem(item);
  $.NSApplication.sharedApplication.terminate(null);
}

ObjC.registerSubclass({
  name: 'HivelaneBeeTicker',
  superclass: 'NSObject',
  methods: {
    'poll:': { types: ['void', ['id']], implementation: function () { tick(); } },
    'flap:': {
      types: ['void', ['id']],
      implementation: function () {
        frame = (frame + 1) % FRAMES;
        item.button.setImage(bee(view.state, pose(), PT));
        if (frame === 0 && PAUSE[view.state] && beater) {
          beater.invalidate; beater = null;
          waker = $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(PAUSE[view.state], ticker, 'wake:', null, false);
        }
      },
    },
    'wake:': {
      types: ['void', ['id']],
      implementation: function () {
        waker = null;
        if (BEAT[view.state] && !beater) flapping();
      },
    },
    'openDashboard:': {
      types: ['void', ['id']],
      implementation: function (sender) {
        const target = sender.representedObject.js || '';
        if (/^https?:\/\//.test(target)) {
          $.NSWorkspace.sharedWorkspace.openURL($.NSURL.URLWithString(target));
        } else if (args[2] && target) {
          $.NSTask.launchedTaskWithLaunchPathArguments(args[2], $(['open', '--root', target]));
        }
      },
    },
    'copyCode:': {
      types: ['void', ['id']],
      implementation: function (sender) {
        const board = $.NSPasteboard.generalPasteboard;
        board.clearContents;
        board.setStringForType(sender.representedObject, $.NSPasteboardTypeString);
      },
    },
    'approveJoin:': {
      types: ['void', ['id']],
      implementation: function (sender) {
        decideJoin(sender.representedObject.js || '', true);
      },
    },
    'denyJoin:': {
      types: ['void', ['id']],
      implementation: function (sender) {
        decideJoin(sender.representedObject.js || '', false);
      },
    },
    'hideForNow:': {
      types: ['void', ['id']],
      implementation: function () {
        notify('The bee is hidden until the next hivelane up. Run hivelane bee on to bring it back now.');
        quit();
      },
    },
    'hideForGood:': {
      types: ['void', ['id']],
      implementation: function () {
        $('').writeToFileAtomicallyEncodingError(args[3] + '/bee-hidden', true, $.NSUTF8StringEncoding, null);
        notify('The bee is hidden. Run hivelane bee on to bring it back.');
        quit();
      },
    },
  },
});

function tick() {
  const next = fetchView();
  if (next === null) {
    failsSince = failsSince || Date.now();
    if (Date.now() - failsSince > GIVE_UP * 1000) quit();
  } else {
    failsSince = null;
  }
  view = next || { state: 'off', label: '', tip: 'Hivelane is not running', root: null, room: null, url: null, rooms: [], join_requests: [] };
  notifyRequests();
  render();
}

function run(argv) {
  args = argv;
  FRAMES = parseInt(args[5], 10) || FRAMES;
  POSES = parseInt(args[6], 10) || POSES;
  const app = $.NSApplication.sharedApplication;
  app.setActivationPolicy(1); // accessory: no Dock icon
  ticker = $.HivelaneBeeTicker.alloc.init;
  item = $.NSStatusBar.systemStatusBar.statusItemWithLength(-1); // variable length
  tick();
  $.NSTimer.scheduledTimerWithTimeIntervalTargetSelectorUserInfoRepeats(POLL, ticker, 'poll:', null, true);
  app.run;
}
