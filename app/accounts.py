"""Persistent users, sessions and ownership, additive to the legacy data tables."""
from copy import deepcopy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from http.cookies import SimpleCookie

from .consultants import CONSULTANTS
from .signing import DBL_SIGNATURE

COOKIE='namothaj_session'
SESSION_SECONDS=12*60*60
_LOCK=threading.Lock()
_ATTEMPTS={}

class AccessDenied(Exception):pass


def initialize(c):
    c.execute('CREATE TABLE IF NOT EXISTS app_users (id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL, consultant TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1)')
    c.execute('CREATE TABLE IF NOT EXISTS app_sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, csrf TEXT NOT NULL, expires BIGINT NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS order_owners (order_uid TEXT PRIMARY KEY, user_id TEXT NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS account_backups (id INTEGER PRIMARY KEY, data BYTEA NOT NULL, created TEXT NOT NULL)')
    # Adopt only ownerless orders created while temporarily running the legacy version.
    admin=c.execute("SELECT id FROM app_users WHERE role='admin' LIMIT 1").fetchone()
    if admin:c.execute('INSERT INTO order_owners(order_uid,user_id) SELECT uid,? FROM orders WHERE 1=1 ON CONFLICT(order_uid) DO NOTHING',(admin[0],))


def public(row):
    return dict(zip(['id','username','role','consultant','enabled'],row))


def users(c):
    return [public(r) for r in c.execute('SELECT id,username,role,consultant,enabled FROM app_users ORDER BY role,username')]


def active(c):
    return bool(os.getenv('APP_PASSWORD') or os.getenv('ACCOUNT_SETUP_KEY') or os.getenv('ACCOUNTS_ENABLED')=='1' or c.execute('SELECT id FROM app_users LIMIT 1').fetchone())


def password_hash(password):
    if not isinstance(password,str) or not 10<=len(password)<=128:raise ValueError('كلمة المرور من 10 إلى 128 حرفًا')
    salt=secrets.token_bytes(16)
    digest=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,600000)
    return 'pbkdf2_sha256$600000$'+salt.hex()+'$'+digest.hex()


def verify(password,encoded):
    try:
        _,rounds,salt,digest=encoded.split('$')
        value=hashlib.pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),int(rounds)).hex()
        return hmac.compare_digest(value,digest)
    except (ValueError,TypeError,AttributeError):return False


