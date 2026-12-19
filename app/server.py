"""Small, self-contained HTTP application. Run: python -m app.server."""
import base64
import csv
import hmac
import io
import itertools
import json
import os
import re
import threading
import time
import traceback
import uuid
import zipfile
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .schema import DEFAULTS, FORMS, WORKS, QUESTIONS, LV_QUESTIONS, PATTERNS, new_order, missing, selected_forms, lv_checks
from .pdf_engine import generate, TEMPLATES, template_path, describe_form, form_image, example_order
from .storage import open_db
from .form_settings import visibility, form_config, check_override, DEFAULT_VISIBILITY, custom_inputs
from .form_editor import validate_config
from .signing import KINDS, inspect_asset, signing_config, validate_signing_config, signature_asset_kind, same_owner
from .consultants import CONSULTANTS
from . import workflow, accounts
from .checklists import CHECK_COUNTS, checklist_catalog
from .overhead import NOTES as OVERHEAD_NOTES
from .checklist_text import fill_template_labels

ROOT=Path(__file__).parent
DATA=Path(os.getenv('DATA_DIR',str(ROOT.parent/'.data')));DATA.mkdir(parents=True,exist_ok=True)
STATIC=ROOT/'static';JOBS={};JOBS_LOCK=threading.Lock();PDF_LOCK=threading.Lock()
TEMPLATE_CODES=set(FORMS)|{'04','06','11','12','17','23','28','OH-13','OH-14'}
TEMPLATE_CODES={c for c in TEMPLATE_CODES if not c.startswith('06-')}

def migration_archive():
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('orders-backup.json',json.dumps(backup_data(),ensure_ascii=False))
        for kind,asset in signing_assets().items():
            suffix='png' if asset['metadata']['mime']=='image/png' else 'jpg'
            z.writestr('signing/'+kind+'.'+suffix,asset['raw'])
        for code in sorted(TEMPLATE_CODES):
            p=TEMPLATES/(code+'.pdf')
            if p.is_file():z.write(p,'templates/'+p.name)
            else:
                with db() as c:row=c.execute('SELECT pdf FROM templates WHERE code=?',(code,)).fetchone()
                if row:z.writestr('templates/'+p.name,bytes(row[0]))
    return buf.getvalue()

def restore_migration(body,user=None):
    raw=base64.b64decode(body.get('base64',''),validate=True)
    if len(raw)>30_000_000:raise ValueError('حجم حزمة النقل أكبر من 30 ميغابايت')
    import fitz
    payloads={};backup=None;asset_payloads={}
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if len(z.infolist())>300:raise ValueError('عدد ملفات الحزمة أكبر من المسموح')
        total=0
        for info in z.infolist():
            name=Path(info.filename).name
            if info.is_dir():continue
            if name=='orders-backup.json':
                if info.file_size>4_000_000:raise ValueError('نسخة البيانات أكبر من المسموح')
                backup=json.loads(z.read(info));continue
            if info.filename in {f'signing/{kind}.{suffix}' for kind in KINDS for suffix in ['png','jpg']}:
                if info.file_size>6_000_000:raise ValueError('صورة التوقيع أو الختم أكبر من المسموح')
                kind=name.rsplit('.',1)[0];raw_asset=z.read(info)
                asset_payloads[kind]=(raw_asset,inspect_asset(raw_asset,kind));continue
            code=name.removesuffix('.pdf')
            if code not in TEMPLATE_CODES or not name.endswith('.pdf'):continue
            total+=info.file_size
            if total>40_000_000 or info.file_size>4_000_000:raise ValueError('حجم النماذج أكبر من المسموح')
            pdf=z.read(info)
            with fitz.open(stream=pdf,filetype='pdf') as doc:
                if len(doc)!=1:raise ValueError('كل نموذج يجب أن يكون صفحة واحدة: '+name)
                rect=doc[0].rect
                expected=(792,612) if code in ['25','04'] else (842,595) if code=='LV' else (612,792)
                if doc[0].rotation or abs(rect.width-expected[0])>2 or abs(rect.height-expected[1])>2:
                    raise ValueError('مقاس أو اتجاه النموذج غير مطابق للنسخة المعتمدة: '+name)
            payloads[code]=pdf
    if not payloads:raise ValueError('لم نجد النماذج داخل الحزمة. استخدم زر نقل الموقع من نسختك المحلية.')
    existing,_=state()
    if backup and existing:raise ValueError('الموقع يحتوي أوامر بالفعل؛ لن نستبدلها بحزمة نقل قديمة. استخدم استيراد نسخة البيانات عند الحاجة.')
    if backup:
        for o in backup.get('orders',[]):validate(o)
        if isinstance(backup.get('settings'),dict):validate_settings(backup['settings'])
        workflow.validate_backup(backup.get('progress',{}),backup.get('orders',[]))
    with PDF_LOCK:
        # Restore ownership and data together: a rejected owner map changes nothing.
        with db() as c:
            if backup:accounts.claim(c,user,backup.get('orders',[]),backup.get('owners'))
            for code,pdf in payloads.items():c.execute('INSERT INTO templates(code,pdf) VALUES(?,?) ON CONFLICT(code) DO UPDATE SET pdf=excluded.pdf',(code,pdf))
            for kind,(raw_asset,metadata) in asset_payloads.items():
                c.execute('INSERT INTO signing_assets(kind,data,metadata) VALUES(?,?,?) ON CONFLICT(kind) DO UPDATE SET data=excluded.data,metadata=excluded.metadata',(kind,raw_asset,json.dumps(metadata)))
            if backup:
                put_orders(backup.get('orders',[]),c)
                for uid,record in backup.get('progress',{}).items():c.execute('INSERT INTO order_progress(uid,data) VALUES(?,?) ON CONFLICT(uid) DO UPDATE SET data=excluded.data',(uid,json.dumps(record)))
                if isinstance(backup.get('settings'),dict):c.execute('INSERT INTO settings(id,data) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',(json.dumps(backup['settings'],ensure_ascii=False),))
        TEMPLATES.mkdir(parents=True,exist_ok=True)
        for code,pdf in payloads.items():
            dest=TEMPLATES/(code+'.pdf');temporary=dest.with_suffix('.pending');temporary.write_bytes(pdf);temporary.replace(dest)
    return {'templates':len(payloads),'orders':len(backup.get('orders',[])) if backup else 0}

