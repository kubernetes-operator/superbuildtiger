import copy
import json
import tempfile
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from superbuildtiger.validation import validate
from superbuildtiger.planner import build_plan
from superbuildtiger.adapters import ADAPTERS
from superbuildtiger.cli import main

BASE = Path(__file__).resolve().parents[1] / 'specs/examples/ha-airgap.json'

class TestBuilderPlanning(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(BASE.read_text(encoding='utf-8'))

    def test_default_spec_is_plan_valid(self):
        res=validate(self.spec)
        self.assertTrue(res['valid'], res)
        self.assertTrue(any('DEFERRED INSTALL BLOCKER' in x for x in res['warnings']))

    def test_multiple_networks_and_vlan(self):
        self.assertEqual(len(self.spec['cluster']['networks']), 4)
        self.assertEqual(self.spec['cluster']['networks'][0]['attachments'][0]['interface'], 'ens192')
        self.assertTrue(validate(self.spec)['valid'])
        broken=copy.deepcopy(self.spec)
        broken['cluster']['networks'][0]['vlan_id']=None
        self.assertFalse(validate(broken)['valid'])

    def test_shared_bastion_ref_customer_isolated(self):
        self.spec['cluster']['id']='second-cluster'
        self.assertTrue(validate(self.spec)['valid'])
        broken=copy.deepcopy(self.spec)
        broken['bastion']['customer_id']='CUST-OTHER'
        self.assertFalse(validate(broken)['valid'])
        self.assertIn('Cross-customer', ' '.join(validate(broken)['errors']))

    def test_engine_adapters_are_separate_and_disabled(self):
        self.assertEqual(list(ADAPTERS), ['kubespray','kubeadm','capi'])
        for engine in ADAPTERS:
            self.spec['cluster']['engine']=engine
            self.assertTrue(validate(self.spec)['valid'])
            self.assertFalse(ADAPTERS[engine].describe(self.spec)['runtime_implemented'])
            with self.assertRaises(RuntimeError): ADAPTERS[engine].install(self.spec)

    def test_planner_does_not_produce_installable_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan=build_plan(self.spec,Path(tmp))
            self.assertTrue(plan['planning_only'])
            self.assertFalse(plan['bundle_installable'])
            self.assertIsNone(plan['estimated_bundle_size'])
            self.assertEqual(plan['validation_storage'], 'BASTION_NFS_VALIDATION_ONLY')
            self.assertEqual(json.loads((Path(tmp)/'requirements.json').read_text())['assets'],[])
            self.assertEqual(len(list(Path(tmp).iterdir())),4)
            self.assertFalse((Path(tmp)/'images').exists())

    def test_invalid_spec_cannot_be_planned(self):
        self.spec['cluster']['engine']='unsupported'
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):build_plan(self.spec,Path(tmp))
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_cli_install_and_upgrade_refused(self):
        self.assertEqual(main(['install']),5)
        self.assertEqual(main(['upgrade']),5)

    def test_plan_output_is_stable(self):
        with tempfile.TemporaryDirectory() as t1, tempfile.TemporaryDirectory() as t2:
            a=build_plan(self.spec,Path(t1))
            b=build_plan(self.spec,Path(t2))
            self.assertEqual(a,b)

if __name__ == '__main__':unittest.main()