def username(value):
    if not isinstance(value,str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{3,40}',value):raise ValueError('اسم المستخدم من 3 إلى 40 حرفًا إنجليزيًا أو رقمًا أو . أو _ أو -')
    return value.lower()


def throttle(key):
    now=time.time()
    with _LOCK:
        for old in list(_ATTEMPTS):
            if now-_ATTEMPTS[old][0]>900:del _ATTEMPTS[old]
        first,count=_ATTEMPTS.get(key,(now,0))
        if count>=10:raise AccessDenied('محاولات كثيرة؛ حاول بعد 15 دقيقة')
        _ATTEMPTS[key]=(first,count+1)


def login(c,name,password,remote):
    throttle(('login',remote));name=username(name)
    row=c.execute('SELECT id,username,role,consultant,enabled,password_hash FROM app_users WHERE username=?',(name,)).fetchone()
    # Match the password work even for unknown accounts.
    stored=row[5] if row else 'pbkdf2_sha256$600000$'+'00'*16+'$'+'00'*32
    valid=verify(password,stored)
    if not row or not valid or not row[4]:raise AccessDenied('اسم المستخدم أو كلمة المرور غير صحيحة')
    return session(c,public(row[:5]))


def session(c,user):
    token=secrets.token_urlsafe(32);csrf=secrets.token_urlsafe(32);now=int(time.time())
    c.execute('DELETE FROM app_sessions WHERE expires<?',(now,))
    c.execute('INSERT INTO app_sessions(token_hash,user_id,csrf,expires) VALUES(?,?,?,?)',(hashlib.sha256(token.encode()).hexdigest(),user['id'],csrf,now+SESSION_SECONDS))
    return token,csrf,user


def resolve(c,headers):
    try:
        cookies=SimpleCookie();cookies.load(headers.get('Cookie',''));token=cookies[COOKIE].value
    except (KeyError,ValueError):return None
    digest=hashlib.sha256(token.encode()).hexdigest()
    row=c.execute('SELECT u.id,u.username,u.role,u.consultant,u.enabled,s.csrf FROM app_sessions s JOIN app_users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>? AND u.enabled=1',(digest,int(time.time()))).fetchone()
    if not row:return None
    user=public(row[:5]);user['csrf']=row[5];user['sessionHash']=digest;return user


def check_setup_key(body,remote):
    throttle(('setup',remote))
    secret=os.getenv('APP_PASSWORD','') or os.getenv('ACCOUNT_SETUP_KEY','')
    if not secret or not hmac.compare_digest(str(body.get('setupKey','')).encode(),secret.encode()):raise AccessDenied('أدخل كلمة مرور الموقع الحالية لتفعيل الحساب الرئيسي')


def setup(c,body,snapshot,remote):
    name=username(body.get('username'));hashed=password_hash(body.get('password'))
    # Serialize bootstrap across processes without rewriting any legacy order JSON.
    from .schema import DEFAULTS
    c.execute('INSERT INTO settings(id,data) VALUES(1,?) ON CONFLICT(id) DO NOTHING',(json.dumps(DEFAULTS,ensure_ascii=False),))
    c.execute('SELECT id FROM settings WHERE id=1'+(' FOR UPDATE' if c.postgres else '')).fetchone()
    if c.execute('SELECT id FROM app_users LIMIT 1').fetchone():raise AccessDenied('تم تفعيل الحساب الرئيسي بالفعل')
    c.execute('INSERT INTO account_backups(id,data,created) VALUES(1,?,?)',(snapshot,time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())))
    uid=secrets.token_hex(16)
    c.execute('INSERT INTO app_users(id,username,password_hash,role,consultant) VALUES(?,?,?,?,?)',(uid,name,hashed,'admin',CONSULTANTS[0]['name']))
    c.execute('INSERT INTO order_owners(order_uid,user_id) SELECT uid,? FROM orders WHERE 1=1 ON CONFLICT(order_uid) DO NOTHING',(uid,))
    return session(c,{'id':uid,'username':name,'role':'admin','consultant':CONSULTANTS[0]['name'],'enabled':1})


def require_admin(user):
    if user and user['role']!='admin':raise AccessDenied('هذه الصلاحية للحساب الرئيسي فقط')


def manage(c,user,body):
    require_admin(user)
    if body.get('action')=='create':
        # Serialize the two-account limit across requests and server processes.
        if c.postgres:c.execute("SELECT id FROM app_users WHERE role='admin' FOR UPDATE").fetchone()
        else:c.execute("UPDATE app_users SET enabled=enabled WHERE role='admin'")
        if len(users(c))>=2:raise ValueError('يوجد حسابان بالفعل؛ عدّل الحساب الثاني بدل إنشاء حساب إضافي')
        name=username(body.get('username'));hashed=password_hash(body.get('password'))
        if c.execute('SELECT id FROM app_users WHERE username=?',(name,)).fetchone():raise ValueError('اسم المستخدم مستخدم بالفعل')
        c.execute('INSERT INTO app_users(id,username,password_hash,role,consultant) VALUES(?,?,?,?,?)',(secrets.token_hex(16),name,hashed,'member',CONSULTANTS[1]['name']))
    else:
        target=c.execute('SELECT id,role FROM app_users WHERE id=?',(body.get('id'),)).fetchone()
        if not target:raise ValueError('الحساب غير موجود')
        if target[1]=='admin':raise ValueError('غيّر كلمة مرورك من حسابي؛ لا يمكن تعطيل الحساب الرئيسي')
        if body.get('action')=='password':
            c.execute('UPDATE app_users SET password_hash=? WHERE id=?',(password_hash(body.get('password')),target[0]))
        elif body.get('action')=='enabled':
            if not isinstance(body.get('enabled'),bool):raise ValueError('حالة الحساب غير صالحة')
            c.execute('UPDATE app_users SET enabled=? WHERE id=?',(int(body['enabled']),target[0]))
        else:raise ValueError('إجراء غير معروف')
        c.execute('DELETE FROM app_sessions WHERE user_id=?',(target[0],))
    return users(c)


def owner(c,uid):
    row=c.execute('SELECT user_id FROM order_owners WHERE order_uid=?',(uid,)).fetchone()
    return row[0] if row else None