def db():
    return open_db(DATA)

def signing_assets():
    with db() as c:rows=c.execute('SELECT kind,data,metadata FROM signing_assets').fetchall()
    return {kind:{'raw':bytes(raw),'metadata':json.loads(metadata)} for kind,raw,metadata in rows}

def signing_status():
    settings=get_settings()
    with db() as c:assets={kind:json.loads(metadata) for kind,metadata in c.execute('SELECT kind,metadata FROM signing_assets')}
    return {'config':signing_config(settings),'assets':{kind:assets.get(kind) for kind in sorted(KINDS)},
            'consultants':[dict(c,assetKind=signature_asset_kind(c['name'],assets,settings)) for c in CONSULTANTS]}

def store_signing_asset(kind,raw):
    metadata=inspect_asset(raw,kind)
    with db() as c:c.execute('INSERT INTO signing_assets(kind,data,metadata) VALUES(?,?,?) ON CONFLICT(kind) DO UPDATE SET data=excluded.data,metadata=excluded.metadata',(kind,raw,json.dumps(metadata)))
    return metadata

def delete_signing_asset(kind):
    if kind not in KINDS:raise ValueError('صورة غير معروفة')
    with db() as c:
        # Deleting a consultant also removes their old upload, so it cannot reappear.
        owner=signing_config(get_settings(c))['owner']
        legacy=any(profile['signatureKind']==kind and same_owner(profile['name'],owner) for profile in CONSULTANTS)
        c.execute('DELETE FROM signing_assets WHERE kind=? OR kind=?',(kind,'signature' if legacy else kind))

def save_signing_config(config):
    clean=validate_signing_config(config)
    with db() as c:
        c.execute('INSERT INTO settings(id,data) VALUES(1,?) ON CONFLICT(id) DO NOTHING',(json.dumps(DEFAULTS,ensure_ascii=False),))
        row=c.execute('SELECT data FROM settings WHERE id=1'+(' FOR UPDATE' if c.postgres else '')).fetchone()
        settings=json.loads(row[0]);settings['signing']=clean
        c.execute('UPDATE settings SET data=? WHERE id=1',(json.dumps(settings,ensure_ascii=False),))
    return settings

def state(user=None):
    with db() as c:
        rows=[json.loads(r[0]) for r in c.execute('SELECT data FROM orders WHERE uid IN (SELECT order_uid FROM order_owners WHERE user_id=?) ORDER BY updated_at DESC, uid DESC',(user['id'],))] if user and user['role']!='admin' else [json.loads(r[0]) for r in c.execute('SELECT data FROM orders ORDER BY updated_at DESC, uid DESC')]
        settings=c.execute('SELECT data FROM settings WHERE id=1').fetchone()
    return rows,accounts.settings_for(user,json.loads(settings[0]) if settings else DEFAULTS)

def backup_data(user=None):
    orders,settings=state(user)
    with db() as c:
        progress=workflow.context(c)[0]
        result={'orders':orders,'settings':settings,'progress':{o['uid']:progress[o['uid']] for o in orders if o['uid'] in progress}}
        mapping=accounts.owners(c,orders)
        if mapping:result['owners']=mapping
    return result


def get_settings(connection=None):
    if connection is None:
        with db() as c:return get_settings(c)
    row=connection.execute('SELECT data FROM settings WHERE id=1').fetchone()
    return json.loads(row[0]) if row else DEFAULTS

