"""Lead regressions for misleading capacity/scheduler diagnosis, all fixtures offline."""
from pathlib import Path
import sys
import unittest
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'scripts/lib'))
from dbops_autoscaler import diagnostics as d

def pod(message='',labels=None,affinity=None,selector=None):
    return {'metadata':{'name':'test','namespace':'observability','uid':'current-pod-uid','labels':labels or {}},'spec':{'containers':[{'name':'exporter'}],'affinity':affinity or {},'nodeSelector':selector or {}},'status':{'phase':'Pending','conditions':[{'type':'PodScheduled','status':'False','reason':'Unschedulable','message':message}]}}

class LeadDiagnosticRegressions(unittest.TestCase):
    def test_mixed_cpu_memory_affinity_preserves_all_causes(self):
        p=pod("0/5 nodes are available: 2 Insufficient cpu, 1 Insufficient memory, 2 node(s) didn't match Pod's node affinity/selector.")
        r=d.classify_pending_pod(p,now=100000,nodegroup_name='monitoring-ng')
        codes=r.get('reasons',r.get('reason_codes',[]))
        self.assertIn(d.REASON_PENDING_CPU,codes)
        self.assertIn(d.REASON_PENDING_MEMORY,codes)
        self.assertIn(d.REASON_PENDING_AFFINITY,codes)
    def test_pod_anti_affinity_is_recognized(self):
        for message in ["0/5 nodes are available: 5 node(s) didn't match pod anti-affinity rules.","0/5 nodes are available: 5 node(s) didn't satisfy existing pods anti-affinity rules."]:
            with self.subTest(message=message):
                self.assertNotEqual(d.classify_pending_reason(message),d.REASON_PENDING_UNKNOWN)
    def test_node_affinity_and_terms_do_not_short_circuit(self):
        a={'nodeAffinity':{'requiredDuringSchedulingIgnoredDuringExecution':{'nodeSelectorTerms':[{'matchExpressions':[{'key':d.NODEGROUP_LABEL,'operator':'In','values':['monitoring-ng']},{'key':d.NODEGROUP_LABEL,'operator':'NotIn','values':['monitoring-ng']}]}]}}}
        self.assertNotEqual(d.pod_nodegroup_targeting(pod(affinity=a),'monitoring-ng'),'targets')
    def test_node_affinity_or_terms_are_not_all_excluded(self):
        a={'nodeAffinity':{'requiredDuringSchedulingIgnoredDuringExecution':{'nodeSelectorTerms':[{'matchExpressions':[{'key':d.NODEGROUP_LABEL,'operator':'In','values':['other-ng']}]},{'matchExpressions':[{'key':'role','operator':'In','values':['monitoring']}]}]}}}
        self.assertNotEqual(d.pod_nodegroup_targeting(pod(affinity=a),'monitoring-ng'),'excluded')
    def test_far_future_event_is_not_current_evidence(self):
        event={'involvedObject':{'uid':'current-pod-uid'},'lastTimestamp':'2099-01-01T00:00:00Z','message':'Insufficient cpu'}
        self.assertEqual(d.correlate_events([event],uid='current-pod-uid',now=1800000000),[])
    def test_no_name_only_event_match(self):
        event={'involvedObject':{'uid':'retired-pod-uid','name':'test'},'lastTimestamp':'2027-01-15T08:00:00Z','message':'Insufficient cpu'}
        self.assertEqual(d.correlate_events([event],uid='current-pod-uid',now=1800000000),[])
    def test_prod_initial_exporter_is_not_omitted(self):
        rows=d.select_exporter_pods([pod(labels={'managed-by':'deploy-sh','component':'database-exporter','exporter-type':'mysql','app':'mysql-exporter-test'})])
        self.assertEqual(len(rows),1)
    def test_workshop_initial_helm_exporter_is_not_omitted(self):
        rows=d.select_exporter_pods([pod(labels={'app.kubernetes.io/name':'prometheus-mysql-exporter','app.kubernetes.io/instance':'mysql-exporter','app.kubernetes.io/managed-by':'Helm'})])
        self.assertEqual(len(rows),1)
    def test_arbitrary_name_is_not_exporter_ownership(self):
        p=pod(labels={});p['metadata']['name']='production-mysql-exporter'
        self.assertEqual(d.select_exporter_pods([p]),[])

if __name__=='__main__':unittest.main()
