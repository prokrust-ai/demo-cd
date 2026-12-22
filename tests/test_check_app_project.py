from copy import deepcopy
from pathlib import Path
import unittest

import yaml

from scripts.check_app_project import check, documents


class ProjectPreflightTest(unittest.TestCase):
    def setUp(self):
        self.project = yaml.safe_load(Path(".github/demo-app-project.yaml").read_text())
        self.application = documents(Path(".argocd/thelook-ecommerce.yaml"))[0]
        self.runtime = {
            "apiVersion": "serving.kserve.io/v1alpha1",
            "kind": "ServingRuntime",
            "metadata": {"name": "demo-runtime", "namespace": "thelook-ecommerce"},
        }

    def errors(self, resource):
        return check(self.project, [self.application], {"generated/thelook-ecommerce": [resource]})

    def test_permitted_training_run(self):
        run = {
            "apiVersion": "ml.prokrust.ai/v1beta1",
            "kind": "TrainingRun",
            "metadata": {"name": "trial", "namespace": "thelook-ecommerce"},
        }
        self.assertEqual(self.errors(run), [])

    def test_permitted_serving_runtime(self):
        self.assertEqual(self.errors(self.runtime), [])

    def test_endpoint_children_must_be_visible_in_the_tree(self):
        endpoint = {
            "apiVersion": "ml.prokrust.ai/v1beta1",
            "kind": "InferenceEndpoint",
            "metadata": {"name": "replay"},
        }
        self.assertEqual(self.errors(endpoint), [])
        policy = self.project["spec"]
        policy["namespaceResourceWhitelist"].remove(
            {"group": "serving.kserve.io", "kind": "InferenceService"}
        )
        policy["namespaceResourceBlacklist"] = [
            {"group": "autoscaling", "kind": "HorizontalPodAutoscaler"}
        ]
        self.assertEqual(self.errors(endpoint), [
            "thelook-ecommerce: ml.prokrust.ai/InferenceEndpoint replay: "
            "AppProject prokrust hides serving.kserve.io/InferenceService",
            "thelook-ecommerce: ml.prokrust.ai/InferenceEndpoint replay: "
            "AppProject prokrust hides autoscaling/HorizontalPodAutoscaler",
        ])

    def test_missing_serving_runtime_permission_reproduces_failed_sync(self):
        self.project["spec"]["namespaceResourceWhitelist"].remove(
            {"group": "serving.kserve.io", "kind": "ServingRuntime"}
        )
        self.assertEqual(
            self.errors(self.runtime),
            ["thelook-ecommerce: serving.kserve.io/ServingRuntime demo-runtime is forbidden by AppProject prokrust"],
        )

    def test_explicit_namespace_must_be_permitted(self):
        self.runtime["metadata"]["namespace"] = "other"
        self.assertEqual(
            self.errors(self.runtime),
            ["thelook-ecommerce: serving.kserve.io/ServingRuntime demo-runtime targets forbidden destination "
             "https://kubernetes.default.svc/other"],
        )

    def test_missing_namespace_defaults_to_application_destination(self):
        del self.runtime["metadata"]["namespace"]
        self.assertEqual(self.errors(self.runtime), [])

    def test_other_group_with_same_kind_is_forbidden(self):
        other = deepcopy(self.runtime)
        other["apiVersion"] = "example.com/v1"
        self.assertEqual(
            self.errors(other),
            ["thelook-ecommerce: example.com/ServingRuntime demo-runtime is forbidden by AppProject prokrust"],
        )
