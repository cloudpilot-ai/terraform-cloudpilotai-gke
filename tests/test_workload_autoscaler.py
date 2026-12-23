"""Evaluate the module's WA arguments without installing a provider or accessing a cluster."""
import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


class WorkloadAutoscalerTest(unittest.TestCase):
    def setUp(self):
        self.cli = shutil.which("terraform") or shutil.which("tofu")
        if not self.cli:
            self.skipTest("Terraform or OpenTofu is required")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)
        shutil.copyfile(ROOT / "variables.tf", self.root / "variables.tf")
        # Evaluate the resource's actual passthrough expressions as local plan outputs.
        wa = (ROOT / "main.tf").read_text().split('resource "cloudpilotai_workload_autoscaler" "this" {')[1]
        arguments = dict(re.findall(r"^  (\w+) += +(.+)$", wa, re.MULTILINE))
        fields = (
            "max_recommendation_concurrency", "recommendation_failure_grace_hours",
            "autoscaling_policies", "recommendation_policies", "enable_proactive", "disable_proactive",
        )
        (self.root / "result.tf").write_text(
            'output "settings" {\n  value = {\n' +
            "".join(f"    {key} = {arguments[key]}\n" for key in fields) +
            "  }\n}\n"
        )

    def plan(self, values, error=None):
        inputs = {"cluster_name": "example-cluster", "region": "example-region", **values}
        (self.root / "inputs.auto.tfvars.json").write_text(json.dumps(inputs))
        result = subprocess.run(
            [self.cli, "plan", "-no-color", "-input=false", "-out=local.plan"],
            cwd=self.root, capture_output=True, text=True,
        )
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = subprocess.check_output([self.cli, "show", "-json", "local.plan"], cwd=self.root)
        return json.loads(plan)["planned_values"]["outputs"]["settings"]["value"]

    def test_unmanaged_settings_and_empty_policies(self):
        settings = self.plan({"autoscaling_policies": None})
        self.assertIsNone(settings["max_recommendation_concurrency"])
        self.assertIsNone(settings["recommendation_failure_grace_hours"])
        self.assertIsNone(settings["autoscaling_policies"])
        self.assertEqual(settings["recommendation_policies"], [])

    def test_policy_shapes_are_preserved_for_provider_validation(self):
        # Only the provider can resolve omitted fields against the remote policy.
        values = {
            "autoscaling_policies": [
                {
                    "name": "example-app", "recommendation_policy_name": "steady",
                    "target_refs": [{"name": "app", "kind": "Deployment", "api_version": "apps/v1", "uid": "example-uid"}],
                    "startup_boost_enabled": True, "startup_boost_recommendation_policy_name": "startup",
                    "startup_boost_multiplier_cpu": "2", "startup_boost_update_resources": ["cpu"],
                    "startup_boost_min_boost_duration": "5m", "startup_boost_min_ready_duration": "30s",
                    "recommendation_schedules": [{
                        "name": "morning", "schedule": "TZ=UTC 0 9 * * *", "duration": "1h",
                        "recommendation_policy_name": "peak", "use_relative_history_data": False,
                    }],
                },
                {"name": "other", "recommendation_policy_name": "steady", "startup_boost_enabled": False,
                 "startup_boost_multiplier_memory": "1.2", "recommendation_schedules": []},
                {"name": "partial", "recommendation_policy_name": "steady", "startup_boost_enabled": None},
            ],
            "recommendation_policies": [{"name": "steady", "request_max_cpu": "2", "request_max_memory": "2Gi"}],
            "enable_proactive": [{"cpu_hpa_states": ["compatible"], "startup_boost_enabled": False}],
            "disable_proactive": [{"memory_hpa_states": ["paused", "unknown"]}],
        }
        self.assertEqual(self.plan(values), {
            **values, "max_recommendation_concurrency": None, "recommendation_failure_grace_hours": None,
        })

    def test_boundaries_and_explicit_zero(self):
        for concurrency, hours in ((1, 0), (25, 72)):
            with self.subTest(concurrency=concurrency, hours=hours):
                result = self.plan({
                    "wa_max_recommendation_concurrency": concurrency, "wa_recommendation_failure_grace_hours": hours,
                })
                self.assertEqual(result["max_recommendation_concurrency"], concurrency)
                self.assertEqual(result["recommendation_failure_grace_hours"], hours)

    def test_invalid_values_fail_before_apply(self):
        for key, values in {
            "wa_max_recommendation_concurrency": (0, 26, 2.5),
            "wa_recommendation_failure_grace_hours": (-1, 73, 1.5),
        }.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.plan({key: value}, error=key)
