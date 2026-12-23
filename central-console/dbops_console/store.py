"""SQLite revisions and a durable file-apply journal. Never runs cloud or database commands."""
from contextlib import contextmanager
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import sqlite3
import tempfile
import threading
from .errors import ConsoleError

SELF_APPROVAL_WARNING="작성자와 승인자가 같습니다. 독립 검토 없이 승인된 변경입니다."

def now(): return datetime.now(timezone.utc).isoformat()
def sha(text): return hashlib.sha256(text.encode("utf-8")).hexdigest()
def reason(value):
    if not isinstance(value,str) or not 3 <= len(value.strip()) <= 1000 or any(ord(c)<32 and c not in "\n\t" for c in value):
        raise ConsoleError("reason_required","변경 사유를 3~1000자로 입력하세요.")
    return value.strip()

def safe_path(repo, relative):
    if not isinstance(relative,str) or "\\" in relative or ":" in relative or "\x00" in relative:
        raise ConsoleError("invalid_path","허용되지 않은 파일 경로입니다.")
    parts=PurePosixPath(relative).parts
    if not parts or relative.startswith("/") or any(p in {".","..",".git"} for p in parts):
        raise ConsoleError("invalid_path","허용되지 않은 파일 경로입니다.")
    root=Path(repo).resolve();target=root.joinpath(*parts)
    for parent in [target,*target.parents]:
        if parent==root: break
        if parent.is_symlink(): raise ConsoleError("symlink_refused","심볼릭 링크 파일은 관리할 수 없습니다.")
    if not target.resolve().is_relative_to(root): raise ConsoleError("invalid_path","저장소 외부 경로입니다.")
    return target

def atomic_text(path,text):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=".console-",suffix=".tmp",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8",newline="") as f:
            f.write(text);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if Path(tmp).exists(): Path(tmp).unlink()

def read_exact(path):
    """원본 개행을 그대로 읽는다(바이트 비교·개행 복원용)."""
    return path.read_bytes().decode("utf-8")

def universal(text):
    """collection.read_text(=Path.read_text) 와 같은 유니버설 개행 해석."""
    return text.replace("\r\n","\n").replace("\r","\n")

def read_pair(path):
    """원본 바이트와 정규화 텍스트를 한 번의 읽기로 만든다(두 번 읽기 사이의 외부 변경 방지)."""
    raw=read_exact(path)
    return raw,universal(raw)

def line_end(line):
    for suffix in ("\r\n","\n","\r"):
        if line.endswith(suffix): return suffix
    return ""

NEWLINE_CODE={"\r\n":"C","\n":"L","\r":"R","":"-"}
NEWLINE_BYTES={"C":"\r\n","L":"\n","R":"\r","-":""}

def split_lines(text):
    pieces=text.split("\n")
    return [piece+"\n" for piece in pieces[:-1]]+([pieces[-1]] if pieces[-1] else [])

def newline_map(text):
    """줄별 개행 바이트를 저널에 남길 코드 문자열(원본 바이트 복원·동시변경 탐지용)."""
    return "".join(NEWLINE_CODE[line_end(line)] for line in text.splitlines(keepends=True))

def restore_newlines(text,codes):
    """저널의 줄별 개행으로 되돌린다. 보존을 증명할 수 없으면 None(저장 거부).

    줄 수가 같으면 줄마다 원본 개행을 그대로 쓴다(혼합 개행·마지막 개행 없음 포함).
    줄 수가 달라지면 원본이 한 가지 개행만 쓸 때만 그 개행으로 통일한다. 개행이 섞인
    파일에서 줄 수가 바뀌면 어느 줄의 개행인지 증명할 수 없으므로 None 을 돌려준다.
    """
    if not codes or "\r" in text: return text
    ends=[NEWLINE_BYTES[code] for code in codes]
    lines=split_lines(text)
    styles={end for end in ends if end}
    if len(lines)==len(ends):
        out=[];last=len(lines)-1
        for index,line in enumerate(lines):
            end=line_end(line)
            content=line[:len(line)-len(end)]
            if not end:
                out.append(content);continue
            want=ends[index]
            if not want:
                # 원본의 이 위치에는 개행이 없었다. 마지막 줄이면 개행이 새로 생긴 것이고,
                # 중간이면 유니코드 줄구분자 때문에 줄 경계가 어긋난 것이라 증명할 수 없다.
                if index!=last or len(styles)>1: return None
                want=next(iter(styles)) if styles else end
            out.append(content+want)
        return "".join(out)
    if len(styles)>1: return None
    return text if not styles or styles=={"\n"} else text.replace("\n",next(iter(styles)))

