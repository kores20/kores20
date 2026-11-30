"""Register OH-14's private template, edit all kinds of answers and export it."""
import base64
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
import fitz
from playwright.sync_api import sync_playwright, expect
ROOT=Path(__file__).resolve().parents[1];ORIGINAL=ROOT/'app/assets/templates/OH-14.pdf';URL='http://127.0.0.1:8092'
if not ORIGINAL.is_file():raise SystemExit('Private OH-14.pdf required')
with tempfile.TemporaryDirectory() as tmp:
    env=dict(os.environ,DATA_DIR=tmp,TEMPLATE_DIR=str(Path(tmp)/'templates'),PORT='8092',APP_PASSWORD='',DATABASE_URL='')
    proc=subprocess.Popen([sys.executable,'-m','app.server'],cwd=ROOT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:urllib.request.urlopen(URL+'/health',timeout=1);break
            except OSError:time.sleep(.1)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True,executable_path=os.getenv('CHROMIUM_PATH','/usr/bin/chromium'),args=['--no-sandbox'])
            page=browser.new_page(viewport={'width':1400,'height':1000});errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            package=io.BytesIO()
            with zipfile.ZipFile(package,'w') as z:z.writestr('templates/OH-14.pdf',ORIGINAL.read_bytes())
            page.goto(URL);page.click('#new-order');page.locator('[data-field="id"]').fill('264000123');page.locator('[data-field="id"]').blur()
            page.click('[data-close="editor"]')
            # Upload a model-only package while a work order already exists.
            page.click('#migration-open')
            page.set_input_files('#migration-file',{'name':'OH-14-template.zip','mimeType':'application/zip','buffer':package.getvalue()})
            page.click('#migration-submit');expect(page.locator('#migration-result')).to_contain_text('تم نقل 0 أمر و1 نموذج')
            page.click('[data-close="migration-dialog"]');expect(page.locator('#orders-body tr')).to_have_count(1)
            page.locator('[data-open]').first.click();page.check('[data-work="overhead"]');page.uncheck('[data-work="meter"]')
            page.click('[data-tab="checks"]');page.select_option('#check-code','OH-14')
            expect(page.locator('.checklist-row')).to_have_count(40)
            expect(page.locator('[data-check-value]')).to_have_count(160)
            assert page.locator('#editor-content img').count()==0
            assert 'تجهيز الأعمدة' in page.locator('#editor-content').inner_text()
            page.locator('[data-check-index="0"][data-check-value="نعم"]').click()
            page.locator('[data-check-index="1"][data-check-value="لا"]').click()
            page.locator('[data-check-index="2"][data-check-value="لا ينطبق"]').click()
            expect(page.locator('[data-field^="overheadNotes."]')).to_have_count(5)
            page.locator('[data-field="overheadNotes.poles"]').fill('ملاحظة خاصة بالأعمدة');page.locator('[data-field="overheadNotes.poles"]').blur()
            page.click('[data-close="editor"]');page.reload();page.locator('[data-open]').first.click();page.click('[data-tab="checks"]');page.select_option('#check-code','OH-14')
            expect(page.locator('[data-check-index="0"][data-check-value="نعم"]')).to_have_class('choice selected')
            expect(page.locator('[data-field="overheadNotes.poles"]')).to_have_value('ملاحظة خاصة بالأعمدة')
            state=page.request.get(URL+'/api/state').json();order=state['orders'][0]
            pending=[q for q in state['statuses'][order['uid']]['questions'] if q['key'].startswith('assessments.OH-14.')]
            assert len(pending)==37
            # Real PDF export of the added form, using the supplied original.
            preview=page.request.post(URL+'/api/preview',data={'order':order,'form':'OH-14'})
            assert preview.status==200
            doc=fitz.open(stream=preview.body(),filetype='pdf');assert len(doc)==1;doc.close()
            page.click('[data-tab="forms"]');expect(page.locator('[data-preview="OH-14"]')).to_have_count(1)
            page.click('[data-tab="checks"]');page.select_option('#check-code','OH-14')
            page.set_viewport_size({'width':390,'height':844});assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            page.click('[data-close="editor"]');page.click('#nav-missing');page.fill('#missing-search','الأعمال الهوائية')
            assert 'قياس الارتخاء' in page.locator('#missing-body').inner_text()
            assert not errors,errors
            browser.close();print('PASS: template-only upload preserves orders, overhead selection, 40 textual checks, notes, save/reload, missing, actual PDF, mobile')
    finally:proc.terminate();proc.wait()