def validate(o):
    if not isinstance(o,dict):raise ValueError('بيانات الأمر غير صالحة')
    if 'archived' in o and not isinstance(o['archived'],bool):raise ValueError('حالة الأرشفة غير صالحة')
    if o.get('id') and not re.fullmatch(r'\d{9}',str(o['id'])):raise ValueError('رقم أمر العمل يجب أن يتكون من 9 أرقام')
    for k in ['date']:
        if o.get(k):date.fromisoformat(o[k])
    if any(w not in WORKS for w in o.get('works',[])):raise ValueError('نوع العمل غير معروف')
    if len(o.get('meters',[]))>100:raise ValueError('الحد 100 عداد لكل أمر')
    for value in [o.get('voltage','')]+[m.get('voltage','') for m in o.get('meters',[])]:
        if str(value or '') not in ['','230','400']:raise ValueError('جهد المنخفض يجب أن يكون 230 أو 400 فولت')
    for vals in o.get('assessments',{}).values():
        if not isinstance(vals,list) or any(x not in ['',None,'نعم','لا','لا ينطبق'] for x in vals):raise ValueError('تقييم غير صالح')
    overrides=o.get('checkOverrides',{})
    if not isinstance(overrides,dict) or len(overrides)>250:raise ValueError('تعديلات بنود الفحص غير صالحة')
    for key,value in overrides.items():
        if not isinstance(key,str) or len(key)>80:raise ValueError('معرّف بند الفحص غير صالح')
        tag,_,number=key.rpartition('.')
        if tag not in CHECK_COUNTS or not number.isdigit() or str(int(number))!=number or not 1<=int(number)<=CHECK_COUNTS[tag] or value not in ['','نعم','لا','لا ينطبق']:raise ValueError('تعديل بند فحص غير صالح')
    overhead=o.get('overheadNotes',{})
    if not isinstance(overhead,dict) or set(overhead)-set(OVERHEAD_NOTES) or any(not isinstance(value,str) or len(value)>500 for value in overhead.values()):raise ValueError('ملاحظات الأعمال الهوائية غير صالحة')
    edits=o.get('safetyEdits',[])
    if not isinstance(edits,list) or len(edits)>9 or any(not isinstance(key,str) or not re.fullmatch(r'safety\.[0-2]\.[0-2]',key) for key in edits):raise ValueError('تعديلات ملاحظات السلامة غير صالحة')
    rows=o.get('safetyRows')
    if rows is not None and (not isinstance(rows,list) or len(rows)>3 or any(not isinstance(row,list) or len(row)>3 or any(not isinstance(value,str) or len(value)>500 for value in row) for row in rows)):raise ValueError('ملاحظات السلامة تتكون من 3 صفوف، وكل خانة نص حتى 500 حرف')
    validate_custom_values(o.get('customFields',{}))
    if not re.fullmatch(r'[a-zA-Z0-9-]{1,80}',o.get('uid','')):raise ValueError('معرّف المسودة غير صالح')
    return o

def validate_custom_values(values):
    if not isinstance(values,dict) or any(c not in FORMS for c in values):raise ValueError('بيانات الخانات الإضافية غير صالحة')
    for fields in values.values():
        if not isinstance(fields,dict) or len(fields)>400:raise ValueError('عدد الخانات الإضافية أكبر من المسموح')
        for key,value in fields.items():
            if not re.fullmatch(r'custom-[a-zA-Z0-9-]{1,70}',key) or not isinstance(value,str) or len(value)>500:raise ValueError('قيمة الخانة الإضافية غير صالحة أو أطول من المسموح')

def save_form_config(code,config):
    if code not in FORMS:raise ValueError('نموذج غير معروف')
    specs=describe_form(code)['fields'] if config.get('fields') or config.get('checks') or config.get('images') else None
    clean=validate_config(code,config,specs)
    with db() as c:
        c.execute('INSERT INTO settings(id,data) VALUES(1,?) ON CONFLICT(id) DO NOTHING',(json.dumps(DEFAULTS,ensure_ascii=False),))
        row=c.execute('SELECT data FROM settings WHERE id=1'+(' FOR UPDATE' if c.postgres else '')).fetchone()
        settings=json.loads(row[0])
        settings.setdefault('formConfigs',{})[code]=clean
        c.execute('INSERT INTO settings(id,data) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',(json.dumps(settings,ensure_ascii=False),))
    return settings

def validate_settings(settings):
    if not isinstance(settings,dict):raise ValueError('الثوابت غير صالحة')
    configs=settings.get('formConfigs',{})
    if not isinstance(configs,dict) or any(c not in FORMS for c in configs):raise ValueError('إعدادات النماذج غير صالحة')
    for code,config in configs.items():validate_config(code,config)
    if 'signing' in settings:validate_signing_config(settings['signing'])
    return settings

def order_status(o,settings,progress=None,assets=None):
    # Expose defaults separately; the editor applies this order's explicit choices.
    fixed={};default_order=dict(o,checkOverrides={})
    for code in selected_forms(o,settings):
        config=form_config(settings,code)
        for key in config.get('checks',{}):
            value=check_override(config,key,default_order)
            if value is not None:fixed[key]=value
    questions=missing(o,settings)
    return {'questions':questions,'forms':selected_forms(o,settings),
            'lvChecks':lv_checks(o,settings),'fixedChecks':fixed,'customInputs':custom_inputs(o,settings),
            'workflow':workflow.status(o,settings,progress or {},assets or {},len(questions))}

def status_batch(items,settings,connection=None,user=None):
    if not items:return {}
    if connection is None:
        with db() as c:return status_batch(items,settings,c,user)
    progress,assets=workflow.context(connection);result={}
    policies=accounts.render_policies(connection,user,items)
    for order in items:
        policy=policies[order['uid']]
        effective=accounts.settings_for(policy,settings)
        allowed_assets=accounts.assets_for(policy,assets,effective)
        result[order['uid']]=order_status(order,effective,progress.get(order['uid']),allowed_assets)
    return result


