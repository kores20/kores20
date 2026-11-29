"""Two isolated browser sessions: setup, admin, Faisal, ownership and passwords."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request
from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as tmp:
    env=dict(os.environ,DATA_DIR=tmp,PORT='8096',APP_PASSWORD='legacy-browser-test-key')
    subprocess.run([sys.executable,'-c',"from app.server import put_orders;from app.schema import new_order;put_orders([dict(new_order(),uid='old-order',id='264000001')])"],cwd=ROOT,env=env,check=True)
    server=subprocess.Popen([sys.executable,'-m','app.server'],cwd=ROOT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:urllib.request.urlopen('http://127.0.0.1:8096/health',timeout=1);break
            except OSError:time.sleep(.1)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True,executable_path=os.getenv('CHROMIUM_PATH','/usr/bin/chromium'),args=['--no-sandbox'])
            admin=browser.new_context();member=browser.new_context();page=admin.new_page();errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto('http://127.0.0.1:8096')
            expect(page.locator('#login-title')).to_have_text('تفعيل حسابك الرئيسي')
            page.fill('#setup-key','legacy-browser-test-key');page.fill('#username','primary');page.fill('#password','primary-password-test');page.fill('#confirm-password','primary-password-test');page.click('#login-submit')
            page.wait_for_selector('#nav-accounts:not(.hidden)')
            expect(page.locator('#orders-body tr')).to_have_count(1)
            page.click('#nav-accounts');page.fill('#create-username','faisal');page.fill('#create-password','faisal-password-test');page.click('#create-account-submit')
            expect(page.locator('#account-message')).to_contain_text('تم إنشاء')
            with page.expect_download() as download:page.locator('a[href="/api/accounts/rollback"]').click()
            assert download.value.suggested_filename=='before-accounts-private.zip'
            page.click('[data-close="accounts-dialog"]')
            other=member.new_page();other.on('pageerror',lambda e:errors.append(str(e)))
            other.goto('http://127.0.0.1:8096');other.fill('#username','faisal');other.fill('#password','faisal-password-test');other.click('#login-submit')
            other.wait_for_selector('#account-controls:not(.hidden)')
            expect(other.locator('#orders-body tr')).to_have_count(0)
            assert other.locator('#nav-defaults').is_hidden() and other.locator('#nav-signing').is_hidden()
            other.click('#new-order');other.wait_for_selector('[data-field="id"]')
            other.locator('[data-field="id"]').fill('264000002');other.locator('[data-field="id"]').blur()
            expect(other.locator('[data-field="inspector"]')).to_have_value('فيصل العمري')
            assert other.locator('[data-field="inspector"]').get_attribute('readonly') is not None
            expect(other.locator('[data-field="inspector"] option')).to_have_count(0)
            other.click('[data-close="editor"]');other.reload();other.wait_for_selector('[data-open]')
            expect(other.locator('#orders-body tr')).to_have_count(1)
            page.reload();page.wait_for_selector('#owner-filter option[value="faisal"]',state='attached')
            expect(page.locator('#orders-body tr')).to_have_count(2)
            page.select_option('#owner-filter','faisal');expect(page.locator('#orders-body tr')).to_have_count(1)
            expect(page.locator('#orders-body')).to_contain_text('264000002')
            page.click('#nav-archive');expect(page.locator('#orders-body tr')).to_have_count(0)
            page.click('#nav-orders');page.select_option('#owner-filter','primary');expect(page.locator('#orders-body tr')).to_have_count(1)
            expect(page.locator('#orders-body')).to_contain_text('264000001')
            server.terminate();server.wait()
            server=subprocess.Popen([sys.executable,'-m','app.server'],cwd=ROOT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            for _ in range(60):
                try:urllib.request.urlopen('http://127.0.0.1:8096/health',timeout=1);break
                except OSError:time.sleep(.1)
            other.reload();other.wait_for_selector('[data-open]');expect(other.locator('#orders-body tr')).to_have_count(1)
            other.set_viewport_size({'width':390,'height':844});expect(other.locator('#logout')).to_be_visible()
            assert other.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Mobile horizontal overflow'
            other.click('#logout');other.wait_for_url('**/login')
            assert other.request.get('http://127.0.0.1:8096/api/state').status==401
            assert not errors,errors
            browser.close();print('PASS: secure setup, old orders, account creation, rollback download, separate sessions, restricted consultant, admin filtering, sessions survive server restart, mobile logout')
    finally:server.terminate();server.wait()
