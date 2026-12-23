"""Offline config and deployment-wire regression; no AWS/EKS/DB execution."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts'
spec = importlib.util.spec_from_file_location('autoscaler_renderer', SCRIPTS/'render-autoscaler-config.py')
renderer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(renderer)
TEMP = Path.home()/'.aki/tmp/dbops-autoscaler-tests'
TEMP.mkdir(parents=True, exist_ok=True)


def config(**overrides):
    v = dict(enabled='true', cluster_name='test-eks', nodegroup_name='monitoring-nodes',
             region='ap-northeast-2', account_id='', min_nodes='3', desired_nodes='3',
             max_nodes='5', image_tag='v1.32.0')
    v.update(overrides)
    return SimpleNamespace(**v)


class RendererTests(unittest.TestCase):
    def test_defaults(self):
        v = renderer.build_config(config())
        self.assertEqual((v['min_nodes'],v['desired_nodes'],v['max_nodes']), (3,3,5))
        self.assertIs(v['enabled'], True)
        self.assertEqual(v['namespace'],'kube-system')
        self.assertEqual(len(v),10)

    def test_explicit_false_preserved(self):
        self.assertIs(renderer.build_config(config(enabled='false'))['enabled'],False)

    def test_maximum_configurable(self):
        self.assertEqual(renderer.build_config(config(max_nodes='10'))['max_nodes'],10)

    def test_invalid_inputs(self):
        bad = [('enabled','False'),('enabled','1'),('enabled',''),('min_nodes','2'),
               ('min_nodes','4'),('desired_nodes','6'),('max_nodes','2'),('max_nodes','101'),
               ('max_nodes','3.0'),('max_nodes','true'),('max_nodes','-1'),('max_nodes',' 5'),
               ('max_nodes','5\n'),('max_nodes','05'),('cluster_name','x;echo hi'),
               ('nodegroup_name','x/y'),('cluster_name',''),('cluster_name','x'*101),
               ('account_id','123'),('account_id','12345678901x'),('region','us-east-1;cmd'),
               ('image_tag','latest'),('image_tag','v1.32'),('image_tag','v1.32.0;cmd'),
               ('image_tag','v1.32.0-rc1')]
        for key,value in bad:
            with self.subTest(key=key,value=value), self.assertRaises(ValueError):
                renderer.build_config(config(**{key:value}))

    def test_valid_names_and_regions(self):
        for region in ['ap-northeast-2','us-gov-west-1','cn-north-1']:
            self.assertEqual(renderer.build_config(config(region=region))['region'],region)

    def test_cli_writes_valid_json_atomically(self):
        with tempfile.TemporaryDirectory(dir=TEMP) as td:
            out=Path(td)/'dir'/'config.json'
            args=['--enabled','false','--cluster-name','test-eks','--nodegroup-name','monitoring-ng',
                  '--region','ap-northeast-2','--output',str(out)]
            with patch('subprocess.run', side_effect=AssertionError('no subprocess/network')):
                self.assertEqual(renderer.main(args),0)
            self.assertIs(json.loads(out.read_text())['enabled'],False)
            self.assertEqual(list(out.parent.iterdir()),[out])

    def test_invalid_input_does_not_replace_existing_file(self):
        with tempfile.TemporaryDirectory(dir=TEMP) as td:
            out=Path(td)/'config.json';out.write_text('original')
            args=['--enabled','bad','--cluster-name','test-eks','--nodegroup-name','monitoring-ng',
                  '--region','ap-northeast-2','--output',str(out)]
            self.assertEqual(renderer.main(args),2)
            self.assertEqual(out.read_text(),'original')


class DeploymentWiringTests(unittest.TestCase):
    def test_shared_helper_only_defines_functions(self):
        s=(SCRIPTS/'autoscaler-deploy.sh').read_text()
        self.assertEqual(s.count('dbops_autoscaler_prepare()'),1)
        self.assertEqual(s.count('dbops_autoscaler_apply()'),1)
        self.assertIn('--config "${DBOPS_CA_CONFIG}" --approve',s)
        self.assertNotIn('kubectl ',s)
        self.assertNotIn('aws ',s)
        self.assertNotIn('eval ',s)
        self.assertIn('--enabled "${DBOPS_CA_ENABLED}"',s)

    def test_generated_config_ignored(self):
        self.assertIn('/.generated/autoscaler-*',(ROOT/'.gitignore').read_text())

if __name__=='__main__':
    unittest.main()
