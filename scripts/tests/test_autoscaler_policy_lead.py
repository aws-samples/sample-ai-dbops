"""Independent rendered-policy and config-contract regression. No cloud/cluster calls."""
import importlib.util
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'scripts/lib'))
from dbops_autoscaler import config, manifests, identity
from dbops_autoscaler.errors import AutoscalerError
spec=importlib.util.spec_from_file_location('lead_autoscaler_renderer',ROOT/'scripts/render-autoscaler-config.py')
renderer=importlib.util.module_from_spec(spec);spec.loader.exec_module(renderer)

class LeadPolicyContracts(unittest.TestCase):
    def rendered(self,**overrides):
        values=dict(enabled='true',cluster_name='test-eks',nodegroup_name='monitoring-nodes',region='ap-northeast-2',account_id='123456789012',min_nodes='3',desired_nodes='3',max_nodes='5',image_tag='v1.32.0')
        values.update(overrides)
        return renderer.build_config(SimpleNamespace(**values))
    def test_renderer_roundtrip_runtime_contract(self):
        for hi in ['3','5','7','100']:
            for enabled in ['true','false']:
                with self.subTest(hi=hi,enabled=enabled):
                    v=self.rendered(max_nodes=hi,enabled=enabled)
                    self.assertEqual(config.validate(v),v)
    def test_no_silent_unknown_options(self):
        for key in ['scale_down','scale_down_enabled','instance_type','node_groups','scrape_interval']:
            with self.subTest(key=key),self.assertRaises(AutoscalerError):
                config.validate(dict(self.rendered(),**{key:True}))
    def test_boolean_counts_and_string_enable_refused(self):
        for key in ['min_nodes','desired_nodes','max_nodes']:
            with self.subTest(key=key),self.assertRaises(AutoscalerError):
                config.validate(dict(self.rendered(),**{key:True}))
        for enabled in ['false','true',1,0,None]:
            with self.subTest(enabled=enabled),self.assertRaises(AutoscalerError):
                config.validate(dict(self.rendered(),enabled=enabled))
    def test_exact_single_asg_mutation_policy(self):
        arn='arn:aws:autoscaling:ap-northeast-2:123456789012:autoScalingGroup:12345678-abcd-abcd-abcd-123456789012:autoScalingGroupName/eks-monitoring-1'
        p=manifests.permission_policy(arn)
        mutations=[]
        for row in p['Statement']:
            actions=row['Action'] if isinstance(row['Action'],list) else [row['Action']]
            for action in actions:
                if not action.split(':',1)[1].startswith(('Describe','Get','List')):
                    mutations.append((action,row['Resource']))
        self.assertEqual(mutations,[('autoscaling:SetDesiredCapacity',[arn])])
        self.assertNotIn('TerminateInstance',str(p))
    def test_trust_exact_oidc_aud_and_subject(self):
        issuer='oidc.eks.ap-northeast-2.amazonaws.com/id/'+'A'*32
        p=manifests.trust_policy(account_id='123456789012',oidc_host_path=issuer,namespace='kube-system',service_account='cluster-autoscaler')
        rows=p['Statement'];self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['Action'],'sts:AssumeRoleWithWebIdentity')
        self.assertEqual(rows[0]['Condition'],{'StringEquals':{issuer+':sub':'system:serviceaccount:kube-system:cluster-autoscaler',issuer+':aud':'sts.amazonaws.com'}})
        self.assertEqual(rows[0]['Principal'],{'Federated':'arn:aws:iam::123456789012:oidc-provider/'+issuer})
    def test_manifest_changes_only_autoscaler_resources(self):
        c=self.rendered();objs=manifests.kubernetes_objects(config=c,asg_name='eks-monitoring-1',role_arn='arn:aws:iam::123456789012:role/dbops-ca-test',min_nodes=3,max_nodes=5)
        kinds=[o['kind'] for o in objs]
        self.assertEqual(kinds,['ServiceAccount','ClusterRole','Role','ClusterRoleBinding','RoleBinding','Deployment'])
        self.assertEqual({o['metadata']['name'] for o in objs},{'cluster-autoscaler'})
        d=objs[-1];spec=d['spec']['template']['spec'];container=spec['containers'][0]
        self.assertEqual(spec['nodeSelector'],{'eks.amazonaws.com/nodegroup':'monitoring-nodes'})
        self.assertEqual(spec['serviceAccountName'],'cluster-autoscaler')
        self.assertEqual(container['image'],'registry.k8s.io/autoscaling/cluster-autoscaler:v1.32.0')
        self.assertEqual([x for x in container['command'] if x.startswith('--nodes=')],['--nodes=3:5:eks-monitoring-1'])
        self.assertEqual([x for x in container['command'] if x.startswith('--scale-down-enabled')],['--scale-down-enabled=false'])
        self.assertFalse(any(x.startswith('--node-group-auto-discovery') for x in container['command']))
        self.assertFalse(any('Secret'==o['kind'] for o in objs))
    def test_no_eviction_or_node_delete_rbac(self):
        role=manifests.cluster_role(labels={})
        for row in role['rules']:
            self.assertNotIn('pods/eviction',row['resources'])
            if 'nodes' in row['resources']:
                self.assertNotIn('delete',row['verbs'])
            self.assertNotIn('*',row['resources'])
            self.assertNotIn('*',row['verbs'])
    def test_iam_name_fits_limit_for_long_cluster(self):
        names={identity.iam_role_name('A'*99+x) for x in ['0','1','2']}
        self.assertEqual(len(names),3)
        self.assertTrue(all(len(n)<=64 for n in names))

if __name__=='__main__':unittest.main()
