// Browser E2E for the v0.9 Installer Builder page (run by scripts/run_e2e.sh after the v0.8 E2E on the same server).
import { createRequire } from 'node:module';
import fs from 'node:fs';
const require = createRequire(import.meta.url);
const { chromium } = require('playwright');
const base = process.argv[2] || 'http://127.0.0.1:8799';
if (!/^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/.test(base)) throw new Error('loopback URL only');
const outDir = process.argv[3] || 'out/e2e';
const USER = process.env.E2E_USER, PASS = process.env.E2E_PASS;
const assert = (c, m) => { if (!c) throw new Error('ASSERT: ' + m); };
const step = m => console.log('  ✓ ' + m);
const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
const page = await (await browser.newContext({ viewport: { width: 1500, height: 950 }, acceptDownloads: true })).newPage();
const errors = [];
page.on('pageerror', e => errors.push(String(e)));
page.on('request', r => { const u = new URL(r.url()); if (u.origin !== base && !/^(blob|data):/.test(u.protocol)) errors.push('external request: ' + r.url()); });
const sync = () => page.evaluate(() => window.PlayceBuilder.syncNow());

await page.goto(base + '/', { waitUntil: 'load' });
assert(page.url().endsWith('/playce-builder-v0.9.html'), 'default page is the v0.9 builder: ' + page.url());
await page.waitForSelector('#lg-form');
await page.fill('#lg-user', USER); await page.fill('#lg-pass', 'wrong-pass-1'); await page.click('#lg-submit');
await page.waitForFunction(() => document.getElementById('lg-err').textContent.length > 0, null, { timeout: 8000 }).catch(async () => { await page.screenshot({ path: `${outDir}/v09-login-fail.png` }); });
assert((await page.locator('#lg-err').innerText()).includes('올바르지'), 'wrong password message: ' + await page.locator('#lg-err').innerText());
await page.fill('#lg-pass', PASS); await page.click('#lg-submit');
await page.waitForFunction(() => /서버 작업공간/.test(document.getElementById('sync').textContent));
step('login');

// password dialog opens with the relaxed rule text and closes
await page.click('#btn-pw');
assert((await page.locator('.dialog').innerText()).includes('2종 이상'), 'password rules: 8+ chars, 2 classes');
await page.click('#pw-cancel');

// 00 customers: summary, add customer, per-customer clusters
await page.click('[data-view=customers]');
await page.fill('#cu-code', 'E2E09'); await page.fill('#cu-name', 'E2E 고객'); await page.fill('#cu-site', '판교 IDC'); await page.fill('#cu-project', 'E2E 사업');
await page.click('#cu-add');
await page.waitForFunction(() => document.getElementById('cu-table').textContent.includes('E2E 고객'));
assert((await page.locator('#cu-table').innerText()).includes('고객사 없음'), '"고객사 없음" row offered');
assert(await page.locator('#cu-metrics .metric').count() === 4, 'customer summary metrics');
await page.screenshot({ path: `${outDir}/v09-customers.png`, fullPage: true });
step('customers: summary + add customer + "고객사 없음"');

