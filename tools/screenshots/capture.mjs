// Captures the documentation screenshots from the panel served by harness.py.
// Usage: node tools/screenshots/capture.mjs --chrome <path to chrome> [--url http://127.0.0.1:8765/] [--only name,...]
// Headless Chrome over the DevTools protocol (Node 24: built-in WebSocket). The browser clock,
// timezone and locale follow the harness: Europe/Berlin, de-DE, the frozen screenshot time.
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const here = dirname(fileURLToPath(import.meta.url));
const output = resolve(here, '..', '..', 'docs', 'screenshots');
const { values: args } = parseArgs({ options: {
  chrome: { type: 'string' }, url: { type: 'string', default: 'http://127.0.0.1:8765/' },
  only: { type: 'string' }, now: { type: 'string' }, port: { type: 'string', default: '9333' },
} });
if (!args.chrome) throw new Error('--chrome is required');

const DESKTOP = { width: 1210, height: 900, mobile: false };
const PHONE = { width: 390, height: 844, mobile: true };
const WIZARD = [
  "doc.querySelector('[data-section=\"wizard\"]').click()",
  "doc.querySelector('.wizard-warning button')?.click()",
  "doc.querySelector('[data-eos-wizard] .btn.primary').click()",
  "doc.querySelector('[data-eos-wizard]').scrollIntoView()",
];
// name, route, viewport, full page, steps inside the panel before the capture
export const SHOTS = [
  { name: 'overview', route: 'overview', view: DESKTOP, full: true },
  { name: 'mobile', route: 'overview', view: PHONE, full: false },
  { name: 'battery', route: 'battery', view: DESKTOP, full: true },
  { name: 'vehicle', route: 'car', view: DESKTOP, full: true },
  { name: 'pv', route: 'pv', view: DESKTOP, full: true },
  { name: 'usage', route: 'usage/house', view: DESKTOP, full: true },
  { name: 'costs', route: 'usage/total', view: DESKTOP, full: true },
  { name: 'settings', route: 'settings', view: DESKTOP, full: true,
    steps: ["doc.querySelector('[data-section=\"costs\"]').click()"] },
  // The wizard needs control handed back first; these two run last.
  { name: 'wizard', route: 'settings', view: DESKTOP, full: true, steps: WIZARD },
  { name: 'wizard-mobile', route: 'settings', view: { width: 375, height: 1400, mobile: true }, full: false, steps: WIZARD },
];

const sleep = ms => new Promise(done => setTimeout(done, ms));

async function json(url) {
  for (let attempt = 0; attempt < 50; attempt++) {
    try { return await (await fetch(url)).json(); } catch { await sleep(200); }
  }
  throw new Error('No answer from ' + url);
}

class Session {
  constructor(socket) {
    this.socket = socket; this.next = 0; this.pending = new Map();
    socket.addEventListener('message', event => {
      const message = JSON.parse(event.data);
      const waiting = this.pending.get(message.id);
      if (!waiting) return;
      this.pending.delete(message.id);
      message.error ? waiting.reject(new Error(JSON.stringify(message.error))) : waiting.resolve(message.result);
    });
  }
  send(method, params = {}, sessionId) {
    const id = ++this.next;
    this.socket.send(JSON.stringify({ id, method, params, sessionId }));
    return new Promise((resolve, reject) => this.pending.set(id, { resolve, reject }));
  }
}

const profile = mkdtempSync(join(tmpdir(), 'eos-docs-chrome-'));
const browser = spawn(args.chrome, ['--headless=new', '--remote-debugging-port=' + args.port, '--user-data-dir=' + profile,
  '--no-first-run', '--no-default-browser-check', '--hide-scrollbars', '--force-color-profile=srgb',
  '--lang=de-DE', 'about:blank'], { stdio: 'ignore' });
try {
  const version = await json(`http://127.0.0.1:${args.port}/json/version`);
  const socket = new WebSocket(version.webSocketDebuggerUrl);
  await new Promise((done, fail) => { socket.onopen = done; socket.onerror = fail; });
  const cdp = new Session(socket);
  const clock = args.now ? { now: args.now } : await json(new URL('docs-clock', args.url));
  const only = args.only ? new Set(args.only.split(',')) : null;
  for (const shot of SHOTS.filter(item => !only || only.has(item.name))) {
    const { targetId } = await cdp.send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await cdp.send('Target.attachToTarget', { targetId, flatten: true });
    const call = (method, params) => cdp.send(method, params, sessionId);
    const offset = Date.parse(clock.now) - Date.now();
    await call('Page.enable');
    await call('Runtime.enable');
    await call('Emulation.setTimezoneOverride', { timezoneId: 'Europe/Berlin' });
    await call('Emulation.setLocaleOverride', { locale: 'de-DE' });
    await call('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-color-scheme', value: 'dark' }] });
    await call('Emulation.setDeviceMetricsOverride', { width: shot.view.width, height: shot.view.height,
      deviceScaleFactor: 1, mobile: shot.view.mobile });
    // Every frame, the panel iframe included, sees the harness time.
    await call('Page.addScriptToEvaluateOnNewDocument', { source: `(() => {
      const RealDate = Date, offset = ${offset};
      class DocsDate extends RealDate {
        constructor(...values) { if (values.length) super(...values); else super(RealDate.now() + offset); }
        static now() { return RealDate.now() + offset; }
      }
      globalThis.Date = DocsDate;
    })();` });
    await call('Page.navigate', { url: args.url });
    const evaluate = async expression => (await call('Runtime.evaluate', { expression, awaitPromise: true,
      returnByValue: true })).result.value;
    const frame = "document.querySelector('eos-energy-panel iframe')";
    for (let i = 0; i < 100 && !await evaluate(`!!${frame}?.contentDocument?.querySelector('main')`); i++) await sleep(200);
    await evaluate(`${frame}.contentWindow.location.hash = '#${shot.route}'`);
    await sleep(6000);
    for (const step of shot.steps ?? []) {
      await evaluate(`(() => { const doc = ${frame}.contentDocument; ${step}; })()`);
      await sleep(3000);
    }
    if (shot.full) {
      const height = await evaluate(`${frame}.contentDocument.documentElement.scrollHeight`);
      await call('Emulation.setDeviceMetricsOverride', { width: shot.view.width, height,
        deviceScaleFactor: 1, mobile: shot.view.mobile });
      await sleep(2500);
    }
    const { data } = await call('Page.captureScreenshot', { format: 'jpeg', quality: 86 });
    writeFileSync(join(output, shot.name + '.jpg'), Buffer.from(data, 'base64'));
    console.log('captured', shot.name);
    await cdp.send('Target.closeTarget', { targetId });
  }
  socket.close();
} finally {
  browser.kill();
  await sleep(500);
  rmSync(profile, { recursive: true, force: true, maxRetries: 5 });
}
