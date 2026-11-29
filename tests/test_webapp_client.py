"""Mini app front end (webapp/static/app.js) run in Node with a stub DOM:
initData from the SDK or the URL fragment, the gate and the diag beacon.

Skipped when Node.js is not installed.
"""

import json
import shutil
import subprocess
from urllib.parse import quote

import pytest

from webapp import server as srv

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js not installed")

INIT = "query_id=AAH&user=%7B%22id%22%3A42%7D&auth_date=1700000000&hash=abc"
HASH = f"#tgWebAppData={quote(INIT, safe='')}&tgWebAppVersion=8.0&tgWebAppPlatform=android"

# A stub browser: every element accepts any property or method call.
HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const sc = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = { beacons: [], fetches: [], events: [], gate: false, gateText: null, link: null };
const els = {};
function el(id) {
  const t = { id, hidden: true, dataset: {}, children: [], listeners: {}, textContent: '',
    style: { setProperty() {}, removeProperty() {} },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener(type, fn) { (t.listeners[type] = t.listeners[type] || []).push(fn); } };
  return new Proxy(t, {
    get(o, k) { return k in o ? o[k] : (...a) => el(); },
    set(o, k, v) {
      o[k] = v;
      if (o.id === 'gate' && k === 'hidden' && v === false) out.gate = true;
      return true;
    },
  });
}
const byId = (id) => els[id] || (els[id] = el(id));
const body = el('body');
if (sc.bot) body.dataset.bot = sc.bot;
const ctx = {
  console, JSON, URLSearchParams, Promise, Set, Map, Math, Number, String, Array, Object, Error,
  setTimeout, clearTimeout,
  location: { protocol: 'https:', hostname: 'x.trycloudflare.com', search: '', hash: sc.hash || '' },
  document: { body, documentElement: el('html'), getElementById: byId, createElement: () => el(),
    querySelector: () => el(), addEventListener() {} },
  navigator: { onLine: true, sendBeacon(url, blob) { out.beacons.push({ url, data: JSON.parse(blob.text) }); return true; } },
  Blob: class { constructor(parts) { this.text = parts.join(''); } },
  history: { pushState() {}, replaceState() {} },
  IntersectionObserver: class { observe() {} unobserve() {} },
  getComputedStyle: () => ({ getPropertyValue: () => '#000' }),
  requestAnimationFrame: () => 0, cancelAnimationFrame() {}, scrollTo() {}, scrollY: 0,
  addEventListener() {},
  TelegramWebviewProxy: { postEvent(type) { out.events.push(type); } },
  fetch: async (path, opts) => {
    out.fetches.push({ path, init: opts.headers && opts.headers['X-Telegram-Init-Data'] });
    if (sc.response === 'network') throw new TypeError('Failed to fetch');
    const status = sc.response || 200;
    return { ok: status < 400, status, json: async () => ({ featured: [], rows: [], total_files: 0 }) };
  },
};
ctx.window = ctx;
ctx.parent = ctx;
if (sc.sdk) {
  ctx.Telegram = { WebApp: { initData: sc.sdk.initData || '', platform: 'tdesktop', version: '7.0',
    colorScheme: 'dark', themeParams: {}, ready() {}, expand() {}, isVersionAtLeast: () => false,
    BackButton: { show() {}, hide() {}, onClick() {} }, onEvent() {} } };
}
if (sc.sdkFailed) ctx.tgSdkFailed = true;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(sc.src, 'utf8'), ctx);
if (sc.fireSdkError) byId('tg-sdk').listeners.error.forEach((fn) => fn());
setTimeout(() => {
  out.gateText = byId('gate-h').textContent || null;
  out.link = byId('gate-link').hidden ? null : byId('gate-link').href;
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
}, 150);
"""


def run_page(**scenario):
    scenario["src"] = str(srv.STATIC_DIR / "app.js")
    done = subprocess.run(
        [NODE, "-e", HARNESS], input=json.dumps(scenario), capture_output=True, text=True,
        timeout=30, check=True,
    )
    return json.loads(done.stdout)


def reasons(out):
    return [b["data"]["reason"] for b in out["beacons"]]


def test_sdk_present_with_init_data_calls_the_api_without_beacons():
    out = run_page(sdk={"initData": INIT})
    assert out["fetches"] == [{"path": "api/home", "init": INIT}]
    assert out["beacons"] == [] and out["gate"] is False


def test_blocked_sdk_falls_back_to_the_url_fragment():
    out = run_page(sdkFailed=True, hash=HASH)
    assert out["fetches"] == [{"path": "api/home", "init": INIT}]  # decoded exactly once
    assert out["gate"] is False and reasons(out) == ["sdk_fallback"]
    beacon = out["beacons"][0]
    assert beacon["url"] == "api/diag"
    assert beacon["data"] == {"reason": "sdk_fallback", "status": None, "sdk_loaded": False,
                              "has_initdata": True, "platform": "android", "version": "8.0"}
    assert out["events"][:2] == ["web_app_ready", "web_app_expand"]  # told Telegram without the SDK


def test_sdk_still_loading_waits_then_boots_on_its_error_event():
    out = run_page(hash=HASH, fireSdkError=True)
    assert out["fetches"] == [{"path": "api/home", "init": INIT}]


def test_no_sdk_and_no_init_data_shows_the_gate_with_the_bot_link():
    out = run_page(sdkFailed=True, bot="MovieHubBot")
    assert out["gate"] is True and out["fetches"] == []
    assert reasons(out) == ["sdk_missing"]
    assert out["link"] == "https://t.me/MovieHubBot"


def test_sdk_without_init_data_reports_no_initdata_and_hides_a_bad_bot_name():
    out = run_page(sdk={"initData": ""}, bot="x\"><b>")
    assert out["gate"] is True and reasons(out) == ["no_initdata"] and out["link"] is None


@pytest.mark.parametrize("response,reason,gate", [
    (401, "auth_rejected", True),
    ("network", "network_error", False),
    (500, "server_error", False),
])
def test_first_api_failure_sends_one_beacon(response, reason, gate):
    out = run_page(sdk={"initData": INIT}, response=response)
    assert reasons(out) == [reason]
    assert out["gate"] is gate
    if gate:
        assert out["gateText"] == "Couldn't sign you in"