def set_delivery(uid,stage,user=None):
    if stage not in ['delivered','exported']:raise ValueError('اختر مرحلة صحيحة')
    with db() as c:
        accounts.check_uid(c,user,uid)
        row=c.execute('SELECT data FROM orders WHERE uid=?'+(' FOR UPDATE' if c.postgres else ''),(uid,)).fetchone()
        if not row:raise ValueError('أمر العمل غير موجود')
        order=json.loads(row[0]);policy=accounts.render_user(c,user,order);settings=accounts.settings_for(policy,get_settings(c))
        c.execute('INSERT INTO order_progress(uid,data) VALUES(?,?) ON CONFLICT(uid) DO NOTHING',(uid,'{}'))
        record=json.loads(c.execute('SELECT data FROM order_progress WHERE uid=?'+(' FOR UPDATE' if c.postgres else ''),(uid,)).fetchone()[0])
        _,assets=workflow.context(c)
        assets=accounts.assets_for(policy,assets,settings)
        current=order_status(order,settings,record,assets)['workflow']
        if stage=='delivered' and current['stage'] not in ['exported','delivered']:raise ValueError('صدّر النسخة الحالية من الأمر قبل تسجيل التسليم')
        record['deliveredAt']=workflow.now() if stage=='delivered' else ''
        c.execute('UPDATE order_progress SET data=? WHERE uid=?',(json.dumps(record),uid))
        return order_status(order,settings,record,assets)

def put_orders(orders,connection=None):
    if len(orders)>500:raise ValueError('الحد 500 أمر في العملية الواحدة')
    for o in orders:validate(o)
    if connection is None:
        with db() as c:return put_orders(orders,c)
    if orders:connection.executemany('INSERT INTO orders(uid,data,updated_at) VALUES (?,?,?) ON CONFLICT(uid) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at',[(o['uid'],json.dumps(o,ensure_ascii=False),datetime.now().isoformat()) for o in orders])

def save_changes(body,user=None):
    """Save a batch and calculate its missing data in the same request."""
    if any(k in body for k in ['settings','owners']):accounts.require_admin(user)
    if 'settings' in body:validate_settings(body['settings'])
    items=body.get('orders',[])
    if 'progress' in body:workflow.validate_backup(body['progress'],items)
    with db() as c:
        accounts.claim(c,user,items,body.get('owners'))
        put_orders(items,c)
        if 'settings' in body:
            c.execute('INSERT INTO settings(id,data) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',(json.dumps(body['settings'],ensure_ascii=False),))
            settings=body['settings']
        else:settings=get_settings(c)
        for uid,record in body.get('progress',{}).items():c.execute('INSERT INTO order_progress(uid,data) VALUES(?,?) ON CONFLICT(uid) DO UPDATE SET data=excluded.data',(uid,json.dumps(record)))
        statuses=status_batch(items,settings,c,user)
    return {'saved':True,'statuses':statuses}

