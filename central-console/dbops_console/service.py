"""Console application service. Every mutation is authorized, validated and journaled."""
from pathlib import Path
import copy
import json
import threading
import time
from .auth import require
from .errors import ConsoleError
from .store import reason
from . import connections
from .diagnosis import BusyError,RateLimitError,UnknownTargetError,ConfigError
from .usage import Usage,unavailable

SECTIONS={"intervals","scripts","targets","settings","policies","connections","environment","target_registration","target_exclusions","ai_thresholds","script_registration","activity_policies","daily_reporting"}

class Service:
    def __init__(self,repo,store,*,live_enabled=False,metrics_origin=None,usage_transport=None,execution_reader=None,live_writes_enabled=False,runner=None,execution_backend=None,diagnosis_backend=None,health_backend=None,target_observer=None,network_probe_backend=None,network_probe_cidrs=None):
        self.repo=Path(repo).resolve();self.store=store;self.live_enabled=bool(live_enabled)
        self.usage_reader=Usage(metrics_origin,self.live_enabled,usage_transport)
        self.execution_reader=execution_reader
        self.execution_backend=execution_backend
        self._usage=unavailable();self._executions={"status":"unavailable","updated_at":None,"items":[],"reason":"운영 실행 기록 연결 전입니다."}
        self._refresh_lock=threading.Lock()
        self.live_writes_enabled=bool(live_writes_enabled and live_enabled)
        self.runner=runner
        self.diagnosis_backend=diagnosis_backend
        self.health_backend=health_backend
        self._health_lock=threading.Lock()
        self._metric_observation_lock=threading.Lock()
        self._metric_observation_cache=None
        self._metric_observation_next=0.0
        self.target_observer=target_observer
        self._target_observation=None
        self._target_lock=threading.Lock()
        # Not wired by the production CLI. A fake backend can be injected for offline tests.
        if network_probe_backend is not None:
            from .network_probe import parse_allow_cidrs
            self.network_probe_cidrs=tuple(str(net) for net in parse_allow_cidrs(network_probe_cidrs))
        else:
            self.network_probe_cidrs=()
        self.network_probe_backend=network_probe_backend
        self._network_probe_lock=threading.Lock()

    @staticmethod
    def checked(call,*args,**kwargs):
        try:return call(*args,**kwargs)
        except ConsoleError:raise
        except ValueError as exc:raise ConsoleError("validation_failed",str(exc)[:1000]) from None

    @staticmethod
    def setting_rows(catalog):
        return catalog["settings"] if isinstance(catalog,dict) else catalog

    def sections(self):
        from . import collection,custom_scripts,settings,targets,ai_bridge
        return {"intervals":collection.read(self.repo),"scripts":custom_scripts.catalog(self.repo),
                "settings":self.setting_rows(settings.catalog(self.repo)),"targets":targets.list_targets(self.repo),
                "policies":ai_bridge.policy_sections(self.repo),"connections":connections.read(self.repo)}

    def state(self,user):
        require(user,"read")
        from .settings import variant
        from . import targets,ai_bridge
        with self.store.transaction() as db:
            sections=self.checked(self.sections);revision=self.store.revision(db)
        return {"project":{"name":self.repo.name,"variant":variant(self.repo),"live_enabled":self.live_enabled,
                           "live_writes_enabled":self.live_writes_enabled,"apply_scope":"local_files","note":"구성 저장과 운영 배포는 다릅니다."},
                "revision":revision,"sections":sections,"capabilities":{"targets":targets.catalog(self.repo),"policies":ai_bridge.runtime_requirements(self.repo)},"usage":self._usage,"executions":{**self._executions,"approvals_endpoint":"/api/execution-approvals"},
                "changes":self.store.changes(),"audit":self.store.audits(),
                "diagnosis":self.diagnosis_state(user),
                "diagnostic_catalog":self.activities(user)}

    def platform_health(self,user):
        require(user,"read")
        from .platform_health import unavailable
        if not self.live_enabled or self.health_backend is None:
            return unavailable("관리 상태 읽기 연결이 비활성화되어 있습니다. 미확인은 정상이 아닙니다.")
        if not self._health_lock.acquire(blocking=False):
            raise ConsoleError("health_busy","관리 상태 조회가 진행 중입니다. 완료 후 다시 시도하세요.",409)
        try:
            return self.health_backend.read()
        except Exception:
            return unavailable("관리 상태 읽기에 실패했습니다. 수집·권한·연결을 확인하세요.")
        finally:
            self._health_lock.release()

    def target_inventory(self,user):
        require(user,"read")
        from . import target_inventory,target_registration,target_exclusions
        with self.store.transaction() as db:
            data=self.checked(target_inventory.read,self.repo,observation=self._target_observation)
            data["catalog"]=self.checked(target_registration.catalog,self.repo)
            data["exclusions"]=self.checked(target_exclusions.read,self.repo)
            exclusion_state=data["exclusions"]
            invalid=exclusion_state.get("status")=="invalid"
            entries=exclusion_state.get("entries",[])
            # Keep excluded observations selectable even after their scrape series disappear.
            def identity(value):
                return {k:v for k,v in value.items() if not (value.get("source")=="manual" and k=="cluster")}
            present=[identity(r["exclusion_selector"]) for r in data.get("items",[]) if r.get("exclusion_selector")]
            if not invalid:
                for entry in entries:
                    selector=entry.get("selector",{})
                    if not selector or identity(selector) in present:continue
                    data.setdefault("items",[]).append({
                        "key":"exclusion/"+entry["key"],"id":selector["instance"],
                        "engine":selector["engine"],"engine_family":selector["engine"],
                        "host":None,"port":None,"database":None,
                        "source":"exclusion_saved","sources":["exclusion_saved"],
                        "account_id":selector.get("account_id"),"region":selector.get("region"),
                        "cluster":selector.get("cluster"),"manual_target":None,
                        "exclusion_selector":selector,"excluded":True,
                        "collection":{"status":"unknown","observed_at":None,
                                      "reason":"제외 설정만 남아 있습니다. 관측 부재는 수집 중단 완료의 증거가 아닙니다."}})
            data.setdefault("counts",{})["rows"]=len(data.get("items",[]))
            for item in data.get("items",[]):
                selector=item.get("exclusion_selector")
                if selector:
                    item["excluded"]=any(identity(e.get("selector",{}))==identity(selector) for e in entries)
                if invalid:
                    item["exclusion_selector"]=None
                    item["excluded"]=None
                    item["exclusion_reason"]="감시 제외 설정을 읽지 못했습니다. 포함 상태로 간주하지 않습니다."
            if invalid:
                data.setdefault("notes",[]).append("감시 제외 설정 오류: 목록은 참고용이며 감시 포함/제외 상태를 확인할 수 없습니다.")
            return {"revision":self.store.revision(db),"data":data}

    def refresh_targets(self,user,doc):
        require(user,"refresh")
        if set(doc)!={"reason"}:raise ConsoleError("invalid_request","조회 사유만 입력하세요.")
        why=reason(doc["reason"])
        if not self.live_enabled or self.target_observer is None:
            raise ConsoleError("inventory_unavailable","운영 대상 조회가 연결되지 않았습니다. 등록 목록과 실제 수집 상태는 다릅니다.",503)
        if not self._target_lock.acquire(blocking=False):
            raise ConsoleError("inventory_busy","대상 조회가 진행 중입니다.",409)
        try:
            try:self._target_observation=self.target_observer.read()
            except Exception:
                self._target_observation={"status":"unavailable","items":[],"reason":"운영 대상 조회 실패. 이전 상태를 현재 상태로 표시하지 않습니다."}
            with self.store.transaction() as db:
                self.store.audit(db,user["name"],"target_inventory_refreshed",{"reason":why})
            return self.target_inventory(user)
        finally:self._target_lock.release()

    def network_check(self,user,doc):
        """Manual, admin-only check of an already saved row. CLI never enables this backend."""
        require(user,"apply")
        if set(doc)!={"target_key","base_revision","reason"}:
            raise ConsoleError("invalid_network_check","저장된 대상 키, 구성 버전, 점검 사유만 입력하세요.")
        key=doc["target_key"]
        revision=doc["base_revision"]
        why=reason(doc["reason"])
        if (not isinstance(key,str) or not 1<=len(key)<=180 or
                not key.startswith(("manual/","declared/production/")) or
                any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._/-" for c in key) or
                type(revision) is not int or not 3<=len(why)<=500):
            raise ConsoleError("invalid_network_check","대상 키·구성 버전·3~500자 점검 사유를 확인하세요.")
        # Refuse before resolving inventory or accessing DNS; default service cannot connect.
        if not self.live_enabled or self.network_probe_backend is None:
            with self.store.transaction() as db:
                self.store.audit(db,user["name"],"network_check_unavailable",
                                 {"revision":revision,"reason":"collector_origin_unverified"})
            raise ConsoleError("network_check_unavailable",
                               "수집기와 같은 네트워크 출발 위치를 검증할 수 없어 점검이 비활성입니다.",503)
        if not self._network_probe_lock.acquire(blocking=False):
            raise ConsoleError("network_check_busy","다른 점검이 진행 중입니다.",409)
        try:
            inventory=self.target_inventory(user)
            if inventory["revision"]!=revision:
                raise ConsoleError("revision_conflict","구성 버전이 바뀌었습니다. 목록을 새로고침하세요.",409)
            matches=[row for row in inventory["data"].get("items",[]) if row["key"]==key]
            if len(matches)!=1:
                raise ConsoleError("network_target_unavailable","점검할 수 있는 저장 대상이 아닙니다.",422)
            row=matches[0]
            valid_source=(row["source"]=="manual" and row.get("manual_target") is not None or
                          row["source"]=="declared" and inventory["data"].get("variant")=="production")
            if (not valid_source or not isinstance(row.get("host"),str) or
                    type(row.get("port")) is not int or not 1<=row["port"]<=65535):
                raise ConsoleError("network_target_unavailable","저장된 호스트와 포트를 확인할 수 없습니다.",422)
            from .network_probe import validate_host, ProbeInputError
            try:validate_host(row["host"])
            except ProbeInputError:
                raise ConsoleError("network_target_unavailable","등록된 호스트 이름이 점검 조건에 맞지 않습니다.",422) from None
            # The backend is test-injected only. Never accept host, port, CIDR or URL from HTTP.
            with self.store.transaction() as db:
                self.store.audit(db,user["name"],"network_check_requested",
                                 {"target_key":key,"revision":revision,"host":row["host"],
                                  "port":row["port"],"reason":why})
            try:
                from .network_probe import parse_worker_output
                returncode, stdout=self.network_probe_backend(row["host"],row["port"])
                probe=parse_worker_output(stdout,returncode=returncode,allow_cidrs=self.network_probe_cidrs)
            except Exception:
                from .network_probe import _result
                probe=_result("worker","WORKER_ERROR")
            # External file changes need not increment the SQLite revision.
            latest=self.target_inventory(user)
            current=[item for item in latest["data"].get("items",[]) if item["key"]==key]
            stale=(latest["revision"]!=revision or len(current)!=1 or
                   (current[0].get("host"),current[0].get("port"),current[0].get("source"))!=
                   (row["host"],row["port"],row["source"]))
            with self.store.transaction() as db:
                self.store.audit(db,user["name"],"network_check_completed",
                                 {"target_key":key,"revision":revision,"code":"RESULT_STALE" if stale else probe["code"],
                                  "address":None if stale else probe.get("address")})
            return {"enabled":True,"status":"unknown","target_key":key,"revision":revision,
                    "source":"출발 위치 동일성 미검증","same_as_collector":False,
                    "checked_at":probe["checked_at"],"probe":None if stale else probe,
                    "note":("점검 중 대상 구성이 변경되어 결과를 사용할 수 없습니다. 새로고침 후 다시 확인하세요." if stale else
                            "이 위치의 TCP 결과만 표시합니다. 실제 수집기 경로와 TLS·DB 로그인·SQL·수집은 미확인입니다.")}
        finally:
            self._network_probe_lock.release()

    def activities(self,user):
        require(user,"read")
        from . import diagnostic_catalog
        return diagnostic_catalog.state_section(self.repo)

    def activity(self,user,identifier):
        require(user,"read")
        from . import diagnostic_catalog
        try:
            result=diagnostic_catalog.detail(self.repo,identifier)
        except diagnostic_catalog.CatalogUnavailable:
            raise ConsoleError("catalog_unavailable","활동 목록 파일을 읽지 못했습니다. 배치와 형식을 확인하세요.",503) from None
        if result is None:
            raise ConsoleError("activity_not_found","해당 활동을 찾을 수 없습니다.",404)
        return result

    def activity_policies(self,user):
        require(user,"read")
        from . import activity_policies
        with self.store.transaction() as db:
            data=self.checked(activity_policies.read,self.repo);revision=self.store.revision(db)
        return {"revision":revision,"data":data}

    def daily_reporting(self,user):
        require(user,"read")
        from . import daily_reporting
        with self.store.transaction() as db:
            data=self.checked(daily_reporting.read,self.repo);revision=self.store.revision(db)
        return {"revision":revision,"data":data}

    def plan(self,section,payload):
        from . import collection,custom_scripts,settings,targets,ai_bridge,apply_config
        previous=None;plan={"live_supported":False,"requires_redeploy":False,"notes":["로컬 파일 저장만 수행합니다. 운영 환경은 변경하지 않습니다."]}
        if section=="daily_reporting":
            from . import daily_reporting
            files,previous,plan=daily_reporting.plan(self.repo,payload)
        elif section=="activity_policies":
            from . import activity_policies
            files,previous,plan=activity_policies.plan(self.repo,payload)
        elif section=="script_registration":
            if isinstance(payload,dict) and payload.get("engine")=="redis":
                # Valkey/Redis(INFO_FIELD 등록)는 SQL 계약과 분리된 전용 helper + 전용 게시 연결로만 처리한다.
                from . import publication,redis_registration
                files,previous,plan=redis_registration.plan(self.repo,payload)
                plan=publication.attach_registration(self.repo,plan,files)
            else:
                # SQL 4종: 사용 상태로 등록하면 그 엔진 하나를 게시하는 계획을 붙인다(저장 후 게시 버전 바인딩, publication.py).
                from . import publication,script_registration
                files,previous,plan=script_registration.plan(self.repo,payload)
                plan=publication.attach_sql_registration(self.repo,plan,files)
        elif section=="ai_thresholds":
            from . import ai_thresholds
            files,previous,plan=ai_thresholds.plan(self.repo,payload)
        elif section=="target_registration":
            from . import target_registration
            files,previous,plan=target_registration.plan(self.repo,payload)
        elif section=="target_exclusions":
            from . import target_exclusions
            files,previous,plan=target_exclusions.plan(self.repo,payload)
            from . import exclusion_publication
            plan=exclusion_publication.attach(self.repo,payload,files,plan)
        elif section=="environment":
            from . import environment,publication
            files,previous,plan=environment.plan(self.repo,payload)
            plan=publication.attach(self.repo,payload,files,plan)
            from . import discovery_publication
            plan=discovery_publication.attach(self.repo,payload,files,plan)
            # 엔진 수집 OFF/재포함은 기존 관리 job 제외/재포함까지 같은 승인으로 반영해야 하므로 scrape 게시를 결속한다.
            from . import exclusion_publication
            plan=exclusion_publication.attach_engine_scope(self.repo,payload,files,plan)
        elif section=="intervals":
            normalized=collection.validate(self.repo,payload);previous=collection.read(self.repo)
            previous={k:previous[k] for k in ("realtime","standard","deep","daily")}
            files=collection.build_changes(self.repo,payload);plan=apply_config.plan(self.repo,section,normalized)
        elif section=="scripts":
            custom_scripts.validate(self.repo,payload);row=custom_scripts.read_script(self.repo,payload["path"])
            previous={"path":row["path"],"content":row["content"]};files=custom_scripts.build_changes(self.repo,payload)
            plan=apply_config.plan(self.repo,section,payload)
        elif section=="settings":
            normalized=settings.validate(self.repo,payload);rows=self.setting_rows(settings.catalog(self.repo))
            previous={"values":{r["key"]:r["value"] for r in rows if r["key"] in normalized["values"]}}
            files=settings.build_changes(self.repo,payload);plan=apply_config.plan(self.repo,section,payload)
        elif section=="connections":
            previous=connections.read(self.repo);files=connections.plan(self.repo,payload)
        elif section=="policies":
            ai_bridge.validate_policy_change(self.repo,payload)
            rows=ai_bridge.policy_sections(self.repo)
            row=next((r for r in rows if r["engine"]==payload["engine"] and r["action"]==payload["action"]),None)
            if row is None:raise ConsoleError("invalid_policy","조치 정책을 찾을 수 없습니다.")
            previous={"engine":row["engine"],"action":row["action"],"mode":row["mode"]}
            plan=ai_bridge.plan_policy_change(self.repo,payload);files=plan["file_plans"]
            plan={**plan,"requires_redeploy":True,"live_supported":False}
        elif section=="targets":
            if not isinstance(payload,dict) or payload.get("operation") not in {"register","remove"}:raise ConsoleError("invalid_target_operation","등록 또는 삭제 작업이 필요합니다.")
            if payload["operation"]=="register":
                if set(payload)!={"operation","target"}:raise ConsoleError("invalid_target_operation","대상 등록 형식이 올바르지 않습니다.")
                plan=targets.plan_register(self.repo,payload["target"])
                previous={"operation":"remove","id":payload["target"]["id"]}
            else:
                if set(payload)!={"operation","id"}:raise ConsoleError("invalid_target_operation","대상 삭제 형식이 올바르지 않습니다.")
                current=next((r for r in targets.list_targets(self.repo) if r["id"]==payload["id"]),None)
                if current is None:raise ConsoleError("target_not_found","등록된 수동 대상을 찾을 수 없습니다.")
                previous=targets.rollback_payload(self.repo,payload["id"])
                plan=targets.plan_remove(self.repo,payload["id"])
            files=plan["file_plans"]
            plan={**plan,"live_supported":False,"requires_redeploy":True}
        else:raise ConsoleError("invalid_section","지원하지 않는 설정 영역입니다.")
        files=[f for f in files if f["before_text"]!=f["after_text"]]
        public_plan={k:v for k,v in plan.items() if k not in {"file_plans","files","payload"}}
        return files,previous,public_plan

    def draft(self,user,doc):
        require(user,"draft")
        if not isinstance(doc,dict) or set(doc)!={"section","payload","base_revision","reason"}:raise ConsoleError("invalid_change","변경 영역·내용·기준 버전·사유가 필요합니다.")
        why=reason(doc["reason"])
        if not isinstance(doc["section"],str) or doc["section"] not in SECTIONS:raise ConsoleError("invalid_section","지원하지 않는 설정 영역입니다.")
        if not isinstance(doc["payload"],dict):raise ConsoleError("invalid_payload","설정 객체가 필요합니다.")
        # 설치 마법사가 배포한 구성에 묶인 작업공간에서는 소비자가 없는 저장을 받지 않는다(binding.py).
        from . import binding
        binding.gate(self.repo,doc["section"],doc["payload"])
        files,previous,plan=self.checked(self.plan,doc["section"],doc["payload"])
        binding.gate_files(self.repo,files)
        return self.store.draft(user["name"],doc["section"],doc["payload"],doc["base_revision"],why,files,previous,plan)

    def get_change(self,user,identifier):
        require(user,"read")
        change=self.store.get(identifier)
        public=self.store.public(change)
        if change.get("live_status")=="published_pending":
            public["metric_observation"]=self._observe_change(change)
        return public

    def _metric_observation_key(self,change,health):
        from . import apply_config
        from .collection import read_text, safe_repo_path, sha256_text
        plan=change.get("plan") or {}
        result=change.get("deploy_result") or {}
        versions=result.get("versions") or []
        config=safe_repo_path(self.repo,"config.yaml")
        declared=sha256_text(read_text(config)) if config.is_file() else None
        sources=apply_config.plan_version(apply_config.source_bindings(self.repo,"postgresql"))
        scope=(health, self.live_enabled, getattr(health,"enabled",None),
               getattr(health,"endpoint_kind",None), getattr(health,"region",None),
               getattr(health,"workspace_id",None), getattr(health,"cluster_name",None),
               getattr(health,"prometheus_namespace",None), getattr(health,"prometheus_service",None),
               getattr(health,"prometheus_port",None), getattr(health,"prometheus_local_port",None),
               getattr(health,"prometheus_single_cluster",None))
        key=(change.get("id"), change.get("deploy_finished_at"), plan.get("engine"),
             plan.get("version"), plan.get("namespace"), (plan.get("publish") or {}).get("namespace"),
             tuple((v.get("engine"),v.get("version")) for v in versions if isinstance(v,dict)),
             scope, sources, declared)
        return key, getattr(health,"_client",None)

    def _observe_change(self,change):
        from .metric_observation import published_pg, unavailable_report
        health=self.health_backend if self.live_enabled else None
        try:
            if health is not None and health._gate():
                return unavailable_report("읽기 연결이 비활성 상태이거나 연결 범위를 확인할 수 없습니다")
            key,client=self._metric_observation_key(change,health)
        except Exception:
            return unavailable_report("관측 범위 또는 읽기 연결을 확인할 수 없습니다")
        if not self._metric_observation_lock.acquire(blocking=False):
            return unavailable_report("다른 관측 조회가 진행 중입니다")
        try:
            now=time.monotonic()
            cached=self._metric_observation_cache
            if (cached is not None and cached[0]==key and cached[1] is client
                    and now<self._metric_observation_next):
                return copy.deepcopy(cached[2])
            if now<self._metric_observation_next:
                return unavailable_report("관측 조회 제한(30초) 중이므로 범위가 다른 결과를 재사용하지 않습니다")
            self._metric_observation_next=now+30.0
            self._metric_observation_cache=None
            try:
                report=published_pg(self.repo,change,health)
            except Exception as exc:
                report=unavailable_report("관측 읽기에 실패했습니다 (%s)" % type(exc).__name__)
            try:
                if health is not None and health._gate():
                    return unavailable_report("읽기 연결이 비활성 상태이거나 연결 범위를 확인할 수 없습니다")
                after_key,after_client=self._metric_observation_key(change,health)
                if after_key!=key or (client is not None and after_client is not client):
                    return unavailable_report("관측 중 게시 소스 또는 연결 범위가 변경됐습니다")
                self._metric_observation_cache=(after_key,after_client,copy.deepcopy(report))
                return copy.deepcopy(report)
            except Exception:
                return unavailable_report("관측 중 게시 소스 또는 연결 범위를 확인할 수 없습니다")
            finally:
                self._metric_observation_next=max(self._metric_observation_next,time.monotonic()+30.0)
        finally:
            self._metric_observation_lock.release()

    def approve(self,user,identifier,doc):
        require(user,"approve")
        if set(doc)!={"reason"}:raise ConsoleError("invalid_request","승인 사유만 입력하세요.")
        why=reason(doc.get("reason"))
        change=self.store.get(identifier)
        # A stale revision is reported by the store itself; only a current draft is revalidated.
        if change["section"]=="daily_reporting" and change["status"]=="draft" and change["base_revision"]==self.store.revision():
            self._revalidate(change)
        return self.store.approve(identifier,user["name"],why)

    def _revalidate(self,change):
        files,_,current_plan=self.checked(self.plan,change["section"],change["payload"])
        if change["section"] in {"scripts","environment","policies","target_registration","target_exclusions","ai_thresholds","script_registration","activity_policies","daily_reporting"} and current_plan!=change.get("plan"):
            raise ConsoleError("plan_changed","승인 후 설정 소스 또는 실행 계획이 달라졌습니다. 새 초안을 작성하세요.",409)
        fields=("path","before_text","after_text")
        expected=[{k:f[k] for k in fields} for f in change["files"]]
        actual=[{k:f[k] for k in fields} for f in files]
        if actual!=expected:raise ConsoleError("plan_changed","승인된 변경 계획과 현재 검증 결과가 다릅니다. 새 초안을 작성하세요.",409)

    def apply(self,user,identifier,doc):
        require(user,"apply")
        if set(doc)!={"reason"}:raise ConsoleError("invalid_request","적용 사유만 입력하세요.")
        return self.store.apply(identifier,user["name"],reason(doc.get("reason")),self._revalidate)

    def deploy(self,user,identifier,doc):
        require(user,"apply")
        if set(doc)!={"reason"}:raise ConsoleError("invalid_request","운영 반영 사유만 입력하세요.")
        why=reason(doc.get("reason"))
        if not self.live_writes_enabled or self.runner is None:
            raise ConsoleError("live_writes_disabled","운영 반영은 비활성 상태입니다. 별도 운영 승인 후 서버 실행 옵션으로 활성화해야 합니다.",403)
        from . import apply_config
        current=self.store.get(identifier)
        if current["section"] in {"intervals","scripts","settings"}:
            plan=self.checked(apply_config.plan,self.repo,current["section"],current["payload"])
            if current["section"]=="scripts":
                if not current.get("plan",{}).get("source_bindings") or plan!=current["plan"]:
                    raise ConsoleError("plan_changed","승인된 엔진 전체 게시 소스와 현재 소스가 다릅니다. 운영 반영을 중단합니다.",409)
                plan=current["plan"]
            execute=lambda:apply_config.execute(plan,self.runner,confirm=True)
        elif current["section"]=="policies":
            execute=lambda:{"status":"requires_redeploy","notes":["AI 실행 환경에 승인된 정책 파일을 배포해야 합니다. 콘솔은 실행 환경 전체를 자동 재배포하지 않습니다."]}
        elif current["section"]=="connections":
            execute=lambda:{"status":"not_executed","notes":["연결 주소는 로컬에만 저장됐습니다. 외부 URL의 가용성이나 AWS 권한은 검증하지 않았습니다."]}
        elif current["section"]=="target_registration":
            from . import target_publication
            execute=lambda:target_publication.execute(self.repo,current,self.runner)
        elif current["section"]=="target_exclusions":
            from . import exclusion_publication
            execute=lambda:exclusion_publication.execute(self.repo,current,self.runner)
        elif current["section"]=="environment" and current["payload"].get("kind") in {"monitoring","scope"}:
            from . import discovery_publication
            if (current.get("plan") or {}).get("scrape_publish"):
                # 엔진 수집 OFF/재포함: 자동 발견 게시 뒤 결속된 scrape 게시를 이어서 실행한다(exclusion_publication.execute_engine_scope).
                from . import exclusion_publication
                execute=lambda:exclusion_publication.execute_engine_scope(
                    self.repo,current,self.runner,lambda:discovery_publication.execute(self.repo,current,self.runner))
            else:
                execute=lambda:discovery_publication.execute(self.repo,current,self.runner)
        elif current["section"] in {"environment","script_registration"} and (current.get("plan") or {}).get("publish"):
            # 수집 주기·수집 스크립트 배치, Redis INFO_FIELD 등록, 사용 상태 SQL 등록: 저장된 구성을 엔진 단위로 게시한다(publication.py).
            # 사용 안 함 SQL 등록의 plan 에는 publish 가 없으므로 아래 else(deployment_plan_required)로 계속 거절된다.
            from . import publication
            execute=lambda:publication.execute(self.repo,current,self.runner)
        elif current["section"]=="daily_reporting" and (
                (current.get("plan") or {}).get("publish") or any(
                    ((current.get("plan") or {}).get("sns") or {}).get(key)
                    for key in ("subscribe","unsubscribe_managed"))):
            from . import daily_reporting
            execute=lambda:daily_reporting.deploy(self.repo,current,self.runner,principal=user.get("verified_email"))
        else:
            raise ConsoleError("deployment_plan_required","이 영역은 검토된 대상별 배포 절차를 사용하세요.",409)
        self.store.begin_deploy(identifier,user["name"],why)
        try:
            result=execute()
            result=json.loads(json.dumps(result,ensure_ascii=False,allow_nan=False))
            for group in ("steps","readback"):
                for step in result.get(group,[]):
                    step.pop("stdout_tail",None);step.pop("stderr_tail",None)
        except Exception:
            result={"status":"failed","notes":["운영 반영 또는 읽기 검증 실패. 실제 상태를 확인하기 전 자동 재시도하지 마세요."]}
        return self.store.finish_deploy(identifier,user["name"],result)

    def rollback(self,user,identifier,doc):
        require(user,"draft")
        if set(doc)!={"reason","base_revision"}:raise ConsoleError("invalid_request","복원 사유와 현재 버전이 필요합니다.")
        c=self.store.get(identifier)
        if c["status"]!="saved_local" or c.get("previous_payload") is None:raise ConsoleError("rollback_unavailable","로컬 저장 완료된 변경만 복원 초안을 만들 수 있습니다.",409)
        for f in c["files"]:
            from .store import safe_path
            p=safe_path(self.repo,f["path"])
            if not p.exists() or p.read_text(encoding="utf8")!=f["after_text"]:raise ConsoleError("rollback_conflict","후속 파일 변경이 있어 자동 복원 초안을 만들 수 없습니다.",409)
        payload=c["previous_payload"]
        if c["section"]=="daily_reporting":
            from . import daily_reporting
            payload={**payload,"source_hash":self.checked(daily_reporting.current_hash,self.repo)}
        elif c["section"]=="activity_policies":
            # The saved record includes the internal policy_action; the external draft accepts only public keys.
            from . import activity_policies
            payload={key:value for key,value in payload.items() if key in activity_policies.RECORD_KEYS}
            payload["source_hash"]=self.checked(activity_policies.current_hash,self.repo)
        elif c["section"]=="script_registration" and isinstance(payload,dict) and payload.get("engine")=="redis":
            # Redis 등록의 되돌림 초안도 현재 Redis 게시 소스 해시로 판정한다(SQL 등록은 previous 가 없어 이 경로에 오지 않는다).
            from . import redis_registration
            payload={**payload,"source_hash":self.checked(redis_registration.current_hash,self.repo)}
        return self.draft(user,{"section":c["section"],"payload":payload,"base_revision":doc["base_revision"],"reason":reason(doc["reason"])})

    def refresh(self,user,doc):
        require(user,"refresh")
        if set(doc)!={"reason"}:raise ConsoleError("invalid_request","조회 사유만 입력하세요.")
        why=reason(doc.get("reason"))
        if not self._refresh_lock.acquire(blocking=False):raise ConsoleError("refresh_running","이미 상태를 조회하고 있습니다.",409)
        try:
            self._usage=self.usage_reader.read()
            if self.live_enabled and self.execution_reader:
                try:self._executions=self.execution_reader()
                except Exception:self._executions={"status":"unavailable","updated_at":None,"items":[],"reason":"실행 기록 조회 실패"}
            with self.store.transaction() as db:self.store.audit(db,user["name"],"observations_refreshed",{"reason":why,"live_enabled":self.live_enabled})
            return self.state(user)
        finally:self._refresh_lock.release()

    def dashboard_link(self,user,query):
        require(user,"read")
        if set(query)-{"index","target","from","to"} or any(len(v)!=1 for v in query.values()):raise ConsoleError("invalid_query","대시보드 연결 인자가 올바르지 않습니다.")
        try:index=int(query.get("index",["0"])[0]);rows=connections.read(self.repo)["grafana_dashboards"]
        except (ValueError,TypeError):raise ConsoleError("invalid_dashboard","대시보드 번호를 확인하세요.") from None
        if not 0<=index<len(rows):raise ConsoleError("invalid_dashboard","등록한 대시보드를 선택하세요.")
        return {"url":connections.dashboard_link(rows[index],query.get("target",[""])[0],query.get("from",["now-1h"])[0],query.get("to",["now"])[0])}

    def execution_approvals(self,user):
        require(user,"read")
        if not self.live_enabled or self.execution_backend is None:
            return {"status":"unavailable","items":[],"updated_at":None,"reason":"운영 승인 테이블 연결 전입니다."}
        from urllib.parse import quote
        result=self.checked(self.execution_backend.approvals)
        result=json.loads(json.dumps(result,ensure_ascii=False,allow_nan=False))
        if result.get("truncated"):result["status"]="partial"
        for item in result.get("items",[]):
            item["id"]=item.get("request_id")
            item["summary"]=item.get("evidence_summary") or item.get("reason") or ""
            item.pop("approve_url",None);item.pop("deny_url",None)
            if self.live_writes_enabled and item.get("approvable") and item.get("request_id"):
                base="/api/execution-approvals/"+quote(item["request_id"],safe="")
                item["approve_url"]=base+"/approve";item["deny_url"]=base+"/deny"
        return result

    def execution_decision(self,user,identifier,action,doc):
        require(user,"approve")
        if not self.live_enabled or not self.live_writes_enabled or self.execution_backend is None:
            raise ConsoleError("live_writes_disabled","실행 승인은 운영 조회·쓰기 활성화와 승인 테이블 연결이 필요합니다.",403)
        if action not in {"approve","deny"} or set(doc)!={"reason","expected_params_hash","expected_action","expected_target"}:
            raise ConsoleError("invalid_approval","대상·조치·파라미터 해시와 사유가 필요합니다.")
        why=reason(doc["reason"])
        if len(why)<4:raise ConsoleError("reason_required","승인 사유는 4자 이상 입력하세요.")
        for key in ("expected_params_hash","expected_action","expected_target"):
            if not isinstance(doc[key],str) or not 1<=len(doc[key])<=1000:
                raise ConsoleError("invalid_approval","대상·조치·파라미터 해시를 확인하세요.")
        details={"request_id":identifier,"action":action,"target":doc["expected_target"],"proposed_action":doc["expected_action"],"params_hash":doc["expected_params_hash"],"reason":why}
        with self.store.transaction() as db:self.store.audit(db,user["name"],"execution_decision_requested",details)
        try:
            result=self.checked(getattr(self.execution_backend,action),request_id=identifier,actor=user["name"],actor_role=user["role"],**{**doc,"reason":why})
            if result.get("status_confirmed") is not True or result.get("status")!={"approve":"approved","deny":"denied"}[action]:
                raise ConsoleError("approval_unconfirmed","승인 상태가 확인되지 않았습니다. 실제 기록을 다시 조회하세요.",409)
        except Exception:
            with self.store.transaction() as db:self.store.audit(db,user["name"],"execution_decision_unconfirmed",details)
            raise
        with self.store.transaction() as db:self.store.audit(db,user["name"],"execution_decision_confirmed",{**details,"status":result["status"]})
        return {"request_id":identifier,"status":result["status"],"status_confirmed":True,"executed":False,"note":"승인 상태만 변경했습니다. 실제 조치 실행·완료를 의미하지 않습니다."}

    def diagnosis_state(self,user):
        require(user,"read")
        backend=self.diagnosis_backend
        return {"configured":backend is not None and self.live_enabled, "report_only":True,
                "targets":backend.targets() if backend else [],
                "history":self.store.diagnoses(),
                "note":"최신 수집 지표에 근거한 읽기 전용 분석입니다. SQL·DB 조치는 실행하지 않습니다."}

    def _managed_inventory(self):
        """콘솔 등록부에서 모집단(id,engine)만 읽는다. 실패하면 모집단 미선언으로 둔다."""
        try:
            from . import targets as targets_api
            rows=targets_api.list_targets(self.repo)
        except Exception:
            return None
        if not isinstance(rows,list):return None
        inventory=[]
        for row in rows:
            if not isinstance(row,dict):continue
            identifier=row.get("id");engine=row.get("engine")
            if isinstance(identifier,str) and isinstance(engine,str):
                inventory.append({"id":identifier,"engine":engine})
        return inventory or None

    def diagnose(self,user,doc):
        require(user,"refresh")
        keys=set(doc)
        if keys=={"target_id","question"}:
            scope="target"
        elif keys in ({"scope","engine","question"},{"scope","engine","question","condition"}) and doc.get("scope")=="fleet":
            scope="fleet"
        else:
            raise ConsoleError("invalid_diagnosis","대상과 질문만 지정하세요.")
        if not self.live_enabled or self.diagnosis_backend is None:
            raise ConsoleError("diagnosis_unconfigured","진단 연결 설정을 확인하세요. 설치와 실제 AI 호출 성공은 별개입니다.",503)
        if not isinstance(doc["question"],str) or not 1<=len(doc["question"].strip())<=2000:
            raise ConsoleError("invalid_diagnosis","질문은 1~2000자로 입력하세요.")
        if scope=="target" and not isinstance(doc["target_id"],str):
            raise ConsoleError("invalid_diagnosis","질문은 1~2000자로 입력하세요.")
        if scope=="fleet":
            if not isinstance(doc["engine"],str):
                raise ConsoleError("invalid_diagnosis","engine 은 all 또는 지원 엔진 이름으로 지정하세요.")
            condition=doc.get("condition")
            if condition is not None and not isinstance(condition,dict):
                raise ConsoleError("invalid_diagnosis","condition 은 {id, threshold} 형식이어야 합니다.")
        try:
            if scope=="fleet":
                result=self.diagnosis_backend.diagnose_fleet(doc["question"],engine=doc["engine"],
                                                             condition=doc.get("condition"),
                                                             inventory=self._managed_inventory())
            else:
                result=self.diagnosis_backend.diagnose(doc["target_id"],doc["question"])
        except BusyError:
            raise ConsoleError("diagnosis_busy","다른 진단이 진행 중입니다. 완료 후 다시 요청하세요.",409) from None
        except RateLimitError:
            raise ConsoleError("diagnosis_rate_limit","진단 요청 한도를 초과했습니다. 잠시 후 다시 요청하세요.",429) from None
        except UnknownTargetError:
            raise ConsoleError("diagnosis_target_unknown","등록된 진단 대상을 선택하세요.",404) from None
        except ConfigError:
            raise ConsoleError("diagnosis_unconfigured","서버의 진단 연결 설정을 확인하세요.",503) from None
        except ValueError:
            raise ConsoleError("diagnosis_refused","대상 또는 진단 요청이 허용되지 않습니다.",400) from None
        except Exception:
            raise ConsoleError("diagnosis_failed","데이터 조회 또는 모델 호출 실패입니다. 권한·수집 상태·모델 가용성을 확인하세요.",502) from None
        try:
            if not isinstance(result,dict):
                raise ValueError("diagnosis result must be an object")
            raw=json.dumps(result,ensure_ascii=False,allow_nan=False)
            if json.loads(raw)!=result:
                raise ValueError("diagnosis result changes shape when serialized")
        except (ValueError,TypeError,OverflowError,RecursionError):
            raise ConsoleError("diagnosis_invalid_result","진단 결과의 형식 또는 수치가 올바르지 않아 저장하지 않았습니다.",502) from None
        if scope=="fleet":
            criteria=result.get("criteria") if isinstance(result.get("criteria"),dict) else {}
            return self.store.save_diagnosis(user["name"],None,doc["question"],result,
                                             scope="fleet",condition_id=criteria.get("condition_id"))
        return self.store.save_diagnosis(user["name"],doc["target_id"],doc["question"],result)
