"""Local create/update generation, explicit refusal and approval integrity, no network."""
from pathlib import Path
from copy import deepcopy
import os
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'central-console'))
from dbops_console import target_registration as registration
from dbops_console import targets
from dbops_console.service import Service
from dbops_console.store import Store
from dbops_console.errors import ConsoleError

PG_CRED_REF = 'manual-pg-credentials'   # secret NAME references and key names only (no secret values)
PG_PW_KEY = 'pass_key'
CUSTOM_PW_KEY = 'custom_pass'
INLINE_PW_FIXTURE = 'never-store-me'   # inline credential the draft must refuse
REDIS_CRED_REF = 'redis-ref'
VALKEY_CRED_REF = 'valkey-ref'
PG = {'id':'manual-test-pg','engine':'postgresql','host':'db.example.invalid','port':5432,
      'database':'postgres','secret_name':PG_CRED_REF,'grade':'silver'}
ADMIN={'name':'admin','role':'admin'}

class Registration(unittest.TestCase):
    def setUp(self):
        tmp=Path(os.environ.get('DBOPS_TEST_TMP',str(Path.home()/'.aki/tmp')))
        self.tmp=tempfile.TemporaryDirectory(dir=tmp);self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/ROOT.name
        shutil.copytree(ROOT,self.repo,ignore=shutil.ignore_patterns('node_modules','.git','__pycache__','.pytest_cache','dist','private-state'))
        self.store=Store(Path(self.tmp.name)/'state/console.sqlite3',self.repo)
        self.service=Service(self.repo,self.store)
    def draft(self,target=PG,operation='create'):
        return self.service.draft(ADMIN,{'section':'target_registration','payload':{'operation':operation,'target':deepcopy(target)},'reason':'local registration test','base_revision':self.store.revision()})
    def save(self,c):
        self.service.approve(ADMIN,c['id'],{'reason':'review local files'})
        return self.service.apply(ADMIN,c['id'],{'reason':'save local files'})
    def test_create_writes_registry_and_real_exporter_manifest(self):
        c=self.draft();self.assertFalse(c['plan']['live_supported'])
        self.assertTrue(any('Deployment' in f['text'] for f in c['diff']))
        self.assertTrue(any('secretKeyRef' in f['text'] for f in c['diff']))
        result=self.save(c);self.assertEqual(result['status'],'saved_local')
        self.assertEqual(result['live_status'],'not_applied')
        rows=targets.list_targets(self.repo);self.assertEqual(rows[0]['host'],PG['host'])
        self.assertEqual(rows[0]['status'],'registered_local')
    def test_update_preserves_fields_and_rollback_restores_previous(self):
        entry=deepcopy(PG);entry.pop('secret_name');entry['secret']={'name':'pg-credentials','keys':{'username':'user_key','password':PG_PW_KEY}}
        entry['labels']={'team':'backend'};self.save(self.draft(entry))
        c=self.draft({**PG,'host':'other.example.invalid'},'update');self.save(c)
        actual=targets.rollback_payload(self.repo,PG['id'])['target']
        self.assertEqual(actual['host'],'other.example.invalid');self.assertEqual(actual['labels'],entry['labels'])
        self.assertEqual(actual['secret']['keys'],entry['secret']['keys'])
        rollback=self.service.rollback(ADMIN,c['id'],{'base_revision':self.store.revision(),'reason':'restore previous host'})
        self.save(rollback)
        self.assertEqual(targets.list_targets(self.repo)[0]['host'],PG['host'])
    def test_partial_secret_mapping_update_preserves_custom_keys(self):
        entry=deepcopy(PG);entry.pop('secret_name');entry['secret']={'name':'original-secret','keys':{'username':'custom_user','password':CUSTOM_PW_KEY}}
        self.save(self.draft(entry))
        self.save(self.draft({'id':PG['id'],'engine':'postgresql','secret':{'name':'replacement-secret'}},'update'))
        actual=targets.rollback_payload(self.repo,PG['id'])['target']
        self.assertEqual(actual['secret']['name'],'replacement-secret')
        self.assertEqual(actual['secret']['keys'],entry['secret']['keys'])
    def test_tls_ack_is_not_carried_to_a_different_mode(self):
        entry={**PG,'tls':{'mode':'require','insecure_ack':'local test explicit acknowledgement'}}
        self.save(self.draft(entry))
        with self.assertRaises(ConsoleError):self.draft({'id':PG['id'],'engine':'postgresql','tls':{'mode':'disable'}},'update')
    def test_duplicate_id_endpoint_update_engine_and_missing_refused(self):
        self.save(self.draft())
        cases=[(PG,'create'),({**PG,'id':'other-id'},'create'),({**PG,'id':'missing-id'},'update'),({**PG,'engine':'mysql','database':''},'update')]
        for item,op in cases:
            with self.subTest(op=op,item=item),self.assertRaises(ConsoleError):self.draft(item,op)
    def test_credentials_invalid_tls_and_unknown_fields_refused(self):
        for item in ({**PG,'password':INLINE_PW_FIXTURE},{**PG,'host':'postgres://user:password@db.invalid'},
                     {**PG,'engine':'mysql','database':''},{**PG,'port':True},{**PG,'unknown':'x'},
                     {**PG,'id':' manual-test-pg '}):
            with self.subTest(item=item),self.assertRaises(ConsoleError):self.draft(item)
        self.assertEqual(targets.list_targets(self.repo),[])
    def test_privilege_and_approval_required(self):
        with self.assertRaises(ConsoleError):
            self.service.draft({'name':'reader','role':'viewer'},{'section':'target_registration','payload':{'operation':'create','target':PG},'reason':'unauthorized draft','base_revision':0})
        c=self.draft()
        with self.assertRaises(ConsoleError):self.service.apply(ADMIN,c['id'],{'reason':'not approved yet'})
        with self.assertRaises(ConsoleError):self.service.approve({'name':'writer','role':'editor'},c['id'],{'reason':'wrong privilege'})
    def test_source_drift_and_live_refused(self):
        c=self.draft();self.service.approve(ADMIN,c['id'],{'reason':'reviewed snapshot'})
        p=self.repo/'central-console/manual-targets/registry.yaml';p.parent.mkdir(parents=True,exist_ok=True);p.write_text('version: 1\ntargets: []\n',encoding='utf-8')
        with self.assertRaises(ConsoleError):self.service.apply(ADMIN,c['id'],{'reason':'must reject drift'})
        with self.assertRaises(ConsoleError):self.service.deploy(ADMIN,c['id'],{'reason':'live disabled'})
    def test_all_six_supported_engines_generate_real_manifests(self):
        for engine in ('mysql','postgresql','sqlserver','oracle','redis','valkey'):
            target={'id':'test-'+engine,'engine':engine,'host':'db.example.invalid','secret_name':'ref-'+engine}
            if engine in ('mysql','sqlserver'):target['tls']={'insecure_ack':'explicit local test risk acceptance'}
            files,_,plan=registration.plan(self.repo,{'operation':'create','target':target})
            with self.subTest(engine=engine):
                self.assertTrue(any('kind: Deployment' in f['after_text'] for f in files))
                self.assertFalse(plan['live_supported'])
        with self.assertRaisesRegex(ValueError, 'not supported for manual registration'):registration.plan(self.repo,{'operation':'create','target':{'id':'ddb','engine':'dynamodb','host':'db.invalid'}})
    def test_redis_valkey_share_identical_fragment_and_preserve_actual_engine_label(self):
        import yaml
        targets.catalog(self.repo)
        from dbops_manual import render
        for variant in ('workshop','production'):
            with self.subTest(variant=variant):
                redis=render.scrape_fragment('redis',namespace='db-monitoring',variant=variant)
                valkey=render.scrape_fragment('valkey',namespace='db-monitoring',variant=variant)
                self.assertEqual(redis,valkey)
                job=yaml.safe_load(redis)[0]
                rule=next(r for r in job['relabel_configs'] if r.get('target_label')=='db_engine')
                prefix='__meta_kubernetes_pod_label' if variant=='workshop' else '__meta_kubernetes_service_label'
                self.assertEqual(rule['source_labels'],[prefix+'_db_engine'])
                self.assertEqual(rule['regex'],'(redis|valkey)')
                self.assertNotIn('replacement',rule)
        self.save(self.draft({'id':'redis-one','engine':'redis','host':'redis.example.invalid','secret_name':REDIS_CRED_REF}))
        self.save(self.draft({'id':'valkey-two','engine':'valkey','host':'valkey.example.invalid','secret_name':VALKEY_CRED_REF}))
        entries=targets.list_targets(self.repo)
        self.assertEqual({r['engine'] for r in entries},{'redis','valkey'})
        self.assertEqual(len(list((self.repo/'central-console/manual-targets/generated/scrape').glob('redis-manual.yaml'))),1)
    def test_unchanged_update_has_no_change(self):
        self.save(self.draft())
        with self.assertRaises(ConsoleError) as caught:self.draft(PG,'update')
        self.assertEqual(caught.exception.code,'no_change')
    def test_new_registration_does_not_pretend_rollback_is_full_removal(self):
        c=self.save(self.draft())
        with self.assertRaises(ConsoleError) as caught:self.service.rollback(ADMIN,c['id'],{'reason':'no automatic resource deletion','base_revision':self.store.revision()})
        self.assertEqual(caught.exception.code,'rollback_unavailable')

if __name__=='__main__':unittest.main()
