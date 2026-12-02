// Optional browser E2E (Sprint 01/01b). Use scripts/run_e2e.sh, which creates a throwaway users file with
// a random password, starts a loopback server on a temp DB and passes E2E_USER / E2E_PASS via env.
// Requires an existing Node `playwright` package + Chromium; nothing is downloaded by this script.
import { createRequire } from 'node:module';
import fs from 'node:fs';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');

const base = process.argv[2] || 'http://127.0.0.1:8799';
if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/.test(base)) throw new Error('loopback URL only');
const outDir = process.argv[3] || 'out/e2e';
const USER = process.env.E2E_USER, PASS = process.env.E2E_PASS;
if (!USER || !PASS) throw new Error('E2E_USER/E2E_PASS required (use scripts/run_e2e.sh)');
fs.mkdirSync(outDir, { recursive: true });
const assert = (c, m) => { if (!c) throw new Error('ASSERT: ' + m); };
const step = m => console.log('  ✓ ' + m);

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
const ctx = await browser.newContext({ viewport: { width: 1510, height: 930 }, acceptDownloads: true });
const page = await ctx.newPage();
const errors = [];
page.on('pageerror', e => errors.push(String(e)));
page.on('request', r => { const u = new URL(r.url()); if (u.origin !== base && !u.protocol.startsWith('blob') && !u.protocol.startsWith('data')) errors.push('external request: ' + r.url()); });
const api = (method, path, body) => page.evaluate(async ([m, p, b]) => {
  const r = await fetch(p, { method: m, credentials: 'same-origin', headers: b ? { 'Content-Type': 'application/json' } : {}, body: b ? JSON.stringify(b) : undefined });
  return { status: r.status, body: await r.json().catch(() => null) };
}, [method, path, body]);
const syncIdle = async () => { await page.waitForTimeout(1500); await page.evaluate(() => window.PlayceV09.syncNow()); };

// 1. Login gate
await page.goto(base + '/mockups/playce-installer-mockup-v0.8.html', { waitUntil: 'load' });
await page.waitForSelector('#v9-login-form', { timeout: 5000 });
assert((await api('GET', '/v1/customers')).status === 401, 'API requires login');
await page.fill('#v9-login-user', USER);
await page.fill('#v9-login-pass', 'Wrong-Password-123!');
await page.click('#v9-login-submit');
await page.waitForFunction(() => document.getElementById('v9-login-error')?.textContent.includes('올바르지'), null, { timeout: 5000 });
assert(await page.inputValue('#v9-login-pass') === '', 'password field cleared after failure');
await page.fill('#v9-login-pass', PASS);
await page.click('#v9-login-submit');
step('login gate: 401 before login, wrong password rejected, login ok');

// 2. Migrate browser-only (demo) workspace to the server
await page.waitForSelector('#v9-migrate-yes', { timeout: 5000 });
await page.screenshot({ path: `${outDir}/sprint01b-migrate.png` });
await page.click('#v9-migrate-yes');
await page.waitForFunction(() => !document.getElementById('v9-overlay') && /서버 작업공간 로드됨/.test(document.getElementById('v9-sync-state')?.textContent || ''), null, { timeout: 10000 });
const uids = await page.evaluate(() => clusters.map(c => c.uid));
assert(uids.length >= 2 && uids.every(u => u.startsWith('CLU-')), 'browser now holds server cluster IDs: ' + uids);
const custIds = await page.evaluate(() => window.PlayceV07.customers().map(c => c.id));
assert(custIds.every(id => id.startsWith('CUS-')), 'server customer IDs');
assert((await page.locator('#v9-user').innerText()).includes(USER), 'user shown');
step(`migration: ${uids.length} clusters imported; browser state replaced by server IDs`);

// 3. Kubespray release catalog in wizard (pin latest-1, retained list)
await page.evaluate(() => { const k = clusters.find(c => c.spec.engine === 'kubespray'); active = k.uid; renderAll(); });
await page.locator('[data-view=wizard]').click();
let found = false;
for (let j = 0; j < 12 && !found; j++) { await page.locator(`[data-jump="${j}"]`).click(); found = await page.locator('#f-kubesprayVersion').count() > 0; }
assert(found, 'kubesprayVersion field present');
const hint = await page.locator('#f-kubesprayVersion').locator('xpath=..').locator('.hint').innerText();
assert(hint.includes('고정(기본) v2.31.0') && hint.includes('v2.27.1'), 'release hint: ' + hint);
assert(await page.locator('#v9-ks-releases option').count() === 6, 'six retained releases offered');
await page.fill('#f-kubesprayVersion', 'v2.30.0');
await syncIdle();
const activeId = await page.evaluate(() => active);
const d1 = await api('GET', `/v1/clusters/${activeId}/draft`);
assert(d1.status === 200 && d1.body.design.engine_release === 'v2.30.0', 'autosaved engine_release to server');
step(`autosave: edit stored as revision ${d1.body.revision} (engine_release v2.30.0)`);