def file_identity(path):
    """쓰기 성공 직후의 파일 식별자. 같은 바이트로 다시 만들어진 다른 파일을 구분하는 데만 쓴다."""
    info=os.stat(path)
    return {"dev":info.st_dev,"ino":info.st_ino,"size":info.st_size,"mtime_ns":info.st_mtime_ns}

def same_identity(path,recorded):
    """저널의 식별자와 지금 파일이 같은지. 기록이 없거나 읽을 수 없으면 증명 불가로 본다."""
    if not isinstance(recorded,dict): return False
    try: current=file_identity(path)
    except OSError: return False
    return all(recorded.get(key)==current[key] for key in ("dev","ino","size","mtime_ns"))

def expected_written(entry):
    """저널 기록으로 재현한, 이 변경이 썼어야 할 바이트(파일 소유권 판별용)."""
    return restore_newlines(entry["after_text"],entry.get("before_newlines"))

def checked_newlines(entry):
    """실제로 쓸 바이트. 원본 개행 보존을 증명할 수 없으면 저장을 거부한다."""
    if "\r" in entry["after_text"]:
        raise ConsoleError("newline_input_unsupported","저장 내용에 CR(\\r) 문자가 있습니다. 줄바꿈은 LF 로 보내세요. 디스크의 개행 바이트는 원본 그대로 유지됩니다.",400)
    written=restore_newlines(entry["after_text"],entry.get("before_newlines"))
    if written is None:
        raise ConsoleError("newline_preservation_unproven","개행이 섞인 파일에서 줄 수가 바뀌는 저장은 원본 개행 바이트 보존을 증명할 수 없어 거부합니다. 파일의 개행을 통일한 뒤 다시 시도하세요.",409)
    return written

