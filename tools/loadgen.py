#!/usr/bin/env python3
"""Scenario 07 (lock blocking chain) load launcher for an existing EKS load generator. Standard library only. No Secret reads."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
NS = 'workshop-load'
LABEL = 'dbops-loadgen-run'
DEPLOY = {'mysql': 'mysql-load-generator', 'postgresql': 'postgresql-load-generator'}
ENV_ALLOWED = {'MYSQL_HOST','MYSQL_PORT','MYSQL_USER','MYSQL_PWD','PGHOST','PGPORT','PGUSER',
 'PGPASSWORD','PGDATABASE','PG_LOADGEN_PASSWORD','WORKSHOP_ENABLED_CASES','WORKSHOP_CONN_COUNT',
 'WORKSHOP_STORAGE_CAP_MB','WORKSHOP_STATE_DIR','PG12_METRICS_ENABLED','LOADGEN_MODE',
 'WS12_RPT_PASSWORD','WS12_SVC_PASSWORD','LOADGEN_MAX_RESTARTS','LOADGEN_HEARTBEAT_EVERY',
 'LOADGEN_STATUS_DIR','LOADGEN_EVIDENCE_MAX_AGE','LOADGEN_READY_GRACE','LOADGEN_HEALTH_INTERVAL',
 'LOADGEN_TOPUP_CHUNK','LOADGEN_TOPUP_MAX_ITER'}
class Error(Exception): pass

def require(ok, message):
    if not ok: raise Error(message)

def run(args, obj=None):
    run_args = [args]  # the single positional argument: the caller's exec-form argv list (shell=False)
    p = subprocess.run(*run_args, input=json.dumps(obj) if obj is not None else None,
                       text=True, capture_output=True, timeout=240)
    if p.returncode:
        # Command stderr can contain literal env data. Do not echo arbitrary API responses.
        raise Error(f'{args[0]} {args[1]} 실패(rc={p.returncode}). 권한/컨텍스트/대상 상태를 확인하세요.')
    return p.stdout

def k(context, *args, obj=None):
    return run(['kubectl','--context',context,'-n',NS,*args], obj)

def get(context, kind, name=None):
    args = ['get',kind] + ([name] if name else []) + ['-o','json']
    return json.loads(k(context,*args))

def digest(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def identity(a):
    require(re.fullmatch(r'[0-9]{12}',a.account), '12자리 AWS 계정 필요')
    sts=json.loads(run(['aws','sts','get-caller-identity','--output','json']))
    require(sts['Account']==a.account, '현재 AWS 계정 불일치')
    c=json.loads(run(['aws','eks','describe-cluster','--name',a.cluster,'--region',a.region,'--output','json']))['cluster']
    require(c['arn'].split(':')[4]==a.account and c['status']=='ACTIVE','EKS 계정/상태 불일치')
    conf=json.loads(run(['kubectl','--context',a.context,'config','view','--minify','-o','json']))
    require(len(conf['clusters'])==1 and conf['clusters'][0]['cluster']['server']==c['endpoint'],
            'kubectl 컨텍스트가 지정한 EKS와 다름. 도구가 kubeconfig를 바꾸지는 않습니다.')
    require(not conf['clusters'][0]['cluster'].get('insecure-skip-tls-verify'), 'TLS 검증 해제 컨텍스트 거부')
    return c['arn']

def cases(raw):
    # 07 is the only scenario this repository ships.
    tokens=[s for s in re.split(r'[,\s]+',raw.strip()) if s]
    require(tokens,'빈 케이스 거부')
    require(all(s.isdigit() and int(s)==7 for s in tokens), 'cases는 07만 지원합니다')
    return ['07']

def envmap(container):
    require(not container.get('envFrom'), 'envFrom은 내용이 불명확하여 거부합니다')
    out={}
    for e in container.get('env',[]):
        n=e['name']; require(n in ENV_ALLOWED and n not in out, '지원하지 않거나 중복된 환경변수: '+n)
        if 'valueFrom' in e:
            ref=e['valueFrom'].get('secretKeyRef')
            require(ref and set(e['valueFrom'])=={'secretKeyRef'} and ref.get('name') and ref.get('key'), 'Secret 참조만 재사용 가능')
        else:
            require(not any(x in n for x in ('PASSWORD','PWD')), '평문 비밀번호 환경변수는 거부합니다')
            require(isinstance(e.get('value'),str) and not re.search(r'__[A-Z_]+__',e['value']), '미치환 환경변수: '+n)
        out[n]=copy.deepcopy(e)
    return out

def putenv(container, updates):
    es=envmap(container)
    es.update({n:{'name':n,'value':str(v)} for n,v in updates.items()})
    container['env']=list(es.values())

def source_files():
    result={}
    for d, pattern in [('load-generator','*.sh'),('mysql','*.sql'),('postgresql','*.sql')]:
        # 점(.)으로 시작하는 파일은 원본이 아니다 (macOS 가 tar·zip 에 끼워 넣는 ._* 등)
        fs=sorted(f for f in (ROOT/'workshop-scenarios'/d).glob(pattern) if not f.name.startswith('.'))
        require(fs, '소스 파일 누락: '+d)
        result[d]={f.name:f.read_text(encoding='utf-8') for f in fs}
    for f in sorted(f for f in (ROOT/'tools').glob('*.sh') if not f.name.startswith('.')):
        result['load-generator'][f.name]=f.read_text(encoding='utf-8')
    require('run-bounded.sh' in result['load-generator'], '유한 실행 wrapper 누락')
    # MySQL 부하 클라이언트(dbops-mysql.py + 해시 고정 PyMySQL 요구사항)는 Job 의 loadgen-scripts ConfigMap 으로만 주입한다.
    for name in ('dbops-mysql.py','requirements-mysql.txt'):
        f=ROOT/'scripts'/name
        require(f.is_file(), 'MySQL 부하 클라이언트 파일 누락: scripts/'+name)
        result['load-generator'][name]=f.read_text(encoding='utf-8')
    for d,data in result.items(): require(len(json.dumps(data).encode())<900000, 'ConfigMap 크기 초과: '+d)
    return result

def build(a, dep, files, rid):
    selected=cases(a.cases)
    require(180<=a.seconds<=1800, '실행시간 180..1800초만 허용')
    require(dep['metadata']['name']==DEPLOY[a.engine] and dep['metadata']['namespace']==NS,'Deployment 불일치')
    require(not dep['metadata'].get('deletionTimestamp'),'삭제 중 Deployment')
    spec=copy.deepcopy(dep['spec']['template']['spec'])
    require(not any(spec.get(x) for x in ['hostNetwork','hostPID','hostIPC','ephemeralContainers']), 'host 공유/임시 컨테이너 거부')
    require(len(spec.get('containers',[]))==1 and spec['containers'][0]['name']=='loadgen','기존 loadgen 단일 컨테이너만 지원')
    container=spec['containers'][0]
    es=envmap(container)
    hostvar='MYSQL_HOST' if a.engine=='mysql' else 'PGHOST'
    require(hostvar in es and es[hostvar].get('value'), 'DB주소 리터럴 없음')
    host=es[hostvar]['value']
    require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]+',host) is not None,'DB주소 형식 오류')
    pw='MYSQL_PWD' if a.engine=='mysql' else 'PGPASSWORD'
    require(pw in es and 'valueFrom' in es[pw],'비밀번호 Secret 참조 없음')
    if a.engine=='postgresql':
        require(es.get('PGUSER',{}).get('value')=='workshop_loadgen','PG 부하는 workshop_loadgen 전용 역할만 허용')
    volume_names={v['name'] for v in spec.get('volumes',[])}
    expected={'loadgen-scripts','scenario-sql'} | ({'workshop-state'} if a.engine=='postgresql' else set())
    require(volume_names==expected, '예상하지 못한 볼륨 구성. 자동 변환하지 않습니다')
    require(set(dep['spec']['selector'])=={'matchLabels'} and dep['spec']['selector']['matchLabels'], '복합 Deployment selector는 지원하지 않습니다')
    updates={'WORKSHOP_ENABLED_CASES':' '.join(selected),'LOADGEN_MODE':'load',
      'LOADGEN_STATUS_DIR':'/tmp/loadgen-status','LOADGEN_MAX_RESTARTS':'1',
      'LOADGEN_HEARTBEAT_EVERY':'1','LOADGEN_HEALTH_INTERVAL':'10',
      'LOADGEN_EVIDENCE_MAX_AGE':'300','LOADGEN_READY_GRACE':'180'}
    putenv(container,updates)
    # wrapper variables are generated, never copied from the source deployment.
    container['env'] += [{'name':'LOADGEN_SECONDS','value':str(a.seconds)},
      {'name':'LOADGEN_ENGINE','value':a.engine}]
    container['command']=['/bin/bash','/loadgen/run-bounded.sh']
    container.pop('args',None)
    for key in ['livenessProbe','startupProbe','lifecycle']:
        require(key not in container, '재시작/종료 hook이 있는 원본은 수동 검토 필요: '+key)
    container['readinessProbe']={'exec':{'command':['/bin/bash','-c',"grep -q '^OK ' /tmp/loadgen-status/health"]},
      'initialDelaySeconds':15,'periodSeconds':10,'timeoutSeconds':5,'failureThreshold':1}
    inits=spec.get('initContainers',[])
    if a.engine=='postgresql':
        require(len(inits)==1 and inits[0]['name']=='pg-workshop-preparation','PG 관리자 init 계약 불일치')
        init=inits[0]; ies=envmap(init)
        require(ies.get('PGHOST',{}).get('value')==host,'PG init과 부하 DB 주소 불일치')
        require('valueFrom' in ies.get('PGPASSWORD',{}) and 'valueFrom' in ies.get('PG_LOADGEN_PASSWORD',{}),'PG init Secret 누락')
        require(ies['PG_LOADGEN_PASSWORD']['valueFrom']==es['PGPASSWORD']['valueFrom'],'PG init/load 비밀번호 참조 불일치')
        putenv(init, {'WORKSHOP_ENABLED_CASES':' '.join(selected)})
        init['command']=['/bin/bash','/loadgen/pg-loadgen-init.sh'];init.pop('args',None)
    else: require(not inits,'MySQL initContainer는 자동 변환 불가')
    for c in [container,*inits]:
        require(not c.get('securityContext',{}).get('privileged'),'privileged 컨테이너 거부')
        mounts={m['name']:m for m in c.get('volumeMounts',[])}
        require(set(mounts)<=expected and mounts.get('loadgen-scripts',{}).get('mountPath')=='/loadgen','볼륨 마운트 계약 불일치')
        require(not any('subPath' in m or 'subPathExpr' in m for m in mounts.values()),'부분 마운트 거부')
    require({m['name']:m for m in container['volumeMounts']}.get('scenario-sql',{}).get('mountPath')=='/scenarios','SQL 경로 계약 불일치')
    names={d:f'{rid}-{suffix}' for d,suffix in [('load-generator','scripts'),(a.engine,'sql')]}
    spec['volumes']=[{'name':'loadgen-scripts','configMap':{'name':names['load-generator'],'defaultMode':365}},
      {'name':'scenario-sql','configMap':{'name':names[a.engine]}}]
    if a.engine=='postgresql': spec['volumes'].append({'name':'workshop-state','emptyDir':{}})
    spec['restartPolicy']='Never'; spec['automountServiceAccountToken']=False
    spec['terminationGracePeriodSeconds']=60
    objects=[]
    for d,name in names.items():
        objects.append({'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':name,'namespace':NS,'labels':{LABEL:rid}},
                        'immutable':True,'data':files[d]})
    podlabels=copy.deepcopy(dep['spec']['template'].get('metadata',{}).get('labels',{}))
    require(LABEL not in podlabels,'원본 Pod에 이미 실행 라벨이 있습니다')
    podlabels[LABEL]=rid
    objects.append({'apiVersion':'batch/v1','kind':'Job','metadata':{'name':rid,'namespace':NS,'labels':{LABEL:rid}},
      'spec':{'backoffLimit':0,'activeDeadlineSeconds':a.seconds+600,'parallelism':1,'completions':1,
              'template':{'metadata':{'labels':podlabels},'spec':spec}}})
    return {'version':1,'run':rid,'engine':a.engine,'account':a.account,'cluster':a.cluster,'region':a.region,
      'context':a.context,'host':host,'cases':selected,'seconds':a.seconds,'deployment':DEPLOY[a.engine],
      'deployment_uid':dep['metadata']['uid'],'deployment_resource_version':dep['metadata']['resourceVersion'],
      'deployment_spec_hash':digest(dep['spec']),'original_replicas':dep['spec'].get('replicas',1),
      'selector':','.join(f'{n}={v}' for n,v in sorted(dep['spec']['selector']['matchLabels'].items())),
      'source_hash':digest(files),'objects':objects}

def safe_state(path):
    p=json.loads((path/'plan.json').read_text(encoding='utf-8'))
    require((path/'PLAN.sha256').read_text().strip()==digest(p),'저장된 plan 해시 불일치')
    require(re.fullmatch(r'dbops-lg-[0-9a-f]{12}',p['run']) is not None,'잘못된 실행 ID')
    require(p['engine'] in DEPLOY and p['deployment']==DEPLOY[p['engine']],'잘못된 Deployment')
    return p

def save(path,name,data):
    text=data if isinstance(data,str) else json.dumps(data,ensure_ascii=False,indent=2)+'\n'
    dest=path/name
    tmp=path/(name+'.'+uuid.uuid4().hex+'.tmp')
    with tmp.open('w',encoding='utf-8',newline='\n') as f:
        f.write(text);f.flush();os.fsync(f.fileno())
    os.chmod(tmp,0o600)
    os.replace(tmp,dest)

def verify_live(p, require_unchanged=False):
    identity(argparse.Namespace(**p))
    d=get(p['context'],'deployment',p['deployment'])
    require(d['metadata']['uid']==p['deployment_uid'],'Deployment가 교체됨, 자동 작업 거부')
    if require_unchanged:
        require(d['metadata']['resourceVersion']==p['deployment_resource_version'] and digest(d['spec'])==p['deployment_spec_hash'],
                '계획 이후 Deployment가 바뀜. 새 디렉터리에서 plan을 다시 생성하세요')
    return d

def no_competitors(p):
    for h in get(p['context'],'hpa')['items']:
        target=h['spec']['scaleTargetRef']
        require(not(target['kind']=='Deployment' and target['name']==p['deployment']),'대상 Deployment HPA 발견, 피어와 먼저 조정하세요')
    for j in get(p['context'],'jobs')['items']:
        terminal=any(c.get('status')=='True' and c['type'] in ('Complete','Failed') for c in j.get('status',{}).get('conditions',[]))
        require(terminal,'workshop-load에 미종료 Job 발견. 중복 부하/시드를 피하려고 거부합니다: '+j['metadata']['name'])
    # 앞선 실행이 stop 없이 끝나면(시간 종료 포함) 실행 잠금이 남는다. 그대로 두면 start 가 이유 없이 실패한다.
    lock='dbops-loadgen-lock-'+p['engine']
    found=k(p['context'],'get','configmap',lock,'--ignore-not-found','-o','json').strip()
    if found:
        owner=(json.loads(found).get('data') or {}).get('run','?')
        require(False,'이전 실행('+owner+')의 잠금 '+lock+' 이 남아 있습니다. 그 실행의 state 로 stop 을 실행하세요. '
                'state 가 없고 그 Job 이 끝났다면: kubectl -n '+NS+' delete job,configmap -l '+LABEL+'='+owner+' 후 다시 plan 하세요.')

def wait_pods_gone(p, selector):
    pods=json.loads(k(p['context'],'get','pods','-l',selector,'-o','json'))['items']
    if pods:
        k(p['context'],'wait','--for=delete','pods','-l',selector,'--timeout=180s')
    remaining=json.loads(k(p['context'],'get','pods','-l',selector,'-o','json'))['items']
    require(not remaining,'Pod가 남아 있습니다. 후속 자원 생성/삭제를 중단합니다')

def preview(p):
    print(json.dumps({n:p[n] for n in ['run','account','cluster','context','engine','host','cases','seconds','original_replicas']},ensure_ascii=False,indent=2))
    print('변경: 선택 엔진 기존 Deployment replicas=0, 전용 ConfigMap 2개 + 유한 Job 1개 + 실행잠금 1개.')
    print('DB: 선택 workshop 스키마/샘플행 준비 후 부하 SQL. PG는 관리자 init 역할/권한 준비 포함.')
    print('미변경: Secret값, 기존 템플릿/ConfigMap, 플랫폼. 종료 후 기존 replicas 자동 복구 없음.')

def start(p,path,a):
    verify_live(p,True); no_competitors(p)
    require(digest(source_files())==p['source_hash'],'plan 이후 실행 소스가 변경됨')
    require(a.confirm_db==p['host'],'--confirm-db는 plan의 DB 주소와 정확히 일치해야 합니다')
    preview(p)
    require(input('이 DB가 실습 전용임을 확인했다면 RUN-WORKSHOP 입력: ').strip()=='RUN-WORKSHOP','사용자 취소')
    require(not (path/'started.json').exists(),'이미 시도한 실행입니다. inspect/stop으로 확인하세요')
    lock={'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':'dbops-loadgen-lock-'+p['engine'],'namespace':NS,'labels':{LABEL:p['run']}},'data':{'run':p['run']}}
    for obj in [lock,*p['objects']]:
        k(p['context'],'create','--dry-run=server','-f','-','-o','name',obj=obj)
    receipt={'run':p['run'],'phase':'intent','resources':[]}
    save(path,'started.json',receipt)
    def create(obj):
        result=json.loads(k(p['context'],'create','-f','-','-o','json',obj=obj))
        receipt['resources'].append({'kind':obj['kind'].lower(),'name':obj['metadata']['name'],'uid':result['metadata']['uid']})
        save(path,'started.json',receipt)
    create(lock)
    patch=[{'op':'test','path':'/metadata/resourceVersion','value':p['deployment_resource_version']},
           {'op':'replace','path':'/spec/replicas','value':0}]
    k(p['context'],'patch','deployment',p['deployment'],'--type=json','-p',json.dumps(patch))
    receipt['phase']='old-deployment-stopped';save(path,'started.json',receipt)
    wait_pods_gone(p,p['selector'])
    current=verify_live(p)
    require(current['spec'].get('replicas',1)==0,'기존 Deployment가 다시 켜졌습니다. 자동 진행하지 않습니다')
    before=copy.deepcopy(current['spec']);before['replicas']=p['original_replicas']
    require(digest(before)==p['deployment_spec_hash'],'중지 도중 Deployment 설정 변경 감지')
    for obj in p['objects']: create(obj)
    receipt['phase']='job-created';save(path,'started.json',receipt)
    print('시작 요청 완료. 이는 실제 부하 성공 증거가 아닙니다. inspect로 로그와 health를 확인하세요.')

def inspect(p,path):
    identity(argparse.Namespace(**p))
    podlist=json.loads(k(p['context'],'get','pods','-l',LABEL+'='+p['run'],'-o','json'))
    summary=[]
    for pod in podlist['items']:
        name=pod['metadata']['name'];status=pod.get('status',{})
        summary.append({'pod':name,'ip':status.get('podIP'),'phase':status.get('phase'),'status':status.get('containerStatuses',[]),'init':status.get('initContainerStatuses',[])})
        for cn in ['pg-workshop-preparation','loadgen'] if p['engine']=='postgresql' else ['loadgen']:
            try: text=k(p['context'],'logs',name,'-c',cn,'--timestamps','--tail=500')
            except Error: text='로그 없음(아직 시작 전/권한 부족/실패). 성공으로 취급하지 않음.\n'
            save(path,name+'-'+cn+'.log',text); print(text)
        if status.get('phase')=='Running':
            try:
                text=k(p['context'],'exec',name,'-c','loadgen','--','/bin/bash','-c',
                       'for f in /tmp/loadgen-status/health /tmp/loadgen-status/case-* /tmp/loadgen-status/bounded-result; do [ ! -f "$f" ] || { printf "\\n%s\\n" "$f"; cat "$f"; }; done')
                save(path,name+'-health.txt',text);print(text)
            except Error: print('health 조회 실패: 준비 중/컨테이너 종료/권한 확인 필요')
    save(path,'inspection.json',summary)
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    if not summary:
        print('이 실행의 Pod 가 없습니다. start 가 실패했거나 이미 정리된 실행입니다. 부하는 걸리지 않았습니다.')
    else:
        print('부하 성공 여부: 위 로그의 최신 SQL 성공횟수와 loops fresh 로 확인하세요. 메트릭 수신과 DB 세션 정리는 별도 검증입니다.')

def delete_owned(p, resource):
    kind,name=resource['kind'],resource['name']
    existing=json.loads(k(p['context'],'get',kind,name,'--ignore-not-found','-o','json') or '{}')
    if not existing: return
    require(existing['metadata']['uid']==resource['uid'] and existing['metadata'].get('labels',{}).get(LABEL)==p['run'],'이름은 같으나 다른 자원, 삭제 거부')
    # UID precondition prevents delete/recreate races. Namespace/name are generated constants.
    api='/apis/batch/v1' if kind=='job' else '/api/v1'
    plural='jobs' if kind=='job' else 'configmaps'
    obj={'apiVersion':'v1','kind':'DeleteOptions','propagationPolicy':'Foreground','preconditions':{'uid':resource['uid']}}
    k(p['context'],'delete','--raw',f'{api}/namespaces/{NS}/{plural}/{name}','-f','-',obj=obj)

def stop(p,path,a):
    identity(argparse.Namespace(**p))
    require(input('이 실행만 중지하려면 STOP-WORKSHOP 입력: ').strip()=='STOP-WORKSHOP','사용자 취소')
    require((path/'started.json').exists(),'시작 기록 없음. 자원을 추측해서 삭제하지 않습니다')
    receipt=json.loads((path/'started.json').read_text())
    require(receipt['run']==p['run'],'실행 기록 불일치')
    expected={('job',p['run'])}|{('configmap',o['metadata']['name']) for o in p['objects'] if o['kind']=='ConfigMap'}|{('configmap','dbops-loadgen-lock-'+p['engine'])}
    require(all((r['kind'],r['name']) in expected for r in receipt['resources']),'알 수 없는 자원 기록')
    # Reconcile create-success/client-timeout: labels establish ownership, never guess foreign resources.
    resources={(r['kind'],r['name']):r for r in receipt['resources']}
    for kind,name in sorted(expected):
        obj=json.loads(k(p['context'],'get',kind,name,'--ignore-not-found','-o','json') or '{}')
        if obj:
            require(obj['metadata'].get('labels',{}).get(LABEL)==p['run'],'다른 실행 자원 발견, 중지 거부')
            resources.setdefault((kind,name),{'kind':kind,'name':name,'uid':obj['metadata']['uid']})
    for r in resources.values():
        if r['kind']=='job': delete_owned(p,r)
    wait_pods_gone(p,LABEL+'='+p['run'])
    for r in resources.values():
        if r['kind']!='job': delete_owned(p,r)
    save(path,'stopped.json',{'run':p['run'],'pod_stop_requested':True,'db_session_cleanup_verified':False,'original_deployment_restarted':False})
    print('이번 Job/ConfigMap 정리 완료. DB 잔여 세션·잠금은 반드시 별도 확인하세요. 기존 Deployment는 자동 재시작하지 않습니다.')

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    subs=parser.add_subparsers(dest='command',required=True)
    pp=subs.add_parser('plan')
    for name in ['account','cluster','region','context','engine']: pp.add_argument('--'+name,required=True,choices=list(DEPLOY) if name=='engine' else None)
    pp.add_argument('--cases',default='07');pp.add_argument('--seconds',type=int,default=600)
    for name in ['start','inspect','stop']:
        sp=subs.add_parser(name);sp.add_argument('--state',type=Path,required=True)
        if name=='start': sp.add_argument('--confirm-db',required=True)
    pp.add_argument('--state',type=Path,required=True)
    a=parser.parse_args(argv)
    if a.command=='plan':
        identity(a)
        dep=get(a.context,'deployment',DEPLOY[a.engine]);files=source_files()
        p=build(a,dep,files,'dbops-lg-'+uuid.uuid4().hex[:12]);no_competitors(p)
        require(not a.state.exists(),'state 폴더가 이미 존재합니다. 다른 새 경로를 지정하세요')
        a.state.mkdir(parents=True,mode=0o700);save(a.state,'plan.json',p);save(a.state,'PLAN.sha256',digest(p)+'\n')
        preview(p);print('plan 저장 완료. AWS/Kubernetes/DB 변경 없음. Secret값 조회 없음.')
    else:
        p=safe_state(a.state)
        if a.command=='start': start(p,a.state,a)
        elif a.command=='inspect': inspect(p,a.state)
        else: stop(p,a.state,a)
    return 0

if __name__=='__main__':
    try: sys.exit(main())
    except (Error,KeyError,ValueError,OSError,subprocess.TimeoutExpired) as exc:
        print('ERROR: '+str(exc),file=sys.stderr)
        print('실패 시 기존 부하를 자동 복구하거나 DB를 삭제하지 않습니다. state를 보존하고 inspect/stop을 사용하세요.',file=sys.stderr)
        sys.exit(2)
