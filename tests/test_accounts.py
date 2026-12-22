"""Real HTTP authorization tests with isolated SQLite and private dummy assets."""
import base64
from copy import deepcopy
from http.cookiejar import CookieJar
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from unittest.mock import patch
from http.server import ThreadingHTTPServer

from app import accounts, server
from app.schema import new_order

class Client:
    def __init__(self,base):
        self.base=base;self.csrf='';self.cookies=CookieJar()
        self.opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
    def request(self,path,data=None,csrf=True,origin=None):
        headers={}
        if data is not None:
            headers={'Content-Type':'application/json'}
            if csrf:headers['X-CSRF-Token']=self.csrf
        if origin:headers['Origin']=origin
        request=urllib.request.Request(self.base+path,data=None if data is None else json.dumps(data).encode(),headers=headers)
        try:response=self.opener.open(request,timeout=15)
        except urllib.error.HTTPError as response:
            raw=response.read();return response.code,json.loads(raw)
        raw=response.read();value=json.loads(raw) if 'application/json' in response.headers.get('Content-Type','') else raw
        if isinstance(value,dict) and value.get('csrf'):self.csrf=value['csrf']
        return response.code,value

class AccountHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.data_patch=patch.object(server,'DATA',Path(cls.tmp.name));cls.data_patch.start()
        cls.env=patch.dict(os.environ,{'APP_PASSWORD':'legacy-private-test-key'});cls.env.start()
        accounts._ATTEMPTS.clear()
        cls.legacy=dict(new_order(),uid='legacy-order',id='264000001')
        server.put_orders([cls.legacy])
        # Include binary assets in the pre-activation recovery snapshot.
        import fitz
        from PIL import Image, ImageDraw
        doc=fitz.open();page=doc.new_page(width=842,height=595.22);page.insert_text((30,30),'Recovery test template');cls.template_raw=doc.tobytes();doc.close()
        im=Image.new('RGB',(120,60),'white');ImageDraw.Draw(im).line((5,50,110,10),fill='blue',width=3);buf=io.BytesIO();im.save(buf,format='PNG');cls.ali_raw=buf.getvalue()
        from app.signing import inspect_asset
        with server.db() as c:
            c.execute('INSERT INTO templates(code,pdf) VALUES(?,?)',('LV',cls.template_raw))
            c.execute('INSERT INTO signing_assets(kind,data,metadata) VALUES(?,?,?)',('signature-ali',cls.ali_raw,json.dumps(inspect_asset(cls.ali_raw,'signature-ali'))))
        cls.http=ThreadingHTTPServer(('127.0.0.1',0),server.Handler)
        cls.thread=threading.Thread(target=cls.http.serve_forever,daemon=True);cls.thread.start()
        cls.base='http://127.0.0.1:'+str(cls.http.server_port)
        cls.admin=Client(cls.base)
        code,result=cls.admin.request('/api/auth/setup',{'setupKey':'legacy-private-test-key','username':'primary','password':'primary-password-test'})
        assert code==200,result
        code,result=cls.admin.request('/api/accounts',{'action':'create','username':'faisal','password':'faisal-password-test'})
        assert code==200,result
        cls.member_id=next(u['id'] for u in result['users'] if u['role']=='member')
        cls.member=Client(cls.base)
        code,result=cls.member.request('/api/auth/login',{'username':'faisal','password':'faisal-password-test'})
        assert code==200,result
        cls.own=cls.member.request('/api/new')[1];cls.own['id']='264000002'
        code,result=cls.member.request('/api/save',{'orders':[cls.own]})
        assert code==200,result
    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown();cls.http.server_close();cls.thread.join()
        cls.env.stop();cls.data_patch.stop();cls.tmp.cleanup()
    def test_01_authentication_and_csrf(self):
        guest=Client(self.base)
        for endpoint in ['/api/state','/api/backup','/api/template?code=LV','/api/signing/image?kind=signature-ali','/api/schema']:
            self.assertEqual(guest.request(endpoint)[0],401)
        self.assertEqual(guest.request('/api/auth/login',{'username':'primary','password':'bad'})[0],403)
        self.assertEqual(guest.request('/api/auth/login',{'username':'primary','password':'primary-password-test'},origin='https://evil.example')[0],403)
        self.assertEqual(self.member.request('/api/save',{'orders':[self.own]},csrf=False)[0],403)
        self.assertEqual(guest.request('/api/auth/setup',{'setupKey':'legacy-private-test-key','username':'intruder','password':'intruder-password'})[0],403)
    def test_02_scope_and_read_only_settings(self):
        state=self.member.request('/api/state')[1]
        self.assertEqual([o['uid'] for o in state['orders']],[self.own['uid']])
        self.assertEqual(state['orders'][0]['inspector'],'فيصل العمري')
        self.assertEqual(state['settings']['inspector'],'فيصل العمري')
        self.assertEqual(set(self.admin.request('/api/state')[1]['owners'].values()),{'primary','faisal'})
        self.assertEqual(len(self.admin.request('/api/state')[1]['orders']),2)
        for endpoint in ['/api/accounts','/api/migration','/api/accounts/rollback','/api/signing','/api/signing/image?kind=signature-ali','/api/forms/editor?code=01']:
            self.assertEqual(self.member.request(endpoint)[0],403,endpoint)
        self.assertEqual(self.member.request('/api/schema')[1]['consultants'][0]['name'],'فيصل العمري')
        self.assertEqual(len(self.member.request('/api/schema')[1]['consultants']),1)
        for body in [{'orders':[],'settings':{}},{'orders':[],'owners':{self.own['uid']:'primary'}}]:
            self.assertEqual(self.member.request('/api/save',body)[0],403)
        for endpoint,body in [('/api/forms/save',{'code':'01','config':{}}),('/api/signing/config',{'config':{}}),('/api/signing/upload',{'kind':'signature-ali','base64':'AA=='}),('/api/migration',{})]:
            self.assertEqual(self.member.request(endpoint,body)[0],403,endpoint)
        self.assertEqual(self.member.request('/api/signing/image?kind=signature-dbl-saad')[0],403)
        for action in ('upload','delete'):
            self.assertEqual(self.member.request('/api/signing/'+action,{'kind':'signature-dbl-saad','base64':'AA=='})[0],403)
    def test_03_forged_order_endpoints(self):
        foreign=deepcopy(self.legacy);foreign['inspector']='فيصل العمري'
        for endpoint,body in [('/api/save',{'orders':[foreign]}),('/api/missing',{'order':foreign}),('/api/missing-batch',{'orders':[foreign]}),('/api/preview',{'order':foreign}),('/api/export',{'orders':[foreign]}),('/api/delete',{'uid':foreign['uid']}),('/api/progress',{'uid':foreign['uid'],'stage':'delivered'})]:
            self.assertEqual(self.member.request(endpoint,body)[0],403,endpoint)
        forged=deepcopy(self.own);forged['inspector']='علي الشهري'
        for endpoint,body in [('/api/save',{'orders':[forged]}),('/api/preview',{'order':forged}),('/api/export',{'orders':[forged]}),('/api/missing',{'order':forged})]:
            self.assertEqual(self.member.request(endpoint,body)[0],403,endpoint)
        self.assertEqual(server.state()[0][-1]['uid'],'legacy-order')
    def test_04_private_jobs_and_export_signature(self):
        captured=[]
        def fake_generate(order,**kwargs):captured.append((order,kwargs));return b'fake pdf'
        with patch.object(server,'generate',side_effect=fake_generate):
            code,value=self.member.request('/api/export',{'orders':[self.own],'format':'pdf'})
            self.assertEqual(code,202)
            job=value['job']
            import time
            for _ in range(50):
                if server.JOBS[job]['state']!='working':break
                time.sleep(.02)
        self.assertNotIn('signature-ali',captured[0][1]['assets'])
        self.assertEqual(captured[0][1]['settings']['inspector'],'فيصل العمري')
        self.assertEqual(self.member.request('/api/download/'+job)[0],200)
        # A member cannot retrieve a job created by the administrator.
        server.JOBS['admin-test-job']={'state':'done','actorId':self.admin.request('/api/auth/status')[1]['user']['id'],'created':time.time(),'raw':b'private','filename':'x.pdf','mime':'application/pdf'}
        self.assertEqual(self.member.request('/api/jobs/admin-test-job')[0],403)
        self.assertEqual(self.member.request('/api/download/admin-test-job')[0],403)
    def test_04b_admin_mixed_export_keeps_faisal_policy_and_status(self):
        import time
        settings=deepcopy(server.get_settings())
        settings['formConfigs']={'01':{'fields':{'inspector':{'mode':'fixed','text':'علي الشهري'}}}}
        captured=[]
        def generate(order,**kwargs):captured.append((order,kwargs));return b'test pdf'
        with patch.object(server,'get_settings',return_value=settings), patch.object(server,'generate',side_effect=generate):
            code,result=self.admin.request('/api/export',{'orders':[self.legacy,self.own]})
            self.assertEqual(code,202)
            for _ in range(50):
                if server.JOBS[result['job']]['state']!='working':break
                time.sleep(.02)
            self.assertEqual(server.JOBS[result['job']]['state'],'done')
            admin_user=self.admin.request('/api/auth/status')[1]['user']
            status=server.status_batch([self.own],settings,user=admin_user)[self.own['uid']]['workflow']
            self.assertEqual(status['stage'],'exported')
        primary,member=captured
        self.assertIn('signature-ali',primary[1]['assets'])
        self.assertNotIn('signature-ali',member[1]['assets'])
        self.assertEqual(member[1]['settings']['formConfigs']['01']['fields']['inspector']['text'],'فيصل العمري')

    def test_05_recovery_snapshot_and_scoped_backups(self):
        code,raw=self.admin.request('/api/accounts/rollback');self.assertEqual(code,200)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            old=json.loads(z.read('orders-backup.json'))
            self.assertEqual(old['orders'],[self.legacy])
            self.assertNotIn('owners',old)
            self.assertEqual(z.read('templates/LV.pdf'),self.template_raw)
            self.assertEqual(z.read('signing/signature-ali.png'),self.ali_raw)
        backup=self.member.request('/api/backup')[1]
        self.assertEqual([o['uid'] for o in backup['orders']],[self.own['uid']])
        self.assertEqual(set(backup['owners'].values()),{'faisal'})
        with server.db() as c:
            raw_order=c.execute('SELECT data FROM orders WHERE uid=?',('legacy-order',)).fetchone()[0]
            self.assertEqual(json.loads(raw_order),self.legacy)
            stored=c.execute('SELECT password_hash FROM app_users WHERE username=?',('primary',)).fetchone()[0]
            self.assertNotIn('primary-password-test',stored)
    def test_06_fixed_inspector_and_signatures(self):
        settings={'formConfigs':{'01':{'fields':{'inspector':{'mode':'fixed','text':'علي الشهري'},'inspector#2':{'mode':'fixed','text':'علي الشهري'}}}}}
        user=self.member.request('/api/auth/status')[1]['user']
        effective=accounts.settings_for(user,settings)
        self.assertTrue(all(r['text']=='فيصل العمري' for r in effective['formConfigs']['01']['fields'].values()))
        self.assertEqual(settings['formConfigs']['01']['fields']['inspector']['text'],'علي الشهري')
        assets={'signature-ali':{},'signature':{},'signature-faisal':{},'stamp':{},'signature-dbl-saad':{}}
        self.assertEqual(set(accounts.assets_for(user,assets,settings)),{'signature-faisal','stamp','signature-dbl-saad'})
    def test_07_legacy_snapshot_restores_to_empty_site(self):
        raw=self.admin.request('/api/accounts/rollback')[1]
        with tempfile.TemporaryDirectory() as tmp, patch.object(server,'DATA',Path(tmp)/'data'), patch.object(server,'TEMPLATES',Path(tmp)/'templates'):
            result=server.restore_migration({'base64':base64.b64encode(raw).decode()})
            self.assertEqual(result['orders'],1)
            self.assertEqual(server.state()[0],[self.legacy])
            self.assertEqual((Path(tmp)/'templates'/'LV.pdf').read_bytes(),self.template_raw)
            self.assertEqual(server.signing_assets()['signature-ali']['raw'],self.ali_raw)

    def test_99_disable_reset_logout_and_session_revoke(self):
        self.assertEqual(self.admin.request('/api/accounts',{'action':'enabled','id':self.member_id,'enabled':False})[0],200)
        self.assertEqual(self.member.request('/api/state')[0],401)
        self.assertEqual(self.member.request('/api/auth/login',{'username':'faisal','password':'faisal-password-test'})[0],403)
        self.admin.request('/api/accounts',{'action':'enabled','id':self.member_id,'enabled':True})
        self.assertEqual(self.member.request('/api/auth/login',{'username':'faisal','password':'faisal-password-test'})[0],200)
        self.assertEqual(self.admin.request('/api/accounts',{'action':'password','id':self.member_id,'password':'faisal-password-new'})[0],200)
        self.assertEqual(self.member.request('/api/state')[0],401)
        self.assertEqual(self.member.request('/api/auth/login',{'username':'faisal','password':'faisal-password-new'})[0],200)
        self.assertEqual(self.member.request('/api/auth/password',{'currentPassword':'wrong','password':'member-own-password'})[0],403)
        self.assertEqual(self.member.request('/api/auth/password',{'currentPassword':'faisal-password-new','password':'member-own-password'})[0],200)
        self.assertEqual(self.member.request('/api/state')[0],401)
        self.assertEqual(self.member.request('/api/auth/login',{'username':'faisal','password':'member-own-password'})[0],200)
        self.assertEqual(self.member.request('/api/auth/logout',{})[0],200)
        self.assertEqual(self.member.request('/api/state')[0],401)
