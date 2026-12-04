from pathlib import Path
import sys
import unittest
from unittest.mock import patch

class StartupProbe(unittest.TestCase):
    def test_worker_scope_and_process_match_fixture(self):
        folder=Path(__file__).resolve().parents[1]/"runner/checkout-fixture"
        with patch.object(sys,"path",[str(folder),*sys.path]):
            import startup_probe
            from render import render
        op="00000000-0000-4000-8000-000000000001"
        planned=render(op)["spec"]["template"]["spec"]
        probe=startup_probe.job(op)["spec"]["template"]["spec"]
        self.assertEqual([c["name"] for c in probe["initContainers"]],["seed","issuer","checker","worker"])
        worker=probe["initContainers"][-1]
        expected=dict(planned["initContainers"][-1],image=startup_probe.OLD,command=["/arc-check/startup-probe"])
        self.assertEqual(worker,expected)
        self.assertEqual(probe["volumes"],planned["volumes"])
        self.assertFalse(probe["automountServiceAccountToken"])
        self.assertIn(startup_probe.BINARY_SHA256,probe["initContainers"][2]["args"][0])
