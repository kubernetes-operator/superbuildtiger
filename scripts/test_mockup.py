from pathlib import Path
from playwright.sync_api import sync_playwright

p=Path(__file__).resolve().parents[1]
html=p/'mockups/playce-installer-mockup-v0.8.html'
with sync_playwright() as play:
    b=play.chromium.launch(headless=True,executable_path='/usr/bin/chromium',args=['--no-sandbox','--disable-dev-shm-usage'])
    page=b.new_page(viewport={'width':1510,'height':930},accept_downloads=True)
    err=[]
    page.on('pageerror',lambda e:err.append(str(e)))
    page.set_content(html.read_text(encoding='utf-8'),wait_until='load')
    page.wait_for_timeout(450)
    assert page.locator('#v8-builder-nav').count()==1
    assert page.locator('#v7-customer-select').count()==1
    page.locator('[data-view=wizard]').click()
    for _ in range(11):
        page.locator('#next-step').click()
    assert "CURRENT QUESTION 12 / 12" in page.locator('#step-label').inner_text()
    assert 'Installer 생성 화면' in page.locator('#next-step').inner_text()
    page.screenshot(path=str(p/'mockups/v0.8-step12.png'))
    page.locator('#next-step').click()
    page.wait_for_timeout(280)
    assert page.locator('#view-builder.active').count()==1
    assert page.locator('#v8-build-now').is_enabled()
    assert 'customer' in page.locator('#v8-builder-info').inner_text().lower() or '고객 ID' in page.locator('#v8-builder-info').inner_text()
    page.screenshot(path=str(p/'mockups/v0.8-generator.png'))
    with page.expect_download() as dl:
        page.locator('#v8-export-plan').click()
    d=dl.value
    assert d.suggested_filename.endswith('.json')
    page.locator('#v8-build-now').click()
    page.wait_for_timeout(1550)
    assert 'REAL_BUNDLE_GENERATED=false' in page.locator('#v8-build-log').inner_text()
    assert page.locator('#v8-runner-after-build').is_enabled()
    page.screenshot(path=str(p/'mockups/v0.8-build-simulation.png'))
    page.locator('#v8-runner-after-build').click()
    assert page.locator('#view-runner.active').count()==1
    page.locator('[data-view=customers]').click()
    assert page.locator('#v7-bastion-list .v7-bastion').count()>=1
    page.locator('[data-view=wizard]').click()
    page.locator('[data-jump="5"]').click()
    assert page.locator('.v7-network-card').count()>=1
    print('UI smoke: Step12 → Builder CTA → simulated build → Runner; customer/Bastion/network preserved')
    print('Console errors:',err)
    assert not err,err
    b.close()