// 4. Step 12 → Installer 생성 → Build Plan
await page.locator('[data-view=wizard]').click();
await page.locator('[data-jump="0"]').click();
for (let i = 0; i < 11; i++) await page.locator('#next-step').click();
assert((await page.locator('#next-step').innerText()).includes('Installer 생성 화면'), 'step 12 CTA');
await page.locator('#next-step').click();
await page.waitForSelector('#view-builder.active');
assert(await page.locator('#v8-build-now').isEnabled(), 'build CTA enabled');
await page.locator('#v8-build-now').click();
await page.waitForSelector('#v9-job-state', { timeout: 8000 });
const state = await page.locator('#v9-job-state').innerText();
assert(state === 'PLAN_ONLY_NOT_READY_FOR_INSTALL', 'state ' + state);
const er = await page.locator('#v9-engine-release').innerText();
assert(er.includes('v2.30.0') && er.includes('retained'), 'engine release shown: ' + er);
assert((await page.locator('#v9-storage-source').innerText()).includes('Bastion NFS (검증 전용)'), 'storage label');
assert((await page.locator('#v9-blockers').innerText()).includes('ENGINE_RELEASE_NOT_VERIFIED'), 'release blocker');
assert((await page.locator('#v8-build-log').innerText()).includes('REAL_BUNDLE_GENERATED=false'), 'log label');
await page.screenshot({ path: `${outDir}/sprint01b-build-plan.png` });
const [dl] = await Promise.all([page.waitForEvent('download'), page.locator('#v9-download-plan').click()]);
const file = `${outDir}/${dl.suggestedFilename()}`; await dl.saveAs(file);
const plan = JSON.parse(fs.readFileSync(file, 'utf-8'));
assert(plan.bundle_installable === false && plan.plan.engine_release.tag === 'v2.30.0', 'downloaded plan');
assert(plan.requirements.retention.policy.retained_tags.length === 6, 'retention policy in plan');
step(`build plan: ${state}, Kubespray v2.30.0 (retained), downloaded ${dl.suggestedFilename()}`);

// 4b. Installable bundle: nodes → readiness → ack → build → download (fixture asset set, nothing executed)
await page.waitForSelector('#v10-panel');
assert((await page.locator('#v8-build-top').innerText()).includes('Installer 생성'), 'top CTA label');
await page.locator('#v8-build-top').click();
await page.waitForSelector('#v10-ready-state', { timeout: 8000 });
step('top "Installer 생성" CTA → bundle readiness: ' + await page.locator('#v10-ready-state').innerText());
await page.selectOption('#v10-mode', 'airgap');
await page.fill('#v10-ssh', 'playce');
if (await page.locator('#v10-bastion').isEnabled()) await page.fill('#v10-bastion', '10.0.0.5');
const nrows = await page.locator('[data-v10-ip]').count();
assert(nrows === 5, 'node rows prefilled from design (cp3+wk2): ' + nrows);
for (let i = 0; i < nrows; i++) await page.fill(`[data-v10-ip="${i}"]`, `10.0.0.${11 + i}`);
// first check: OS repo missing → NOT READY + internet build offer (builder disabled on this server → CLI hint)
await page.click('#v10-check');
await page.waitForSelector('#v10-ready-state', { timeout: 10000 });
assert((await page.locator('#v10-ready-state').innerText()).startsWith('NOT READY'), 'not ready without OS repo');
assert(await page.locator('#v10-readiness li.bad[data-code="OS_REPO"]').count() === 1, 'OS_REPO blocker');
const offer = await page.locator('#v10-builder').innerText();
assert(offer.includes('인터넷 빌드') && offer.includes('builder build --release v2.30.0') && offer.includes('--os ubuntu-24.04'), 'builder offer: ' + offer);
await page.locator('#v10-builder').screenshot({ path: `${outDir}/sprint03-builder-offer.png` });
(await import('node:child_process')).execFileSync('python3', ['-c',
  'import sys; sys.path.insert(0,"tests"); from pathlib import Path; from test_sprint02_bundles import make_os_repo; make_os_repo(Path(sys.argv[1]))',
  process.env.E2E_ASSETS]);
