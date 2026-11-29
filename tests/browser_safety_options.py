"""Safety notes and every checklist, using synthetic PDF question fixtures only."""
from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request
import fitz
from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1];URL='http://127.0.0.1:8094'
with tempfile.TemporaryDirectory() as tmp:
    templates=Path(tmp)/'templates';templates.mkdir()
    for code in ['22','26','05','06']:
        doc=fitz.open();p=doc.new_page(width=612,height=792)
        if code=='26':ys=[y+13.8 for y in [174.5,198,238,279,308,354,407,446,481,510,534,553,569]]
        elif code=='06':ys=[y+13.8 for y in [211.6,258.6,277.5,296.4,319.9,343.4]]
        else:ys=[200+i*15 for i in range(25)] if code=='05' else []
        for i,y in enumerate(ys):
            p.insert_text((370,y),f'Original printed question {i+1}',fontsize=8)
            if code=='05':p.insert_text((565,y),str(i+1),fontsize=8)
        p.insert_text((30,750),'TEST FIXTURE ONLY',fontsize=8)
        doc.save(templates/(code+'.pdf'));doc.close()
    env=dict(os.environ,DATA_DIR=tmp,TEMPLATE_DIR=str(templates),PORT='8094',APP_PASSWORD='',DATABASE_URL='')
    server=subprocess.Popen([sys.executable,'-m','app.server'],cwd=ROOT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:urllib.request.urlopen(URL+'/health',timeout=1);break
            except OSError:time.sleep(.1)
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True,executable_path=os.getenv('CHROMIUM_PATH','/usr/bin/chromium'),args=['--no-sandbox'])
            page=browser.new_page(viewport={'width':1400,'height':1000});errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            settings=page.request.get(URL+'/api/schema').json()['defaults']
            settings['formConfigs']={'22':{'fields':{'safety.0.0':{'mode':'fixed','text':'ثابت من النموذج'}}}}
            assert page.request.post(URL+'/api/save',data={'orders':[],'settings':settings}).ok
            page.goto(URL);page.click('#new-order');page.wait_for_selector('[data-field="safetyRows.0.0"]')
            field=page.locator('[data-field="safetyRows.0.0"]');expect(field).to_have_value('ثابت من النموذج')
            expect(page.locator('[data-field^="safetyRows."]')).to_have_count(9)
            field.fill('ملاحظة خاصة بهذا الأمر');field.blur()
            page.locator('[data-field="safetyRows.0.1"]').fill('');page.locator('[data-field="safetyRows.0.1"]').blur()
            page.click('[data-close="editor"]');page.click('#new-order')
            expect(field).to_have_value('ثابت من النموذج')
            page.click('[data-close="editor"]')
            state=page.request.get(URL+'/api/state').json()
            edited=next(o for o in state['orders'] if o['safetyRows'][0][0]=='ملاحظة خاصة بهذا الأمر')
            other=next(o for o in state['orders'] if o['uid']!=edited['uid'])
            assert other['safetyRows']==settings['safetyRows']
            assert other['safetyEdits']==[]
            assert edited['safetyRows'][0][1]=='' and set(edited['safetyEdits'])=={'safety.0.0','safety.0.1'}
            edited['works']=['meter','excavation','joint','termination','transformer','rmu','panel','earthing']
            assert page.request.post(URL+'/api/save',data={'orders':[edited]}).ok
            page.reload();page.locator('[data-open="'+edited['uid']+'"]').click()
            expect(field).to_have_value('ملاحظة خاصة بهذا الأمر')
            expect(page.locator('[data-field="safetyRows.0.1"]')).to_have_value('')
            page.click('[data-tab="checks"]');page.wait_for_selector('#check-code')
            codes=page.locator('#check-code option').evaluate_all('(els)=>els.map(e=>e.value)')
            assert len(codes)==12,codes
            for code in codes:
                page.select_option('#check-code',code)
                assert 'راجع نصه' not in page.locator('#editor-content').inner_text()
                assert page.locator('#original-check-template').count()==0
                row_count=page.locator('.checklist-row').count()
                assert page.locator('[data-check-value]').count()==row_count*4
                expect(page.locator('#editor-content img,.checklist-preview')).to_have_count(0)
                if code in ['26','05','06-transformer','06-rmu']:
                    labels=page.locator('.check-description>span').all_text_contents()
                    assert labels==[f'Original printed question {i+1}' for i in range(row_count)],(code,labels)
                    page.locator('[data-check-index="0"][data-check-value="لا"]').click()
                    expect(page.locator('[data-check-index="0"][data-check-value="لا"]')).to_have_class('choice selected')
            page.click('[data-tab="forms"]')
            lv=page.locator('.form-card').filter(has_text='فحص الجهد المنخفض')
            lv.locator('summary').click();expect(lv.locator('.automatic-form-row')).to_have_count(14)
            page.click('[data-tab="data"]');page.set_viewport_size({'width':390,'height':844})
            field.scroll_into_view_if_needed();expect(field).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            backup=page.request.get(URL+'/api/backup').json()
            saved=next(o for o in backup['orders'] if o['uid']==edited['uid'])
            assert saved['safetyRows'][0][0]=='ملاحظة خاصة بهذا الأمر' and saved['safetyEdits']
            page.click('[data-close="editor"]');page.click('#nav-missing');page.fill('#missing-search','Original printed question 2')
            expect(page.locator('#missing-body tr')).to_have_count(2)
            assert 'Original printed question 2' in page.locator('#missing-body').inner_text()
            assert page.locator('#missing-body img').count()==0
            assert not errors,errors
            browser.close();print('PASS: fixed safety defaults, per-order edits/blanks, independent orders, reload/backup, all written checklist questions/options, automatic LV, mobile')
    finally:server.terminate();server.wait()