class Store:
    def __init__(self, path, repo, *, require_independent_approval=False):
        self.require_independent_approval=bool(require_independent_approval)
        self.path=Path(path);self.repo=Path(repo).resolve();self.lock=threading.RLock()
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.transaction() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
            INSERT OR IGNORE INTO meta VALUES ('revision','0');
            CREATE TABLE IF NOT EXISTS users (name TEXT PRIMARY KEY,role TEXT NOT NULL,password_hash TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY,username TEXT NOT NULL,csrf TEXT NOT NULL,expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS login_limits (key TEXT PRIMARY KEY,failures INTEGER NOT NULL,until REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS diagnoses (id TEXT PRIMARY KEY, at TEXT NOT NULL, document TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS changes (id TEXT PRIMARY KEY,document TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit (sequence INTEGER PRIMARY KEY AUTOINCREMENT,at TEXT NOT NULL,actor TEXT NOT NULL,event TEXT NOT NULL,detail TEXT NOT NULL);
            """)
            row=db.execute("SELECT value FROM meta WHERE key='repo_root'").fetchone()
            if row and row[0]!=str(self.repo):raise ConsoleError("state_repo_mismatch","다른 저장소에 연결된 상태 폴더입니다. 프로젝트별 상태 폴더를 사용하세요.",409)
            db.execute("INSERT OR IGNORE INTO meta VALUES('repo_root',?)",(str(self.repo),))
        if os.name!="nt":
            os.chmod(self.path.parent,0o700);os.chmod(self.path,0o600)
    @contextmanager
    def transaction(self):
        with self.lock:
            db=sqlite3.connect(self.path,timeout=15,isolation_level=None)
            try:
                db.execute("PRAGMA busy_timeout=15000");db.execute("BEGIN IMMEDIATE")
                yield db
                if db.in_transaction: db.commit()
            except BaseException:
                if db.in_transaction: db.rollback()
                raise
            finally: db.close()
    def audit(self, db, actor, event, detail):
        db.execute("INSERT INTO audit(at,actor,event,detail) VALUES(?,?,?,?)",(now(),actor,event,json.dumps(detail,ensure_ascii=False)))
    def revision(self, db=None):
        if db: return int(db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])
        with self.transaction() as db: return self.revision(db)
    def get(self, identifier, db=None):
        if not isinstance(identifier,str) or len(identifier)!=32: raise ConsoleError("not_found","변경을 찾을 수 없습니다.",404)
        if db:
            row=db.execute("SELECT document FROM changes WHERE id=?",(identifier,)).fetchone()
            if not row: raise ConsoleError("not_found","변경을 찾을 수 없습니다.",404)
            return json.loads(row[0])
        with self.transaction() as db:return self.get(identifier,db)
    def put(self,db,change): db.execute("INSERT OR REPLACE INTO changes VALUES(?,?)",(change["id"],json.dumps(change,ensure_ascii=False)))
    def public(self,change):
        result={k:v for k,v in change.items() if k not in {"files","payload","previous_payload"}}
        result["approval_policy"]="independent_required" if self.require_independent_approval else "warn"
        if change.get("approved_by") and change.get("approved_by")==change.get("created_by"):
            result["approval_warning"]=SELF_APPROVAL_WARNING
        return result
    def _check_approval(self,change):
        if self.require_independent_approval and (not change.get("created_by") or not change.get("approved_by") or change.get("approved_by")==change.get("created_by")):
            raise ConsoleError("independent_approval_required","작성자와 다른 승인자의 검토가 필요합니다. 독립 승인된 새 변경안을 작성하세요.",403)
    def changes(self):
        with self.transaction() as db:
            return [self.public(json.loads(r[0])) for r in db.execute("SELECT document FROM changes ORDER BY rowid DESC LIMIT 100")]
    def audits(self):
        with self.transaction() as db:
            return [{"sequence":r[0],"at":r[1],"actor":r[2],"event":r[3],"detail":json.loads(r[4])} for r in db.execute("SELECT * FROM audit ORDER BY sequence DESC LIMIT 200")]
    def _ready(self,db):
        for row in db.execute("SELECT document FROM changes"):
            doc=json.loads(row[0])
            if doc["status"] in {"applying","recovery_required"} or doc.get("live_status") == "deploying":
                raise ConsoleError("recovery_required","중단된 적용 기록이 있습니다. 파일 상태를 확인하고 복구해야 합니다.",409)
    def draft(self, actor, section, payload, base_revision, why, files, previous_payload=None, plan=None):
        reason(why)
        if type(base_revision) is not int:raise ConsoleError("invalid_revision","올바른 기준 버전이 필요합니다.")
        if not files:raise ConsoleError("no_change","변경된 값이 없습니다.")
        if len(files)>30:raise ConsoleError("too_many_files","한 번에 변경할 수 있는 파일 수를 초과했습니다.")
        seen=set();diffs=[]
        for entry in files:
            path=safe_path(self.repo,entry["path"])
            if entry["path"] in seen:raise ConsoleError("duplicate_file","중복 파일 변경입니다.")
            seen.add(entry["path"])
            before=entry["before_text"];after=entry["after_text"]
            if before is not None and not isinstance(before,str) or not isinstance(after,str) or len(after.encode())>1024*1024:
                raise ConsoleError("invalid_file","파일 크기 또는 형식이 올바르지 않습니다.")
            raw,actual=read_pair(path) if path.exists() else (None,None)
            if actual!=before:raise ConsoleError("source_changed","원본 파일이 변경되었습니다. 새로고침 후 다시 작성하세요.",409)
            entry["before_raw_sha256"]=sha(raw) if raw is not None else None
            entry["before_newlines"]=newline_map(raw) if raw is not None else ""
            checked_newlines(entry)
            entry["before_sha256"]=sha(before) if before is not None else None
            entry["after_sha256"]=sha(after)
            diffs.append({"path":entry["path"],"text":"".join(difflib.unified_diff((before or "").splitlines(True),after.splitlines(True),fromfile="before/"+entry["path"],tofile="after/"+entry["path"],n=0))})
        with self.transaction() as db:
            self._ready(db)
            if self.revision(db)!=base_revision:raise ConsoleError("revision_conflict","다른 변경이 적용되었습니다. 새로고침하세요.",409)
            change={"id":secrets.token_hex(16),"section":section,"payload":payload,"previous_payload":previous_payload,
                    "base_revision":base_revision,"created_at":now(),"created_by":actor,"reason":why,"status":"draft",
                    "requires_approval":True,"files":files,"diff":diffs,"plan":plan or {},"live_status":"not_applied"}
            self.put(db,change);self.audit(db,actor,"change_drafted",{"id":change["id"],"section":section,"reason":why})
        return self.public(change)
    def approve(self,identifier,actor,why):
        reason(why)
        with self.transaction() as db:
            self._ready(db);change=self.get(identifier,db)
            if change["status"]!="draft":raise ConsoleError("invalid_state","초안만 승인할 수 있습니다.",409)
            if change["base_revision"]!=self.revision(db):raise ConsoleError("revision_conflict","현재 버전과 다른 초안입니다.",409)
            self_approved=actor==change.get("created_by")
            denied=self.require_independent_approval and (self_approved or not actor or not change.get("created_by"))
            detail={"id":identifier,"reason":why,"created_by":change.get("created_by"),"self_approved":self_approved,
                    "approval_policy":"independent_required" if self.require_independent_approval else "warn"}
            if denied:
                self.audit(db,actor,"change_approval_refused",detail)
            else:
                change.update(status="approved",approved_by=actor,approved_at=now(),approval_reason=why,self_approved=self_approved)
                if self_approved:change["approval_warning"]=SELF_APPROVAL_WARNING
                self.put(db,change);self.audit(db,actor,"change_approved",detail)
        if denied:
            raise ConsoleError("independent_approval_required","작성자는 자신의 변경안을 승인할 수 없습니다. 다른 승인자가 검토해야 합니다.",403)
        return self.public(change)
    def apply(self,identifier,actor,why,revalidate):
        reason(why)
        with self.lock:
            with self.transaction() as db:
                self._ready(db);change=self.get(identifier,db)
                if change["status"]!="approved":raise ConsoleError("approval_required","승인된 변경만 적용할 수 있습니다.",409)
                self._check_approval(change)
                if change["base_revision"]!=self.revision(db):raise ConsoleError("revision_conflict","승인 후 다른 변경이 적용되었습니다.",409)
                revalidate(change)
                writes={}
                for entry in change["files"]:
                    path=safe_path(self.repo,entry["path"]);raw,actual=read_pair(path) if path.exists() else (None,None)
                    if actual!=entry["before_text"]:raise ConsoleError("source_changed","승인 후 원본 파일이 변경되었습니다.",409)
                    if entry.get("before_raw_sha256") and (raw is None or sha(raw)!=entry["before_raw_sha256"]):
                        raise ConsoleError("source_changed","승인 후 원본 파일의 개행 바이트가 변경되었습니다.",409)
                    writes[entry["path"]]=checked_newlines(entry)
                change.update(status="applying",apply_started_at=now(),applied_by=actor)
                self.put(db,change);self.audit(db,actor,"file_apply_started",{"id":identifier,"reason":why})
            try:
                for entry in change["files"]:
                    path=safe_path(self.repo,entry["path"])
                    raw,actual=read_pair(path) if path.exists() else (None,None)
                    if actual!=entry["before_text"]:raise ConsoleError("source_changed","파일 적용 중 외부 변경을 발견했습니다.",409)
                    if entry.get("before_raw_sha256") and (raw is None or sha(raw)!=entry["before_raw_sha256"]):
                        raise ConsoleError("source_changed","파일 적용 중 개행 바이트의 외부 변경을 발견했습니다.",409)
                    written=writes[entry["path"]]
                    atomic_text(path,written)
                    if read_exact(path)!=written or path.read_text(encoding="utf-8")!=entry["after_text"]:raise OSError("readback mismatch")
                    entry["after_raw_sha256"]=sha(written)
                    entry["after_identity"]=file_identity(path)
                with self.transaction() as db:
                    change.update(status="saved_local",applied_at=now(),live_status="not_applied",note="로컬 구성 저장 완료. 운영 환경 반영은 별도 배포·검증이 필요합니다.")
                    db.execute("UPDATE meta SET value=? WHERE key='revision'",(str(change["base_revision"]+1),))
                    self.put(db,change);self.audit(db,actor,"file_apply_completed",{"id":identifier,"revision":change["base_revision"]+1})
            except BaseException:
                with self.transaction() as db:
                    change.update(status="recovery_required",note="부분 적용 가능성. 자동 재시도·자동 덮어쓰기 금지.")
                    self.put(db,change);self.audit(db,actor,"file_apply_interrupted",{"id":identifier})
                raise ConsoleError("recovery_required","파일 적용이 중단되었습니다. 복구 절차를 확인하세요.",409) from None
        return self.public(change)
    def recovery_plan(self,entry):
        """파일마다 '손대지 않음/삭제/복원' 중 하나를 저널 증명과 함께 고른다.

        사전검사 루프와 파일별 복원 직전에 각각 부른다. 증명 책임은 복구 쪽에 있다.
        지금 디스크 바이트가 이 변경의 결과임을 저널로 보일 수 없으면(쓰기 성공 기록 없음,
        파일 식별자 불일치, 기록이 없는 구저널) 어떤 파일도 쓰거나 지우지 않고
        `recovery_ownership_unproven` 으로 멈춘다.

        디스크가 이미 원본 바이트인 경우도 그 상태가 이 변경의 결과임을 증명해야만 'keep'
        (쓰기 0)으로 끝낸다. 증명은 before==after 저장뿐이다. 저널의 원본 raw 해시가 재현한
        원본과 같고, 쓰기 성공 해시가 그 원본 해시와 같고, 쓰기 직후 식별자까지 일치할 때만
        성립한다. 그 밖의 '이미 원본 바이트' 는 첫 쓰기 전 중단인지 외부가 되돌린 것인지
        저널로 가릴 수 없다. 기록이 없다는 사실을 '쓰지 않았다' 로 추정하지 않고 거부한다.
        신규 파일이 이미 없는 경우도 현재 저널로는 '만들지 않음' 과 '만든 뒤 외부 삭제' 를
        구분할 수 없어 같이 수동 복구로 남긴다.

        비용: 첫 쓰기 전에 중단된 정상 경우, 복원이 일부 끝난 뒤의 재시도, 구저널은 전부
        수동 복구가 된다. 상태 의미를 지키는 대가이며 저널 필드·API 는 늘리지 않는다.

        한계: 파일 잠금이 없어 이 판정과 실제 쓰기 사이의 창(TOCTOU)은 남는다. `os.replace`
        는 대상 파일 핸들을 잡고 있어도 다른 프로세스의 교체를 막지 못하고 `self.lock` 은
        프로세스 내부 잠금이다. 그래서 '복구 중 저장소 외부 편집 금지' 라는 운영 잠금 전제가
        필요하며, 코드만으로 이 창을 0 으로 만들 수 없다.
        """
        path=safe_path(self.repo,entry["path"])
        raw,actual=read_pair(path) if path.exists() else (None,None)
        if actual not in (entry["before_text"],entry["after_text"]):
            raise ConsoleError("external_change","알 수 없는 외부 변경입니다. 수동 검토가 필요합니다.",409)
        if "before_raw_sha256" not in entry or "before_newlines" not in entry:
            raise ConsoleError("recovery_ownership_unproven","이 변경의 저널에 원본 바이트 기록이 없어 파일 소유권을 증명할 수 없습니다. 자동 복구하지 않았습니다. 파일을 그대로 두고 수동 복구하세요.",409)
        if entry["before_text"] is None:
            if raw is None:
                raise ConsoleError("recovery_ownership_unproven","이 변경이 이 파일을 만들었는지 현재 저널로는 증명할 수 없습니다(만들지 않음과 만든 뒤 외부 삭제를 구분할 수 없습니다). 자동 종결하지 않았습니다. 수동 복구하세요.",409)
            written=expected_written(entry)
            if written is None or raw!=written:
                raise ConsoleError("external_change","이 변경이 만든 파일이 아닙니다. 삭제하지 않았습니다. 수동 검토가 필요합니다.",409)
            if not same_identity(path,entry.get("after_identity")):
                raise ConsoleError("recovery_ownership_unproven","바이트는 같지만 이 변경이 쓴 그 파일임을 증명할 수 없어 삭제하지 않았습니다. 수동 검토가 필요합니다.",409)
            return path,"delete",None
        original=restore_newlines(entry["before_text"],entry.get("before_newlines"))
        if original is None:
            raise ConsoleError("recovery_incomplete","원본 개행 바이트를 재현할 수 없습니다. 수동 복구가 필요합니다.",409)
        if raw==original:
            if entry.get("after_raw_sha256") is None:
                raise ConsoleError("recovery_ownership_unproven","쓰기 성공 기록이 없어 지금의 원본 바이트가 이 변경의 결과인지 증명할 수 없습니다. 기록이 없다는 것을 쓰지 않았다는 근거로 쓰지 않습니다. 쓰지도 지우지도 않았습니다. 수동 복구하세요.",409)
            if sha(original)!=entry["before_raw_sha256"] or entry["after_raw_sha256"]!=sha(original):
                raise ConsoleError("recovery_ownership_unproven","지금 바이트가 원본과 같지만 이 변경이 그 바이트를 쓴 저장(before==after)임을 증명할 수 없습니다. 쓰지도 지우지도 않았습니다. 수동 복구하세요.",409)
            if not same_identity(path,entry.get("after_identity")):
                raise ConsoleError("recovery_ownership_unproven","바이트는 원본과 같지만 이 변경이 쓴 그 파일임을 증명할 수 없습니다. 쓰지도 지우지도 않았습니다. 수동 복구하세요.",409)
            return path,"keep",original
        if actual==entry["before_text"]:
            raise ConsoleError("external_change","파일의 개행 바이트가 외부에서 바뀌었습니다. 수동 검토가 필요합니다.",409)
        if entry.get("after_raw_sha256") is None:
            raise ConsoleError("recovery_ownership_unproven","쓰기 성공 기록이 없어 지금 파일 바이트가 이 변경의 결과인지 증명할 수 없습니다. 자동 복구하지 않았습니다. 수동 복구하세요.",409)
        if sha(raw)!=entry["after_raw_sha256"]:
            raise ConsoleError("external_change","파일의 개행 바이트가 외부에서 바뀌었습니다. 수동 검토가 필요합니다.",409)
        if not same_identity(path,entry.get("after_identity")):
            raise ConsoleError("recovery_ownership_unproven","바이트는 같지만 이 변경이 쓴 그 파일임을 증명할 수 없어 덮어쓰지 않았습니다. 수동 검토가 필요합니다.",409)
        return path,"restore",original
    def recover(self,identifier,actor):
        with self.lock:
            with self.transaction() as db:
                change=self.get(identifier,db)
                if change["status"] not in {"applying","recovery_required"}:raise ConsoleError("invalid_state","복구 대상이 아닙니다.",409)
                for entry in change["files"]:
                    self.recovery_plan(entry)
                for entry in change["files"]:
                    path,action,original=self.recovery_plan(entry)
                    if action=="delete":
                        path.unlink()
                    elif action=="restore":
                        atomic_text(path,original)
                        if entry.get("before_raw_sha256") and sha(read_exact(path))!=entry["before_raw_sha256"]:
                            raise ConsoleError("recovery_incomplete","복구 결과가 원본 바이트와 다릅니다. 수동 검토가 필요합니다.",409)
                change.update(status="recovered",note="로컬 원본 복구 완료. 이미 원본 바이트인 파일은 쓰지 않았습니다. 운영 환경은 변경하지 않았습니다.")
                self.put(db,change);self.audit(db,actor,"file_apply_recovered",{"id":identifier})
        return self.public(change)

    def begin_deploy(self,identifier,actor,why):
        reason(why)
        with self.transaction() as db:
            self._ready(db);change=self.get(identifier,db)
            # not_executed: 이전 시도가 클러스터에 아무것도 쓰기 전에 멈췄다(사전 조회 실패 등) — 다시 실행할 수 있다.
            if change["status"]!="saved_local" or change.get("live_status") not in {"not_applied","not_executed"}:
                raise ConsoleError("deploy_state_refused","로컬 저장 후 아직 운영 반영하지 않은 변경만 실행할 수 있습니다. 실패·중단된 운영 작업은 수동 확인하세요.",409)
            self._check_approval(change)
            if self.revision(db)!=change["base_revision"]+1:
                raise ConsoleError("revision_conflict","후속 변경이 적용되었습니다. 현재 구성을 검토하고 새 변경으로 진행하세요.",409)
            for entry in change["files"]:
                path=safe_path(self.repo,entry["path"])
                raw,actual=read_pair(path) if path.exists() else (None,None)
                if actual!=entry["after_text"]:
                    raise ConsoleError("source_changed","저장 후 파일이 달라졌습니다. 운영 반영을 중단합니다.",409)
                if entry.get("after_raw_sha256") and sha(raw)!=entry["after_raw_sha256"]:
                    raise ConsoleError("source_changed","저장 후 파일의 개행 바이트가 달라졌습니다. 운영 반영을 중단합니다.",409)
            change.update(live_status="deploying",deploy_started_at=now(),deployed_by=actor)
            self.put(db,change);self.audit(db,actor,"live_deploy_started",{"id":identifier,"reason":why})
        return change

    def finish_deploy(self,identifier,actor,result):
        with self.transaction() as db:
            change=self.get(identifier,db)
            if change.get("live_status")!="deploying":raise ConsoleError("invalid_state","진행 중인 운영 반영 기록이 없습니다.",409)
            status=result.get("status","failed")
            if status not in {"verified","partial","published_pending","requires_redeploy","failed","not_executed"}:status="failed"
            change.update(live_status=status,deploy_finished_at=now(),deploy_result=result)
            self.put(db,change);self.audit(db,actor,"live_deploy_finished",{"id":identifier,"status":status})
        return self.public(change)

    def acknowledge_deploy(self,identifier,actor,why):
        reason(why)
        with self.transaction() as db:
            change=self.get(identifier,db)
            if change.get("live_status")!="deploying":raise ConsoleError("invalid_state","중단된 운영 반영 기록만 확인할 수 있습니다.",409)
            change.update(live_status="failed",deploy_finished_at=now(),deploy_result={"status":"failed","notes":["운영자가 실제 상태 확인 후 잠금을 해제했습니다. 자동 재시도하지 않았으며 성공 판정도 하지 않았습니다."]})
            self.put(db,change);self.audit(db,actor,"live_deploy_manually_acknowledged",{"id":identifier,"reason":why})
        return self.public(change)

    def save_diagnosis(self,actor,target,question,result,scope="target",condition_id=None):
        doc={"id":secrets.token_hex(16),"at":now(),"actor":actor,"target_id":target,
             "question":question,"scope":scope,"condition_id":condition_id,
             "result":result,"report_only":True}
        raw=json.dumps(doc,ensure_ascii=False,allow_nan=False)
        if len(raw.encode("utf-8"))>512*1024:
            raise ConsoleError("diagnosis_too_large","진단 결과가 저장 한도를 초과했습니다.",502)
        with self.transaction() as db:
            db.execute("INSERT INTO diagnoses(id,at,document) VALUES(?,?,?)",(doc["id"],doc["at"],raw))
            db.execute("DELETE FROM diagnoses WHERE id NOT IN (SELECT id FROM diagnoses ORDER BY at DESC LIMIT 100)")
            self.audit(db,actor,"diagnosis_recorded",{"id":doc["id"],"target_id":target,"scope":scope,
                                                        "condition_id":condition_id,"status":result.get("status"),"report_only":True})
        return doc

    def diagnoses(self):
        with self.transaction() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT document FROM diagnoses ORDER BY at DESC LIMIT 10")]