// new cluster for that customer → design flow
await page.click('#cu-new-cluster');
await page.waitForSelector('#f-cluster');
assert(await page.locator('.wsbar').isVisible(), 'workspace bar on design page');
await page.click('[data-view=customers]');
assert(!(await page.locator('.wsbar').isVisible()), 'workspace bar hidden on customers page');
await page.click('[data-view=design]');
await page.fill('#f-cluster', 'e2e-a'); await page.locator('#f-cluster').blur();
assert(await page.locator('#f-year').evaluate(e => e.tagName) === 'SELECT', 'build year is a select');
assert(!(await page.locator('#qform').innerText()).includes('운영환경'), 'no environment field');
await page.click('#q-next');
// 02 engine: Kubernetes version → Kubespray versions supporting it
const kopts = await page.locator('#f-kubernetesVersion option').allInnerTexts();
assert(kopts.some(t => t.includes('1.34.3') && t.includes('자산')), 'k8s options mark asset versions: ' + kopts);
await page.selectOption('#f-kubernetesVersion', '1.34.3');
await page.waitForFunction(() => document.getElementById('f-kubesprayVersion')?.value === 'v2.30.0');
const kso = await page.locator('#f-kubesprayVersion option').allInnerTexts();
assert(kso.every(t => /^v2\.(30|31|32)/.test(t)), 'only releases supporting 1.34: ' + kso);
step('engine: K8s 1.34.3 → Kubespray ' + kso.map(t => t.split(' ')[0]).join(','));
await page.click('#q-next');
// 03 Deploy Node: add one and select it
await page.click('details.netcard summary');
await page.fill('#b-new-name', 'Deploy-A'); await page.fill('#b-new-host', '10.0.0.5'); await page.click('#b-add');
await page.waitForFunction(() => document.querySelector('input[name=bastionRef]:checked')?.value.startsWith('BST-'), null, { timeout: 8000 }).catch(async () => { throw new Error('bastion add: ' + await page.locator('#qform').innerText().catch(()=>'') + ' | sync=' + await page.locator('#sync').innerText()); });
step('Deploy Node added in step 03 and selected');
await page.click('#q-next');
// 04 nodes: topology image
assert(await page.locator('#qform .svgbox svg').count() === 1, 'profile topology image');
await page.locator('.option:has(input[value=single])').click();
await page.waitForFunction(() => document.getElementById('qform').textContent.includes('Control Plane + Worker 통합'));
await page.locator('#qform .svgbox').screenshot({ path: `${outDir}/v09-topology-single.png` });
await page.locator('.option:has(input[value=ha])').click();
await page.click('#q-next');
// 05 OS list from the release
const oso = await page.locator('#f-os option').allInnerTexts();
assert(oso.some(t => t.includes('Rocky Linux 10')) && oso.some(t => t.includes('Debian 13')), 'latest OS listed: ' + oso.length);
await page.click('#q-next');
// 06 network: one default network, add by choice
assert(await page.locator('#qform .netcard').count() === 2, 'Kubernetes Network + add card only');
await page.locator('.option:has(input[name=net-add][value=storage])').click(); await page.click('#net-add');
assert(await page.locator('#qform .netcard').count() === 3, 'network added on demand');
await page.click('#q-next');
// 07 storage: NFS-CSI / Local only
assert(await page.locator('input[name=storage]').count() === 2, 'storage choices reduced');
for (let i = 0; i < 3; i++) await page.click('#q-next');
assert((await page.locator('#qform').innerText()).includes('설치 확인·성능 시험 방법'), 'validation guidance');
await page.click('#q-next'); await page.click('#q-next');
// 12 final design visible, confirm → generation
assert(await page.locator('#qform .svgbox svg').count() === 1, 'final design drawing');
await page.screenshot({ path: `${outDir}/v09-final.png`, fullPage: true });
await page.click('#q-next');
await page.waitForSelector('#g-inputs input');
assert((await page.locator('#qform').innerText()).includes('Cluster 상세 정보 선입력'), 'renamed section');
const btnY = await page.locator('#g-build').boundingBox(), inY = await page.locator('#g-inputs').boundingBox();
assert(btnY.y > inY.y, 'create button below the inputs');
await page.fill('#g-ssh', 'playce');
const n = await page.locator('[data-g-ip]').count();
for (let i = 0; i < n; i++) await page.fill(`[data-g-ip="${i}"]`, `10.0.1.${11 + i}`);
await page.click('#g-check');
await page.waitForSelector('#g-ready-state', { timeout: 15000 });
const rs = await page.locator('#g-ready-state').innerText();
assert(rs.startsWith('READY'), 'readiness: ' + rs + ' ' + await page.locator('#g-ready').innerText());
if (await page.locator('#g-ack-row').isVisible()) await page.check('#g-ack');
await page.click('#g-build');
await page.waitForSelector('#g-progress, #g-bundle-state', { timeout: 15000 });
await page.waitForSelector('#g-bundle-state', { timeout: 120000 });
step('Installer built: ' + await page.locator('#g-filename').innerText());
await page.click('#g-hist-refresh');
await page.waitForFunction(() => document.querySelectorAll('#g-history tbody tr').length >= 2);
const hist = await page.locator('#g-history').innerText();
assert(hist.includes('E2E 고객') && hist.includes('e2e-a'), 'history lists all bundles incl. earlier ones');
await page.screenshot({ path: `${outDir}/v09-installer.png`, fullPage: true });
step('history (all customers): ' + await page.locator('#g-history tbody tr').count() + ' rows');
await sync();
assert(!errors.length, 'page errors: ' + errors.join(' | '));
await browser.close();
console.log('v0.9 builder E2E OK');
