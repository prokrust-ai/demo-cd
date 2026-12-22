"""Keep the UCI source, temporal graph, ranking queries and study consistent."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import unittest

import yaml


ROOT = Path("apps/uci-retail")
DEFINITIONS = ROOT / "definitions"


class UciWorkspaceTest(unittest.TestCase):
    def test_controller_can_write_only_the_post_purchase_services(self):
        manifests = Path(os.getenv("RENDERED_APPS", "generated")) / "uci-retail/manifests.yaml"
        role = next(o for o in yaml.safe_load_all(manifests.read_text())
                    if o and o["kind"] == "Role" and
                    o["metadata"]["name"] == "prokrust-application-controller")
        self.assertEqual(role["metadata"]["namespace"], "uci-retail")
        expected = {
            ("serving.kserve.io", "servingruntimes"): {"get"},
            ("serving.kserve.io", "inferenceservices"): {"get", "list", "watch"},
            ("google.sources.prokrust.ai", "bigqueryconnections"): {"get", "list"},
            ("google.sources.prokrust.ai", "gcsconnections"): {"get", "list"},
            ("apache.sources.prokrust.ai", "icebergconnections"): {"get", "list"},
            ("apache.sources.prokrust.ai", "paimonconnections"): {"get", "list"},
            ("sources.prokrust.ai", "syntheticconnections"): {"get", "list"},
        }
        writes = [r for r in role["rules"] if "serving.kserve.io" in r["apiGroups"]
                  and set(r["verbs"]) - {"get", "list", "watch"}]
        self.assertEqual(writes, [{
            "apiGroups": ["serving.kserve.io"], "resources": ["inferenceservices"],
            "resourceNames": ["uci-post-purchase-14d", "uci-post-purchase-v2-14d"],
            "verbs": ["create", "patch"],
        }])
        for (group, resource), verbs in expected.items():
            actual = {verb for r in role["rules"] if r not in writes and group in r["apiGroups"]
                      and resource in r["resources"] for verb in r["verbs"]}
            self.assertEqual(actual, verbs, resource)
        rendered = [o for o in yaml.safe_load_all(manifests.read_text()) if o]
        policy = next(o for o in rendered if o["kind"] == "ProkrustPolicy")
        self.assertIs(policy["spec"]["execution"]["serving"]["clusterLocal"], True)
        names = {o["metadata"]["name"] for o in rendered if o["kind"] == "ServingRuntime"}
        self.assertIn(policy["spec"]["execution"]["serving"]["runtime"]["name"], names)
        self.assertFalse(any(o["kind"] in ("InferenceService", "HorizontalPodAutoscaler")
                             for o in rendered))

    def test_cluster_local_post_purchase_endpoints(self):
        manifests = Path(os.getenv("RENDERED_APPS", "generated")) / "uci-retail/manifests.yaml"
        endpoints = [o for o in yaml.safe_load_all(manifests.read_text())
                     if o and o["kind"] == "InferenceEndpoint"]
        names = {
            "uci-post-purchase-14d": {"invoices": 1, "invoice_lines": 32},
            "uci-post-purchase-v2-14d": {"invoice_lines": 32},
        }
        self.assertCountEqual([o["metadata"]["name"] for o in endpoints], names)
        for endpoint in endpoints:
            meta = endpoint["metadata"]
            self.assertEqual(meta["namespace"], "uci-retail")
            self.assertEqual(meta["annotations"], {
                "argocd.argoproj.io/sync-wave": "6",
                "argocd.argoproj.io/sync-options": "Prune=false,Delete=false",
            })
            spec = endpoint["spec"]
            self.assertEqual(spec["modelSource"]["kind"], "Model")
            self.assertEqual(spec["graphSnapshotSource"]["kind"], "GraphSnapshot")
            self.assertEqual(spec["replicas"], {"min": 1, "max": 1})
            self.assertEqual({t["alias"]: t["maxRows"] for t in spec["requestContext"]["tables"]},
                             names[meta["name"]])

    def definitions(self):
        paths = yaml.safe_load((DEFINITIONS / "kustomization.yaml").read_text())["resources"]
        objects = [yaml.safe_load((DEFINITIONS / path).read_text()) for path in paths]
        by_kind = {(obj["kind"], obj["metadata"]["name"]): obj["spec"] for obj in objects}
        self.assertEqual(len(by_kind), len(paths))
        self.assertEqual(len(paths), 15)
        self.assertTrue(all(o["metadata"]["namespace"] == "uci-retail" for o in objects))
        return by_kind

    def test_14d_expert_study(self):
        by_kind = self.definitions()
        query = by_kind["PredictionQuery", "next-products-14d"]
        preparation = by_kind["SnapshotPreparation", "uci-retail-v1"]
        self.assertEqual(query["graphRef"], preparation["graphRef"])
        self.assertEqual(" ".join(query["pql"].split()),
                         "PREDICT LIST_DISTINCT(invoice_lines.product_id, 0, 14, days) "
                         "RANK TOP 5 FOR EACH customers.id")
        study = by_kind["TrainingStudy", "next-products-14d-experts"]
        template = study["template"]
        self.assertEqual(template["queryRef"], {"name": "next-products-14d"})
        self.assertEqual(template["graphSnapshotSource"],
                         {"kind": "SnapshotPreparation", "name": "uci-retail-v1"})
        anchors = template["anchors"]
        self.assertEqual(anchors["step"], "14d")
        start, end = (datetime.fromisoformat(anchors[k]) for k in ("start", "end"))
        self.assertLessEqual(datetime.fromisoformat(preparation["coverage"]["completeFrom"]), start)
        self.assertLess(start + timedelta(days=9 * 14), end)
        self.assertLessEqual(end, start + timedelta(days=10 * 14))
        self.assertLessEqual(start + timedelta(days=10 * 14),
                             datetime.fromisoformat(preparation["coverage"]["completeThrough"]))

        model = template["model"]
        self.assertEqual(model["family"], "IndependentTemporalV1")
        self.assertEqual(model["relationVisibility"]["targetRelation"], "HistoricalOnly")
        self.assertEqual(study["objective"], "ValidationNdcgAtK")
        self.assertEqual(study["seeds"], ["44"])
        profiles = [model["linkTraining"]["experts"], *study["grid"]["expertPlans"]]
        self.assertEqual(len(profiles), study["maxTrials"])
        self.assertEqual({(p["repeat"], p["discovery"], p["seasonality"]) for p in profiles},
                         {(r, d, s) for r, d in [(1, 1), (1, 0.25), (0.5, 1), (0.25, 1)]
                          for s in [1, 0.5, 0]})
        values = yaml.safe_load((ROOT / "values.yaml").read_text())
        self.assertEqual(study["maxConcurrentTrials"], 3)
        self.assertEqual(study["maxConcurrentTrials"], values["producerSemaphore"]["limit"])
        self.assertEqual(template["placementTemplateRef"], {"name": "cpu-training"})
        self.assertEqual(template["cpuWorkers"], 4)
        self.assertEqual(template["resources"]["limits"]["cpu"], "4")
        for resources in template["resources"].values():
            self.assertNotIn("nvidia.com/gpu", resources)

    def test_14d_gpu_study_matches_cpu_comparison(self):
        by_kind = self.definitions()
        cpu = by_kind["TrainingStudy", "next-products-14d-experts"]
        gpu = by_kind["TrainingStudy", "next-products-14d-gpu-experts"]
        for key in ("objective", "grid", "seeds", "maxTrials"):
            self.assertEqual(gpu[key], cpu[key], key)
        template = gpu["template"]
        for key in ("queryRef", "graphSnapshotSource", "anchors", "split"):
            self.assertEqual(template[key], cpu["template"][key], key)
        model = template["model"]
        for key in ("relationVisibility", "linkTraining", "validationMetric", "reportRankingMetrics"):
            self.assertEqual(model[key], cpu["template"]["model"][key], key)
        self.assertEqual(model.get("family", "HeteroCountTimeV2"), "HeteroCountTimeV2")
        self.assertEqual(model["maxEpochs"], 4)
        self.assertEqual(model["earlyStoppingPatience"], 2)
        self.assertEqual(gpu["maxConcurrentTrials"], 1)
        self.assertEqual(template["placementTemplateRef"], {"name": "gpu-training"})
        self.assertEqual(template["cpuWorkers"], 1)
        for key in ("requests", "limits"):
            self.assertEqual(template["resources"][key]["nvidia.com/gpu"], "1")

    def test_github_runtime_is_limited_to_uci_staging(self):
        provider = yaml.safe_load(Path("apps/prokrust-system/connectors/github.yaml").read_text())["github"]
        account = yaml.safe_load((ROOT / "github-runtime.yaml").read_text())["metadata"]
        access = yaml.safe_load((ROOT / "values.yaml").read_text())["connectors"]["artifactAccess"]
        self.assertEqual(provider["workspaceRbacBindings"], ["uci-retail"])
        self.assertEqual(set(provider["runtimeServiceAccountManagers"]), {"uci-retail"})
        self.assertEqual(provider["runtimeServiceAccountName"], account["name"])
        self.assertEqual(account["namespace"], "uci-retail")
        self.assertEqual(access["github"]["serviceAccount"], {"name": account["name"], "create": False})
        self.assertNotEqual(access["s3"]["serviceAccount"]["name"], account["name"])
        self.assertEqual(access["github"]["auth"], access["s3"]["auth"])
        self.assertEqual(account["annotations"]["eks.amazonaws.com/role-arn"], access["github"]["auth"]["roleArn"])

    def test_temporal_graph_and_sources(self):
        by_kind = self.definitions()
        manifest = json.loads((ROOT / "manifest.json").read_text())["tables"]
        connection = by_kind["GitHubConnection", "uci-retail-github"]
        legacy = by_kind["S3Connection", "uci-retail-s3"]
        self.assertEqual(connection["repository"], "prokrust-ai/datasets")
        self.assertRegex(connection["commit"], r"^[a-f0-9]{40}$")
        self.assertCountEqual(connection["files"], [
            {"path": "uci-retail/v1/" + table["path"], "sha256": table["sha256"], "bytes": table["bytes"]}
            for table in manifest.values()
        ])
        graph = by_kind["Graph", "uci-retail"]
        preparation = by_kind["SnapshotPreparation", "uci-retail-github-v1"]
        self.assertEqual(preparation, by_kind["SnapshotPreparation", "uci-retail-v1"])
        query = by_kind["PredictionQuery", "next-products-90d"]
        self.assertEqual(query["graphRef"], {"name": "uci-retail"})
        self.assertEqual(query["graphRef"], preparation["graphRef"])
        self.assertEqual(set(preparation["tables"]), set(graph["tables"]))
        self.assertEqual(set(graph["tables"]), set(manifest))
        self.assertEqual(" ".join(query["pql"].split()),
                         "PREDICT LIST_DISTINCT(invoice_lines.product_id, 0, 90, days) "
                         "RANK TOP 10 FOR EACH customers.id")
        self.assertEqual(legacy["prefix"], "datasets/uci-retail/v1/")
        values = yaml.safe_load((ROOT / "values.yaml").read_text())
        storage = values["workspace"]["storage"]
        self.assertEqual(storage["prefix"], "artifacts/uci-retail/")
        self.assertEqual(len({legacy["expectedPrincipalArn"], storage["auth"]["roleArn"],
                              storage["ballistaAuth"]["roleArn"],
                              values["connectors"]["artifactAccess"]["s3"]["auth"]["roleArn"]}), 4)
        edges = set()
        for alias, ref in graph["tables"].items():
            table = by_kind["Table", ref["tableRef"]["name"]]
            self.assertEqual(table["primaryKey"], "id")
            self.assertEqual((table["featureTimePolicy"], table["eventTime"]),
                             ("RowEventTime", "created_at"))
            self.assertEqual(table["source"]["connectionRef"], {
                "apiVersion": "sources.prokrust.ai/v1beta1", "kind": "GitHubConnection",
                "name": "uci-retail-github",
            })
            self.assertEqual(table["source"]["selector"], {
                "schemaVersion": "v1",
                "config": {"path": "uci-retail/v1/" + manifest[alias]["path"]},
            })
            columns = manifest[alias]["columns"]
            self.assertEqual([c["name"] for c in table["columns"]], list(columns))
            physical = {"int64": "Int64", "string": "Utf8", "double": "Float64",
                        "timestamp[ns, tz=UTC]": "TimestampNanosecondUtc"}
            for c in table["columns"]:
                self.assertEqual(c["physicalType"], physical[columns[c["name"]]])
                if c["name"].endswith("_id"):
                    edges.add((alias, c["name"], c["name"][:-3] + "s"))
                if c["semanticType"] in ("Id", "Timestamp"):
                    self.assertFalse(c["feature"])
        self.assertEqual(len(graph["relations"]), 4)
        for link in graph["relations"]:
            self.assertEqual(link["missingDestination"], "Error")
            self.assertEqual(link["destination"]["column"], "id")
            edges.remove((link["source"]["table"], link["source"]["column"],
                          link["destination"]["table"]))
        self.assertFalse(edges)
