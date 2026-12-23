"""Password/session boundary. No default credentials, external identity headers or import I/O."""
import hashlib
import hmac
import re
import secrets
import time
from .errors import ConsoleError
ROLES = {"viewer", "editor", "approver", "admin"}
PERMISSIONS = {"read": ROLES, "draft": {"editor", "admin"}, "approve": {"approver", "admin"},
               "apply": {"admin"}, "refresh": {"editor", "approver", "admin"}}
SESSION_SECONDS = 3600

def user_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{2,63}", value):
        raise ConsoleError("invalid_user", "사용자 이름은 3~64자의 영문·숫자·._@- 만 가능합니다.")
    return value

def password_hash(password, salt=None):
    if not isinstance(password, str) or not 14 <= len(password) <= 256:
        raise ConsoleError("invalid_password", "비밀번호는 14~256자여야 합니다.")
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600000).hex()
    return salt + ":" + digest

def verify_password(password, stored):
    try:
        salt, expected = stored.split(":")
        if not isinstance(password, str) or len(password) > 256: return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600000).hex()
        return hmac.compare_digest(digest, expected)
    except (ValueError, TypeError): return False

def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()

def require(user, permission):
    if not user or user.get("role") not in PERMISSIONS.get(permission, set()):
        raise ConsoleError("forbidden", "이 작업을 수행할 권한이 없습니다.", 403)

class Auth:
    def __init__(self, store, clock=time.time): self.store, self.clock = store, clock
    def add_user(self, name, password, role):
        user_name(name)
        if role not in ROLES: raise ConsoleError("invalid_role", "지원하지 않는 역할입니다.")
        hashed=password_hash(password)
        with self.store.transaction() as db:
            if db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
                raise ConsoleError("user_exists", "이미 등록된 사용자입니다.", 409)
            db.execute("INSERT INTO users(name,role,password_hash) VALUES(?,?,?)", (name,role,hashed))
            self.store.audit(db, name, "user_created", {"name":name,"role":role})
    def login(self, name, password, peer):
        now=self.clock()
        if not isinstance(name,str) or len(name)>64: name="invalid"
        key=token_hash(peer+"/"+name.lower())
        with self.store.transaction() as db:
            attempt=db.execute("SELECT failures,until FROM login_limits WHERE key=?",(key,)).fetchone()
            if attempt and attempt[1]>now and attempt[0]>=5:
                raise ConsoleError("rate_limited", "로그인 시도가 많습니다. 잠시 후 다시 시도하세요.",429)
            count=attempt[0]+1 if attempt and attempt[1]>now else 1
            db.execute("INSERT OR REPLACE INTO login_limits VALUES(?,?,?)",(key,count,now+900))
            db.execute("DELETE FROM login_limits WHERE until<=?",(now,))
            row=db.execute("SELECT name,role,password_hash FROM users WHERE name=?",(name,)).fetchone()
        dummy="0"*32+":"+"0"*64
        valid=verify_password(password, row[2] if row else dummy) and row is not None
        with self.store.transaction() as db:
            if not valid:
                self.store.audit(db,"anonymous","login_failed",{"subject_hash":token_hash(name)})
            else:
                db.execute("UPDATE login_limits SET failures=MAX(failures-1,0) WHERE key=?",(key,))
                token=secrets.token_urlsafe(32);csrf=secrets.token_urlsafe(32)
                db.execute("DELETE FROM sessions WHERE expires<=?",(now,))
                db.execute("INSERT INTO sessions VALUES(?,?,?,?)",(token_hash(token),row[0],csrf,now+SESSION_SECONDS))
                self.store.audit(db,row[0],"login",{})
        if not valid: raise ConsoleError("unauthorized", "사용자 이름 또는 비밀번호가 올바르지 않습니다.",401)
        return token,{"user":{"name":row[0],"role":row[1]},"csrf_token":csrf}
    def session(self, token):
        if not isinstance(token,str) or len(token)>256: raise ConsoleError("unauthorized","로그인이 필요합니다.",401)
        with self.store.transaction() as db:
            row=db.execute("SELECT u.name,u.role,s.csrf,s.expires FROM sessions s JOIN users u ON u.name=s.username WHERE s.token_hash=?",(token_hash(token),)).fetchone()
        if not row or row[3]<=self.clock(): raise ConsoleError("unauthorized","로그인이 만료되었습니다.",401)
        return {"user":{"name":row[0],"role":row[1]},"csrf_token":row[2]}
    def logout(self, token):
        with self.store.transaction() as db: db.execute("DELETE FROM sessions WHERE token_hash=?",(token_hash(token),))
