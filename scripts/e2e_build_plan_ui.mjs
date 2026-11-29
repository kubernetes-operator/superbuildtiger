// Optional browser E2E (Sprint 01 test 8): Step 12 confirm -> Installer 생성 screen ->
// local Build Plan API -> plan JSON download. Runs against a loopback server only.
//
//   PYTHONPATH=src python3 -m superbuildtiger.cli serve --port 8799 --db out/e2e.sqlite3 &
//   NODE_PATH=/path/to/node_modules node scripts/e2e_build_plan_ui.mjs http://127.0.0.1:8799
//
// Requires an existing Node `playwright` package + Chromium; nothing is downloaded by this script.
import { createRequire } from 'node:module';
import fs from 'node:fs';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');

const base = process.argv[2] || 'http://127.0.0.1:8799';
if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/.test(base)) throw new Error('loopback URL only');
const outDir = process.argv[3] || 'out/e2e';
fs.mkdirSync(outDir, { recursive: true });
const assert = (c, m) => { if (!c) throw new Error('ASSERT: ' + m); };

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
const page = await browser.newPage({ viewport: { width: 1510, height: 930 }, acceptDownloads: true });
const errors = [];
page.on('pageerror', e => errors.push(String(e)));
const apiCalls = [];
page.on('request', r => { const u = new URL(r.url()); if (u.pathname.startsWith('/v1/') || u.pathname === '/healthz') apiCalls.push(`${r.method()} ${u.pathname}`); });
page.on('request', r => { const u = new URL(r.url()); if (u.origin !== base) errors.push('external request: ' + r.url()); });

await page.goto(base + '/', { waitUntil: 'load' });
await page.waitForFunction(() => document.getElementById('v9-api-mode')?.textContent.includes('LOCAL API'), null, { timeout: 5000 });
// Previously agreed v0.7/v0.8 features still present
assert(await page.locator('#v8-builder-nav').count() === 1, 'builder nav');
assert(await page.locator('#v7-customer-select').count() === 1, 'customer select');

// Customer view: save the selected customer's clusters to the server
await page.locator('[data-view=customers]').click();
assert(await page.locator('#v7-bastion-list .v7-bastion').count() >= 1, 'shared bastion list');
await page.locator('#v9-sync-customer').click();
await page.waitForFunction(() => /서버 저장 \d+\/\d+/.test(document.getElementById('v9-customer-sync-result')?.textContent || ''), null, { timeout: 5000 });
const syncText = await page.locator('#v9-customer-sync-result').innerText();
assert(!/실패|Error/.test(syncText), 'customer sync: ' + syncText);
await page.waitForSelector('#v9-server-customers table');

// Wizard: confirm 12 steps
await page.locator('[data-view=wizard]').click();
for (let i = 0; i < 11; i++) await page.locator('#next-step').click();
assert((await page.locator('#step-label').innerText()).includes('CURRENT QUESTION 12 / 12'), 'step 12');
assert((await page.locator('#next-step').innerText()).includes('Installer 생성 화면'), 'step 12 CTA');
await page.locator('#next-step').click();
await page.waitForSelector('#view-builder.active');
assert(await page.locator('#v8-build-now').isEnabled(), 'build CTA enabled after step 12');
assert((await page.locator('#v8-build-now').innerText()).includes('Build Plan'), 'CTA labelled as Build Plan');
await page.screenshot({ path: `${outDir}/sprint01-builder-ready.png` });

// Installer 생성 -> API
await page.locator('#v8-build-now').click();
await page.waitForSelector('#v9-job-state', { timeout: 5000 });
const state = await page.locator('#v9-job-state').innerText();
assert(state === 'PLAN_ONLY_NOT_READY_FOR_INSTALL', 'state ' + state);
const log = await page.locator('#v8-build-log').innerText();
assert(log.includes('REAL_BUNDLE_GENERATED=false') && log.includes('bundle_installable=false'), 'log labels');
assert(!/VERIFIED|INSTALLABLE\b/.test(state), 'no verified/installable label');
const storage = await page.locator('#v9-storage-source').innerText();
assert(storage.includes('Bastion NFS (검증 전용)'), 'storage source label: ' + storage);
const blockers = await page.locator('#v9-blockers').innerText();
assert(blockers.includes('HA_API_VIP_UNRESOLVED'), 'HA VIP blocker');
await page.screenshot({ path: `${outDir}/sprint01-build-plan.png`, fullPage: false });

// Download plan JSON
const [dl] = await Promise.all([page.waitForEvent('download'), page.locator('#v9-download-plan').click()]);
const file = `${outDir}/${dl.suggestedFilename()}`;
await dl.saveAs(file);
const plan = JSON.parse(fs.readFileSync(file, 'utf-8'));
assert(plan.package_kind === 'PLAN_ONLY' && plan.bundle_installable === false, 'downloaded plan flags');
assert(plan.plan.status === 'PLAN_ONLY_NOT_READY_FOR_INSTALL', 'downloaded plan status');

// Runner screen remains reachable (simulation preserved)
assert(await page.locator('#v8-runner-after-build').isEnabled(), 'runner link');
await page.locator('#v8-runner-after-build').click();
assert(await page.locator('#view-runner.active').count() === 1, 'runner view');
await page.locator('[data-view=wizard]').click();
await page.locator('[data-jump="5"]').click();
assert(await page.locator('.v7-network-card').count() >= 1, 'network cards');

// Static/offline regression: same HTML without a server keeps the original v0.8 simulation.
const html = fs.readFileSync(new URL('../mockups/playce-installer-mockup-v0.8.html', import.meta.url), 'utf-8');
const sp = await browser.newPage({ viewport: { width: 1510, height: 930 } });
sp.on('pageerror', e => errors.push('static: ' + e));
await sp.setContent(html, { waitUntil: 'load' });
await sp.waitForFunction(() => document.getElementById('v9-api-mode')?.textContent.includes('정적'), null, { timeout: 5000 });
await sp.locator('[data-view=wizard]').click();
for (let i = 0; i < 11; i++) await sp.locator('#next-step').click();
await sp.locator('#next-step').click();
await sp.waitForSelector('#view-builder.active');
assert((await sp.locator('#v8-build-now').innerText()).includes('목업'), 'static CTA keeps mockup label');
await sp.locator('#v8-build-now').click();
await sp.waitForFunction(() => document.getElementById('v8-build-log').textContent.includes('REAL_BUNDLE_GENERATED=false'), null, { timeout: 5000 });
assert(await sp.locator('#v9-job-state').count() === 0, 'no API job in static mode');
console.log('STATIC OK: offline v0.8 simulation preserved (no API calls)');

console.log('E2E OK: Step12 → Installer 생성 → POST /v1/build-plans → ' + state + ' → download ' + dl.suggestedFilename());
console.log('API calls:', [...new Set(apiCalls)].join(', '));
console.log('Page errors:', errors);
assert(!errors.length, errors.join('\n'));
await browser.close();