def import_table(body,user=None):
    # CSV and pasted tables have no workbook metadata. Assume Excel's 1900 system.
    excel_epoch=date(1899,12,30)
    settings=accounts.settings_for(user,get_settings());year=int(body.get('year',date.today().year))
    if body.get('filename','').lower().endswith('.xlsx'):
        from openpyxl import load_workbook
        data=base64.b64decode(body['base64'],validate=True)
        if len(data)>8_000_000:raise ValueError('حجم الملف أكبر من 8 ميغابايت')
        workbook=load_workbook(io.BytesIO(data),read_only=True,data_only=True)
        excel_epoch=workbook.epoch.date()
        sheet=workbook.active
        rows=list(itertools.islice(sheet.iter_rows(values_only=True,max_col=100),502))
        if len(rows)>501:raise ValueError('الحد 500 أمر في الاستيراد الواحد؛ قسّم الجدول إلى دفعتين')
    else:
        text=body.get('content','').lstrip('\ufeff');lines=[l for l in text.splitlines() if l.strip() and not re.match(r'^\s*\|?\s*-{2}',l)]
        if not lines:return []
        delimiter='\t' if '\t' in lines[0] else '|' if '|' in lines[0] else ','
        rows=list(csv.reader(lines,delimiter=delimiter))
        rows=[[v.strip() for v in r] for r in rows]
        if delimiter=='|':rows=[[v for i,v in enumerate(r) if not (not v and i in [0,len(r)-1])] for r in rows]
    if len(rows)<2:raise ValueError('أضف صف العناوين ثم بيانات الأوامر')
    aliases={'رقم أمر العمل':'id','رقم الأمر':'id','رقم الطلب':'id','order':'id','id':'id','التاريخ':'date','تاريخ التنفيذ':'date','date':'date','رمز العمل':'workCode','نوع العمل':'workCode','workCode':'workCode','رمز الاستشاري':'consultantCode','consultantCode':'consultantCode','المدينة':'city','city':'city','الحي':'site','الموقع':'site','site':'site','المقاول':'contractor','contractor':'contractor','ممثل الاستشاري':'inspector','المفتش':'inspector','inspector':'inspector','ممثل المقاول':'representative','representative':'representative','رقم المغذي':'feeder','feeder':'feeder','رقم التصريح':'permit','permit':'permit','وصف العمل':'description','description':'description','الجهد':'voltage','الجهد (فولت)':'voltage','جهد المنخفض':'voltage','voltage':'voltage'}
    for axis in ('X','Y'):
        for prefix in ('','إحداثيات الموقع ','إحداثيات ','احداثيات الموقع ','احداثيات ','coordinate'):
            for letter in (axis,axis.lower()):
                aliases[prefix+letter]='coordinate'+axis
    aliases.update({'خط الطول':'coordinateX','longitude':'coordinateX','Longitude':'coordinateX',
                    'خط العرض':'coordinateY','latitude':'coordinateY','Latitude':'coordinateY'})
    heads=[aliases.get(str(x or '').strip(),str(x or '').strip()) for x in rows[0]]
    if 'id' not in heads:raise ValueError('أضف عمود «رقم أمر العمل» في الصف الأول')
    result=[]
    for line,row in enumerate(rows[1:],2):
        if not any(x is not None and str(x).strip() for x in row):continue
        o=new_order(settings);o['uid']=uuid.uuid4().hex
        for key,value in zip(heads,row):
            if key not in aliases.values() or value is None:continue
            if key=='date':
                if isinstance(value,(date,datetime)):value=value.strftime('%Y-%m-%d')
                elif re.fullmatch(r'[1-9][0-9]{4}(?:\.[0-9]+)?',str(value).strip()):
                    # Five digits exclude standalone years. Ignore the time fraction.
                    days=int(str(value).split('.')[0])
                    value=(excel_epoch+timedelta(days=days)).isoformat()
                else:
                    value=str(value).strip();parsed=None
                    for fmt in ['%Y-%m-%d','%d/%m/%Y','%d-%m-%Y','%d/%m','%d-%m']:
                        try:
                            dt=datetime.strptime(value,fmt)
                            if '%Y' not in fmt:dt=dt.replace(year=year)
                            parsed=dt.strftime('%Y-%m-%d');break
                        except ValueError:pass
                    if not parsed:raise ValueError(f'تاريخ غير واضح في الصف {line}: {value}')
                    value=parsed
            elif isinstance(value,float) and value.is_integer():value=str(int(value))
            o[key]=str(value).strip()
        code=o.get('workCode')
        o['works']={'801':['meter'],'402':['meter','excavation'],'409':['excavation','joint'],'404':['excavation','termination','transformer','rmu','earthing']}.get(code,[])
        if o['works'] and not o.get('description'):o['description']=' + '.join(WORKS[w] for w in o['works'])
        if not o['works']:o['description']=''
        # A different contractor's representative is never inherited silently.
        if o['contractor']!=settings.get('contractor',DEFAULTS['contractor']) and 'representative' not in heads:o['representative']=''
        validate(o);result.append(o)
    return result

def start_export(orders,format_,user=None):
    if not orders or len(orders)>100:raise ValueError('اختر من أمر واحد إلى 100 أمر')
    for o in orders:
        validate(o)
        if not o.get('id'):raise ValueError('رقم الأمر مطلوب قبل التصدير')
    with db() as c:
        accounts.check_orders(c,user,orders)
        policies=accounts.render_policies(c,user,orders)
    from copy import deepcopy
    orders=deepcopy(orders);started_at=workflow.now()
    settings=get_settings();assets=signing_assets();contexts={}
    for order in orders:
        effective=accounts.settings_for(policies[order['uid']],settings)
        contexts[order['uid']]=(effective,accounts.assets_for(policies[order['uid']],assets,effective))
    key=uuid.uuid4().hex
    with JOBS_LOCK:
        # Keep recent jobs only; downloads are private to this running instance.
        for k in list(JOBS):
            if time.time()-JOBS[k]['created']>3600:JOBS.pop(k)
        JOBS[key]={'state':'working','done':0,'total':len(orders),'created':time.time(),'actorId':user['id'] if user else None}
    def run():
        try:
            blobs=[]
            with PDF_LOCK:
                for o in orders:
                    effective,allowed_assets=contexts[o['uid']]
                    blobs.append((o['id'],generate(o,settings=effective,assets=allowed_assets)))
                    with JOBS_LOCK:JOBS[key]['done']+=1
            if len(blobs)==1 and format_=='pdf':raw=blobs[0][1];name=blobs[0][0]+'.pdf';mime='application/pdf'
            else:
                buf=io.BytesIO()
                with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:
                    for index,(oid,blob) in enumerate(blobs,1):z.writestr(f'{index:02d}-{oid}.pdf',blob)
                raw=buf.getvalue();name='work-orders.zip';mime='application/zip'
            with db() as c:
                for order in orders:
                    effective,allowed_assets=contexts[order['uid']]
                    workflow.record_exports(c,[order],effective,allowed_assets,started_at)
            with JOBS_LOCK:JOBS[key].update(state='done',raw=raw,filename=name,mime=mime)
        except Exception:
            traceback.print_exc()
            with JOBS_LOCK:JOBS[key].update(state='error',message='تعذر تجهيز PDF. راجع البيانات وحاول مرة أخرى.')
    threading.Thread(target=run,daemon=True).start()
    return key