def render_policies(c,user,items):
    if not user:return {order['uid']:None for order in items}
    profiles={row[0]:public(row[1:]) for row in c.execute('SELECT o.order_uid,u.id,u.username,u.role,u.consultant,u.enabled FROM order_owners o JOIN app_users u ON u.id=o.user_id')}
    return {order['uid']:profiles[order['uid']] if profiles.get(order['uid'],{}).get('role')=='member' else user for order in items}


def render_user(c,user,order):
    return render_policies(c,user,[order])[order['uid']]


def check_orders(c,user,items):
    if not user:return {}
    owners=dict(c.execute('SELECT order_uid,user_id FROM order_owners'))
    existing={r[0] for r in c.execute('SELECT uid FROM orders')}
    policies=render_policies(c,user,items)
    for order in items:
        uid=order.get('uid');current=owners.get(uid);policy=policies[uid]
        if user['role']!='admin' and ((current and current!=user['id']) or (uid in existing and current!=user['id'])):raise AccessDenied('الأمر غير متاح لهذا الحساب')
        if policy and policy['role']=='member' and order.get('inspector')!=policy['consultant']:raise AccessDenied('أوامر حساب فيصل العمري تستخدم اسمه وتوقيعه فقط')
    return policies


def check_order(c,user,order):
    check_orders(c,user,[order])


def check_uid(c,user,uid):
    if user and user['role']!='admin' and owner(c,uid)!=user['id']:raise AccessDenied('الأمر غير متاح لهذا الحساب')


def claim(c,user,items,restore_owners=None):
    if not user:return
    check_orders(c,user,items)
    restore_owners={} if restore_owners is None else restore_owners
    if not isinstance(restore_owners,dict) or len(restore_owners)>500 or set(restore_owners)-{o['uid'] for o in items}:raise ValueError('أصحاب الأوامر في النسخة غير صالحين')
    if any(not isinstance(v,str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{3,40}',v) for v in restore_owners.values()):raise ValueError('أسماء أصحاب الأوامر غير صالحة')
    if restore_owners:require_admin(user)
    current=dict(c.execute('SELECT order_uid,user_id FROM order_owners'))
    names={u['username']:u['id'] for u in users(c)} if restore_owners else {}
    entries=[];expected={}
    for order in items:
        uid=order['uid'];target=current.get(uid) or user['id']
        if uid in restore_owners:
            if restore_owners[uid] not in names:raise ValueError('أنشئ حساب صاحب الأمر قبل استعادة النسخة: '+restore_owners[uid])
            target=names[restore_owners[uid]]
            if current.get(uid) and current[uid]!=target:raise AccessDenied('النسخة لا تطابق صاحب الأمر الحالي')
            expected[uid]=target
        entries.append((uid,target))
    if entries:c.executemany('INSERT INTO order_owners(order_uid,user_id) VALUES(?,?) ON CONFLICT(order_uid) DO NOTHING',entries)
    # Recheck after inserts: a concurrent claim must never permit an overwrite.
    actual=dict(c.execute('SELECT order_uid,user_id FROM order_owners'))
    for uid,target in entries:
        if user['role']!='admin' and actual.get(uid)!=user['id']:raise AccessDenied('الأمر غير متاح لهذا الحساب')
        if uid in expected and actual.get(uid)!=expected[uid]:raise AccessDenied('النسخة لا تطابق صاحب الأمر الحالي')


def owners(c,items):
    mapping={uid:name for uid,name in c.execute('SELECT o.order_uid,u.username FROM order_owners o JOIN app_users u ON u.id=o.user_id')}
    return {o['uid']:mapping[o['uid']] for o in items if o['uid'] in mapping}


def settings_for(user,settings):
    if not user or user['role']=='admin':return settings
    settings=deepcopy(settings);settings['inspector']=user['consultant']
    for config in settings.get('formConfigs',{}).values():
        for key,rule in config.get('fields',{}).items():
            if key.split('#')[0]=='inspector' and rule.get('mode')=='fixed':rule['text']=user['consultant']
    return settings


def assets_for(user,assets,settings):
    if not user or user['role']=='admin':return assets
    kind=next(c['signatureKind'] for c in CONSULTANTS if c['name']==user['consultant'])
    # Legacy unassigned signature is deliberately unavailable to the member.
    return {k:v for k,v in assets.items() if k in ['stamp',DBL_SIGNATURE,kind]}
