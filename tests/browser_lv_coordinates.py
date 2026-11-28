"""LV coordinate entry and missing-data flow using an isolated database."""
import os, subprocess, tempfile, time, urllib.request
from playwright.sync_api import sync_playwright
from pathlib import Path

os.chdir(Path(__file__).resolve().parents[1])
with tempfile.TemporaryDirectory() as tmp:
    proc=subprocess.Popen(['python','-m','app.server'],env=dict(os.environ,DATA_DIR=tmp,PORT='8098'),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            try: urllib.request.urlopen('http://127.0.0.1:8098/api/state'); break
            except OSError: time.sleep(.1)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True,executable_path='/usr/bin/chromium',args=['--no-sandbox'])
            page=browser.new_page(); errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto('http://127.0.0.1:8098');page.click('#new-order')
            page.wait_for_selector('[data-field="coordinateX"]')
            page.click('[data-close="editor"]');page.click('#nav-missing')
            x=page.locator('[data-missing-key="coordinateX"]')
            y=page.locator('[data-missing-key="coordinateY"]')
            assert x.count()==1 and y.count()==1
            x.locator('input').fill('00123.456789');x.locator('[data-missing-save]').click()
            page.wait_for_timeout(400)
            y.locator('input').fill('-18.654321');y.locator('[data-missing-save]').click()
            page.wait_for_timeout(400)
            assert page.locator('[data-missing-key="coordinateX"], [data-missing-key="coordinateY"]').count()==0
            page.reload();page.click('#nav-orders');page.locator('[data-open]').first.click()
            assert page.locator('[data-field="coordinateX"]').input_value()=='00123.456789'
            assert page.locator('[data-field="coordinateY"]').input_value()=='-18.654321'
            page.set_viewport_size({'width':390,'height':844})
            assert page.locator('[data-field="coordinateX"]').is_visible()
            backup=page.request.get('http://127.0.0.1:8098/api/backup').json()
            assert backup['orders'][0]['coordinateX']=='00123.456789'
            assert not errors,errors
            browser.close();print('PASS: missing coordinates, save, reload, precision, mobile, backup, no JS errors')
    finally:proc.terminate();proc.wait()