await page.click('#v10-check');
await page.waitForFunction(() => document.getElementById('v10-ready-state')?.textContent.startsWith('READY'), null, { timeout: 10000 }).catch(() => {});
const ready = await page.locator('#v10-ready-state').innerText();
assert(ready.startsWith('READY'), 'readiness: ' + ready + ' / ' + await page.locator('#v10-readiness').innerText());
assert(await page.locator('#v10-ack-row').isVisible(), 'unverified release ack shown');
await page.check('#v10-ack');
await page.click('#v10-build');
await page.waitForFunction(() => document.getElementById('v10-progress') || document.getElementById('v10-bundle-state'), null, { timeout: 30000 });
await page.waitForSelector('#v10-bundle-state', { timeout: 30000 });
assert((await page.locator('#v10-bundle-state').innerText()).includes('READY · installable=true'), 'bundle ready');
await page.locator('#v10-panel').screenshot({ path: `${outDir}/sprint02-bundle.png` });
const [bdl] = await Promise.all([page.waitForEvent('download'), page.locator('#v10-download').click()]);
const bfile = `${outDir}/${bdl.suggestedFilename()}`; await bdl.saveAs(bfile);
assert(/^playce-kube-prod-a-BND-[A-Z0-9]+\.tar$/.test(bdl.suggestedFilename()), 'bundle filename ' + bdl.suggestedFilename());
const bsha = (await import('node:crypto')).createHash('sha256').update(fs.readFileSync(bfile)).digest('hex');
assert((await page.locator('#v10-done, .v10-done').innerText()).includes(bsha), 'downloaded sha256 matches UI');
assert(await page.locator('#v10-history tbody tr').count() >= 1, 'history row');
assert((await page.locator('#v10-howto').innerText()).includes('/playcecloud/srcdata'), 'howto uses /playcecloud');
await page.click('#v10-readme-btn');
await page.waitForFunction(() => (document.getElementById('v10-readme-text')?.textContent || '').includes('/playcecloud/kubespray'), null, { timeout: 8000 });
await page.click('#v10-readme-close');
step(`bundle (manual kept on build site, /playcecloud guide): OS_REPO blocker + builder offer shown; after asset build READY air-gap ${bdl.suggestedFilename()} (sha256 ${bsha.slice(0, 12)}…) downloaded`);
// 4c. Site inputs: clear names/IPs/SSH user → still READY with a SITE_INPUT warning, bundle builds
await page.click('#v10-siteall');
assert((await page.locator('#v10-site-note').innerText()).includes('현재 현장 입력 항목'), 'site-input counter');
await page.click('#v10-check');
await page.waitForFunction(() => document.querySelector('#v10-readiness li[data-code="SITE_INPUT"]'), null, { timeout: 10000 });
assert((await page.locator('#v10-ready-state').innerText()).startsWith('READY'), 'site-input bundle still READY');
const siteMsg = await page.locator('#v10-readiness li[data-code="SITE_INPUT"]').innerText();
assert(siteMsg.includes('SSH 사용자') && siteMsg.includes('IP'), 'site input warning: ' + siteMsg);
await page.check('#v10-ack');
await page.click('#v10-build');
await page.waitForFunction(() => (document.getElementById('v10-bundle-state')?.textContent || '').includes('READY') &&
  document.querySelectorAll('#v10-history tbody tr').length >= 2, null, { timeout: 30000 });
step('site inputs: names/IPs/SSH user left blank → READY (SITE_INPUT warning) and bundle built');
process.env.E2E_BUNDLE_FILE = bfile;
fs.writeFileSync(`${outDir}/bundle-path.txt`, bfile);

// 5. Reload: session cookie persists, server state restored (no migration prompt)
const confirmedRev = (await api('GET', `/v1/clusters/${activeId}/draft`)).body.revision;
await page.reload({ waitUntil: 'load' });
await page.waitForFunction(() => /서버 작업공간 로드됨/.test(document.getElementById('v9-sync-state')?.textContent || ''), null, { timeout: 8000 });
assert(await page.locator('#v9-overlay').count() === 0, 'no login/migration after reload');
const restored = await page.evaluate(id => { const c = clusters.find(x => x.uid === id); return c && { v: c.spec.kubesprayVersion, done: c.done.has(11) }; }, activeId);
assert(restored && restored.v === 'v2.30.0' && restored.done, 'restored from server: ' + JSON.stringify(restored));
step('reload: session kept, cluster restored from server (Step 12 confirmed, release v2.30.0)');