class Handler(BaseHTTPRequestHandler):
    def reply(self,status,data,mime='application/json; charset=utf-8',extra=None):
        if not isinstance(data,bytes):data=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('X-Frame-Options','SAMEORIGIN')
        for key,value in (extra or {}).items():self.send_header(key,value)
        self.end_headers();self.wfile.write(data)
    def authorized(self):
        with db() as c:
            self.user=accounts.resolve(c,self.headers)
            enabled=accounts.active(c)
        if self.user or not enabled:return True
        if urlparse(self.path).path.startswith('/api/'):
            self.reply(401,{'error':'تسجيل الدخول مطلوب'})
        else:self.reply(303,b'',extra={'Location':'/login'})
        return False
    def session_reply(self,result):
        token,csrf,user=result
        secure='; Secure' if self.headers.get('X-Forwarded-Proto')=='https' or os.getenv('RENDER') else ''
        self.reply(200,{'user':user,'csrf':csrf},extra={'Set-Cookie':f'{accounts.COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={accounts.SESSION_SECONDS}'+secure})
    def auth_post(self,path,body):
        if path=='/api/auth/login':
            with db() as c:result=accounts.login(c,body.get('username'),body.get('password',''),self.client_address[0])
            self.session_reply(result);return True
        if path=='/api/auth/setup':
            accounts.check_setup_key(body,self.client_address[0])
            # Build a complete legacy-compatible recovery archive before activation.
            with db() as c:
                if c.execute('SELECT id FROM app_users LIMIT 1').fetchone():raise accounts.AccessDenied('تم تفعيل الحساب الرئيسي بالفعل')
            snapshot=migration_archive()
            if len(snapshot)>30_000_000:raise ValueError('نسخة الرجوع أكبر من حد حزمة النقل؛ لم يتم تفعيل الحسابات')
            with db() as c:result=accounts.setup(c,body,snapshot,self.client_address[0])
            self.session_reply(result);return True
        return False
    def do_GET(self):
        if urlparse(self.path).path=='/health':
            self.reply(200,{'status':'ok','version':os.getenv('RENDER_GIT_COMMIT','local')[:12]});return
        url=urlparse(self.path);path=unquote(url.path)
        if path in ['/login','/login.js','/login.css']:
            file=STATIC/('login.html' if path=='/login' else path.lstrip('/'))
            mime='text/html; charset=utf-8' if path=='/login' else 'text/javascript; charset=utf-8' if path.endswith('.js') else 'text/css; charset=utf-8'
            self.reply(200,file.read_bytes(),mime);return
        if path=='/api/auth/status':
            with db() as c:
                user=accounts.resolve(c,self.headers);enabled=accounts.active(c);configured=bool(c.execute('SELECT id FROM app_users LIMIT 1').fetchone())
            self.reply(200,{'enabled':enabled,'configured':configured,'user':{k:v for k,v in user.items() if k not in ['csrf','sessionHash']} if user else None,'csrf':user['csrf'] if user else None});return
        if not self.authorized():return
        try:
            if path=='/api/state':
                orders,settings=state(self.user)
                with db() as c:owners=accounts.owners(c,orders)
                self.reply(200,{'orders':orders,'settings':settings,'owners':owners,'statuses':status_batch(orders,settings,user=self.user)});return
            if path=='/api/backup':self.reply(200,backup_data(self.user));return
            if path=='/api/schema':
                with PDF_LOCK:catalog=fill_template_labels(checklist_catalog(QUESTIONS))
                self.reply(200,{'forms':FORMS,'works':WORKS,'questions':QUESTIONS,'lvQuestions':LV_QUESTIONS,'defaults':DEFAULTS,'patterns':PATTERNS,'consultants':[c for c in CONSULTANTS if not self.user or self.user['role']=='admin' or c['name']==self.user['consultant']],'checklists':catalog,'overheadNotes':[{"key":key,"label":value[0]} for key,value in OVERHEAD_NOTES.items()]});return
            if path=='/api/new':
                settings=accounts.settings_for(self.user,get_settings());o=new_order(settings);o['uid']=uuid.uuid4().hex;self.reply(200,o);return
            if path in ['/api/signing','/api/signing/image','/api/forms','/api/forms/editor','/api/migration','/api/accounts','/api/accounts/rollback']:accounts.require_admin(self.user)
            if path=='/api/accounts':
                with db() as c:result=accounts.users(c)
                self.reply(200,{'users':result});return
            if path=='/api/accounts/rollback':
                with db() as c:row=c.execute('SELECT data FROM account_backups WHERE id=1').fetchone()
                if not row:raise ValueError('لم تنشأ نسخة ما قبل الحسابات بعد')
                self.reply(200,bytes(row[0]),'application/zip',{'Content-Disposition':'attachment; filename=before-accounts-private.zip'});return
            if path=='/api/signing':self.reply(200,signing_status());return
            if path=='/api/signing/image':
                kind=parse_qs(url.query).get('kind',[''])[0]
                if kind not in KINDS:raise ValueError('صورة غير معروفة')
                asset=signing_assets().get(kind)
                if not asset:self.reply(404,{'error':'لم ترفع الصورة بعد'});return
                self.reply(200,asset['raw'],asset['metadata']['mime']);return
            if path=='/api/template-status':
                with db() as c:stored={r[0] for r in c.execute('SELECT code FROM templates')}
                available={c for c in TEMPLATE_CODES if (TEMPLATES/(c+'.pdf')).is_file()}|stored
                self.reply(200,{'available':sorted(available),'missing':[c for c in ['01','inspection','22','03','02','26','24','25','16','LV'] if c not in available]});return
            if path=='/api/forms':
                settings=get_settings()
                self.reply(200,{'forms':[{'code':c,'name':name,'visibility':visibility(settings,c),'defaultVisibility':DEFAULT_VISIBILITY[c],'config':form_config(settings,c)} for c,name in FORMS.items()]});return
            if path=='/api/forms/editor':
                code=parse_qs(url.query).get('code',[''])[0]
                if code not in FORMS:raise ValueError('نموذج غير معروف')
                settings=get_settings()
                with PDF_LOCK:metadata=describe_form(code,settings)
                self.reply(200,dict(metadata,code=code,visibility=visibility(settings,code),defaultVisibility=DEFAULT_VISIBILITY[code],config=form_config(settings,code)));return
            if path=='/api/migration':
                self.reply(200,migration_archive(),'application/zip',{'Content-Disposition':'attachment; filename="namothaj-transfer-private.zip"'});return
            if path=='/api/template':
                code=parse_qs(url.query).get('code',[''])[0];code='06' if code.startswith('06-') else code
                if code not in set(FORMS)|{'06'}:raise ValueError('نموذج غير معروف')
                self.reply(200,template_path(code).read_bytes(),'application/pdf');return
            if path.startswith('/api/jobs/'):
                key=path.rsplit('/',1)[1]
                with JOBS_LOCK:j=JOBS.get(key,{}).copy()
                if self.user and self.user['role']!='admin' and j.get('actorId')!=self.user['id']:raise accounts.AccessDenied('المهمة غير متاحة لهذا الحساب')
                if not j:self.reply(404,{'error':'المهمة غير موجودة'});return
                self.reply(200,{k:v for k,v in j.items() if k not in ['raw','actorId']});return
            if path.startswith('/api/download/'):
                with JOBS_LOCK:j=JOBS.get(path.rsplit('/',1)[1],{}).copy()
                if self.user and self.user['role']!='admin' and j.get('actorId')!=self.user['id']:raise accounts.AccessDenied('الملف غير متاح لهذا الحساب')
                if j.get('state')!='done':self.reply(404,{'error':'الملف غير جاهز'});return
                self.reply(200,j['raw'],j['mime'],{'Content-Disposition':f'attachment; filename="{j["filename"]}"'});return
            if path=='/api/import-template':
                sample='رقم أمر العمل,رمز الاستشاري,رمز العمل,المدينة,الحي,المقاول,تاريخ التنفيذ,ممثل المقاول,رقم المغذي,الجهد,إحداثيات الموقع X,إحداثيات الموقع Y\n264000001,912,801,أبها,المروج,أفق البنية,2026-10-21,صدام محمد,000609,230,42.5053,18.2164\n'
                self.reply(200,b'\xef\xbb\xbf'+sample.encode(),'text/csv; charset=utf-8',{'Content-Disposition':'attachment; filename="orders-template.csv"'});return
            file=STATIC/('index.html' if path=='/' else path.lstrip('/'))
            if STATIC.resolve() not in file.resolve().parents or not file.is_file():self.reply(404,{'error':'غير موجود'});return
            mime={'.html':'text/html; charset=utf-8','.css':'text/css; charset=utf-8','.js':'text/javascript; charset=utf-8'}.get(file.suffix,'application/octet-stream')
            self.reply(200,file.read_bytes(),mime)
        except accounts.AccessDenied as e:self.reply(403,{'error':str(e)})
        except (ValueError,FileNotFoundError) as e:self.reply(400,{'error':str(e)})
        except Exception:
            traceback.print_exc();self.reply(500,{'error':'تعذر تحميل البيانات. حاول مرة أخرى بعد قليل.'})
    def do_POST(self):
        origin=self.headers.get('Origin')
        if origin and urlparse(origin).netloc!=self.headers.get('Host'):self.reply(403,{'error':'مصدر الطلب غير مسموح'});return
        try:
            if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json':self.reply(415,{'error':'نوع الطلب غير مدعوم'});return
            length=int(self.headers.get('Content-Length',0))
            if length>42_000_000:self.reply(413,{'error':'الحد الأقصى للطلب 42 ميغابايت'});return
            body=json.loads(self.rfile.read(length) or '{}');path=urlparse(self.path).path
            if not isinstance(body,dict):raise ValueError('بيانات الطلب غير صالحة')
            if self.auth_post(path,body):return
            if not self.authorized():return
            if self.user and not hmac.compare_digest(self.headers.get('X-CSRF-Token',''),self.user['csrf']):raise accounts.AccessDenied('حدّث الصفحة وأعد المحاولة')
            if path=='/api/auth/logout':
                if self.user:
                    with db() as c:c.execute('DELETE FROM app_sessions WHERE token_hash=?',(self.user['sessionHash'],))
                self.reply(200,{'ok':True},extra={'Set-Cookie':accounts.COOKIE+'=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0'});return
            if path=='/api/auth/password':
                if not self.user:raise accounts.AccessDenied('تسجيل الدخول مطلوب')
                accounts.throttle(('password',self.user['id']))
                with db() as c:
                    row=c.execute('SELECT password_hash FROM app_users WHERE id=?',(self.user['id'],)).fetchone()
                    if not accounts.verify(body.get('currentPassword',''),row[0]):raise accounts.AccessDenied('كلمة المرور الحالية غير صحيحة')
                    c.execute('UPDATE app_users SET password_hash=? WHERE id=?',(accounts.password_hash(body.get('password')),self.user['id']))
                    c.execute('DELETE FROM app_sessions WHERE user_id=?',(self.user['id'],))
                self.reply(200,{'ok':True});return
            if path=='/api/accounts':
                with db() as c:result=accounts.manage(c,self.user,body)
                self.reply(200,{'users':result});return
            if path.startswith('/api/signing/') or path.startswith('/api/forms/') or path=='/api/migration':accounts.require_admin(self.user)
            if path in ['/api/save','/api/missing','/api/missing-batch','/api/export','/api/preview']:
                items=body.get('orders',[]) if 'orders' in body else [body['order']] if 'order' in body else []
                if not isinstance(items,list) or len(items)>500:raise ValueError('الحد 500 أمر في العملية الواحدة')
                for order in items:validate(order)
                with db() as c:accounts.check_orders(c,self.user,items)

            if path=='/api/signing/upload':
                with PDF_LOCK:store_signing_asset(body['kind'],base64.b64decode(body['base64'],validate=True))
                self.reply(200,signing_status());return
            if path=='/api/signing/config':
                settings=save_signing_config(body['config']);self.reply(200,{'settings':settings,'status':signing_status()});return
            if path=='/api/signing/delete':
                with PDF_LOCK:delete_signing_asset(body.get('kind'))
                self.reply(200,signing_status());return
            if path=='/api/forms/save':
                with PDF_LOCK:settings=save_form_config(body['code'],body['config'])
                self.reply(200,{'saved':True,'settings':settings});return
            if path=='/api/forms/preview':
                code=body['code']
                if code not in FORMS:raise ValueError('نموذج غير معروف')
                settings=get_settings();config=body.get('config',form_config(settings,code))
                if body.get('order') is not None:validate(body['order'])
                with PDF_LOCK:
                    metadata=describe_form(code)
                    validate_config(code,config,metadata['fields'])
                    order=body.get('order') or example_order(settings)
                    if body.get('previewValues'):
                        validate_custom_values({code:body['previewValues']})
                        order.setdefault('customFields',{}).setdefault(code,{}).update(body['previewValues'])
                    raw=form_image(code,config,order,settings,signing_assets())
                self.reply(200,raw,'image/png');return
            if path=='/api/migration':self.reply(200,restore_migration(body,self.user));return
            if path=='/api/save':self.reply(200,save_changes(body,self.user));return
            if path=='/api/delete':
                with db() as c:
                    accounts.check_uid(c,self.user,body['uid'])
                    c.execute('DELETE FROM order_owners WHERE order_uid=?',(body['uid'],))
                    c.execute('DELETE FROM orders WHERE uid=?',(body['uid'],))
                    c.execute('DELETE FROM order_progress WHERE uid=?',(body['uid'],))
                self.reply(200,{'deleted':True});return
            if path=='/api/progress':self.reply(200,set_delivery(body['uid'],body['stage'],self.user));return
            if path=='/api/import':
                orders=import_table(body,self.user)
                with db() as c:
                    accounts.claim(c,self.user,orders);put_orders(orders,c)
                self.reply(200,{'orders':orders});return
            if path=='/api/missing':
                settings=get_settings();self.reply(200,status_batch([body['order']],settings,user=self.user)[body['order']['uid']]);return
            if path=='/api/missing-batch':
                items=body.get('orders',[])
                if not isinstance(items,list) or len(items)>500:raise ValueError('الحد 500 أمر في العملية الواحدة')
                settings=get_settings();self.reply(200,{'statuses':status_batch(items,settings,user=self.user)});return
            if path=='/api/export':self.reply(202,{'job':start_export(body['orders'],body.get('format','zip'),self.user)});return
            if path=='/api/preview':
                o=body['order'];validate(o);form=body.get('form')
                with db() as c:policy=accounts.render_user(c,self.user,o)
                settings=accounts.settings_for(policy,get_settings())
                if form and form not in selected_forms(o,settings):raise ValueError('هذا النموذج ليس ضمن أعمال الأمر')
                with PDF_LOCK:raw=generate(o,form,settings,accounts.assets_for(policy,signing_assets(),settings))
                self.reply(200,raw,'application/pdf');return
            self.reply(404,{'error':'غير موجود'})
        except accounts.AccessDenied as e:self.reply(403,{'error':str(e)})
        except (ValueError,TypeError,KeyError,IndexError) as e:self.reply(400,{'error':str(e)})
        except Exception:
            traceback.print_exc();self.reply(500,{'error':'تعذر إتمام الطلب. تحقق من البيانات وحاول مرة أخرى.'})

def main():
    host=os.getenv('HOST','127.0.0.1');port=int(os.getenv('PORT','8080'))
    if os.getenv('RENDER') and not os.getenv('APP_PASSWORD'):raise RuntimeError('Set APP_PASSWORD before publishing this website.')
    if os.getenv('RENDER') and not os.getenv('DATABASE_URL'):raise RuntimeError('Set DATABASE_URL for durable data before publishing on Render Free.')
    print(f'Forms app: http://{host}:{port}',flush=True)
    ThreadingHTTPServer((host,port),Handler).serve_forever()

if __name__=='__main__':main()