// 6. Concurrent edit → 409 conflict banner
await page.evaluate(id => { active = id; renderAll(); }, activeId);
const other = await api('GET', `/v1/clusters/${activeId}/draft`);
const bump = await api('POST', `/v1/clusters/${activeId}/draft`, { base_revision: other.body.revision, design: { ...other.body.design, nodes: { ...other.body.design.nodes, workers: 7 } } });
assert(bump.status === 201, 'other tab saved');
await page.locator('[data-view=wizard]').click();
await page.locator('[data-jump="1"]').click();
await page.evaluate(() => { cluster().spec.workers = 4; document.getElementById('question-form').dispatchEvent(new Event('change', { bubbles: true })); });
await syncIdle();
await page.waitForFunction(() => document.getElementById('v9-sync-banner')?.style.display === 'block', null, { timeout: 5000 });
assert((await page.locator('#v9-sync-banner').innerText()).includes('409'), 'conflict banner');
await page.screenshot({ path: `${outDir}/sprint01b-conflict.png` });
await page.click('#v9-conflict-overwrite');
await page.waitForFunction(() => /서버 저장됨/.test(document.getElementById('v9-sync-state')?.textContent || ''), null, { timeout: 5000 });
const after = await api('GET', `/v1/clusters/${activeId}/draft`);
assert(after.body.revision === bump.body.revision + 1, 'overwrite created a new revision (history kept)');
step(`conflict: 409 detected, user chose overwrite → revision ${after.body.revision} (rev ${confirmedRev}..${bump.body.revision} kept)`);

// 6b. Password change (8+ chars, policy enforced server-side; throwaway account)
await page.click('#v11-passwd');
await page.waitForSelector('#v11-pw-form');
await page.fill('#v11-pw-cur', PASS); await page.fill('#v11-pw-new', 'short'); await page.fill('#v11-pw-new2', 'short');
await page.click('#v11-pw-submit');
assert((await page.locator('#v11-pw-error').innerText()).includes('8자'), 'client-side 8-char rule');
await page.fill('#v11-pw-cur', 'wrong-Current-1'); await page.fill('#v11-pw-new', 'Fresh-Pass-42x'); await page.fill('#v11-pw-new2', 'Fresh-Pass-42x');
await page.click('#v11-pw-submit');
await page.waitForFunction(() => (document.getElementById('v11-pw-error')?.textContent || '').includes('현재 비밀번호'), null, { timeout: 5000 });
assert(await page.locator('#v9-login-form').count() === 0, 'wrong current password does not log out');
await page.fill('#v11-pw-cur', PASS);
await page.click('#v11-pw-submit');
await page.waitForSelector('#v11-pw-form', { state: 'detached', timeout: 5000 });
assert((await api('POST', '/v1/auth/login', { username: USER, password: PASS })).status === 401, 'old password refused');
assert((await api('POST', '/v1/auth/login', { username: USER, password: 'Fresh-Pass-42x' })).status === 200, 'new password works');
step('password change: 8-char rule, wrong current password kept session, new password works');

// 7. Logout
await page.click('#v9-logout');
await page.waitForSelector('#v9-login-form', { timeout: 5000 });
assert((await api('GET', '/v1/customers')).status === 401, 'logged out');
step('logout: session invalidated');

// 8. Static/offline regression
const html = fs.readFileSync(new URL('../mockups/playce-installer-mockup-v0.8.html', import.meta.url), 'utf-8');
const sp = await browser.newPage({ viewport: { width: 1510, height: 930 } });
sp.on('pageerror', e => errors.push('static: ' + e));
await sp.setContent(html, { waitUntil: 'load' });
await sp.waitForFunction(() => document.getElementById('v9-api-mode')?.textContent.includes('정적'), null, { timeout: 5000 });
assert(await sp.locator('#v9-overlay').count() === 0, 'no login in static mode');
await sp.locator('[data-view=wizard]').click();
for (let i = 0; i < 11; i++) await sp.locator('#next-step').click();
await sp.locator('#next-step').click();
await sp.waitForSelector('#view-builder.active');
await sp.locator('#v8-build-now').click();
await sp.waitForFunction(() => document.getElementById('v8-build-log').textContent.includes('REAL_BUNDLE_GENERATED=false'), null, { timeout: 5000 });
step('static mode: offline v0.8 simulation preserved');

console.log('E2E OK');
console.log('Page errors:', errors);
assert(!errors.length, errors.join('\n'));
await browser.close();
