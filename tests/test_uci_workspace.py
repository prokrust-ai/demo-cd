"""Keep the UCI source, temporal graph and ranking query consistent."""
import json
from pathlib import Path
import unittest

import yaml


ROOT = Path("apps/uci-retail")
DEFINITIONS = ROOT / "definitions"


class UciWorkspaceTest(unittest.TestCase):
    def test_controller_writes_only_named_parity_service(self):
        manifests = Path("generated/uci-retail/manifests.yaml")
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
            "resourceNames": ["uci-identity-1209-probe"], "verbs": ["create", "patch"],
        }])
        for (group, resource), verbs in expected.items():
            actual = {verb for r in role["rules"] if r not in writes and group in r["apiGroups"]
                      and resource in r["resources"] for verb in r["verbs"]}
            self.assertEqual(actual, verbs, resource)
        rendered = [o for o in yaml.safe_load_all(manifests.read_text()) if o]
        policy = next(o for o in rendered if o["kind"] == "ProkrustPolicy")
        runtime = next(o for o in rendered if o["kind"] == "ServingRuntime")
        self.assertEqual(policy["spec"]["execution"]["serving"]["runtime"]["name"],
                         runtime["metadata"]["name"])
        self.assertFalse(any(o["kind"] == "InferenceService" for o in rendered))

    def test_temporal_graph_and_sources(self):
        paths = yaml.safe_load((DEFINITIONS / "kustomization.yaml").read_text())["resources"]
        objects = [yaml.safe_load((DEFINITIONS / path).read_text()) for path in paths]
        by_kind = {(obj["kind"], obj["metadata"]["name"]): obj["spec"] for obj in objects}
        self.assertEqual(len(by_kind), len(paths))
        self.assertEqual(len(paths), 8)
        self.assertTrue(all(o["metadata"]["namespace"] == "uci-retail" for o in objects))

        manifest = json.loads((ROOT / "manifest.json").read_text())["tables"]
        connection = by_kind["S3Connection", "uci-retail-s3"]
        graph = by_kind["Graph", "uci-retail"]
        preparation = by_kind["SnapshotPreparation", "uci-retail-v1"]
        query = by_kind["PredictionQuery", "next-products-90d"]
        self.assertEqual(query["graphRef"], {"name": "uci-retail"})
        self.assertEqual(query["graphRef"], preparation["graphRef"])
        self.assertEqual(set(preparation["tables"]), set(graph["tables"]))
        self.assertEqual(set(graph["tables"]), set(manifest))
        self.assertEqual(" ".join(query["pql"].split()),
                         "PREDICT LIST_DISTINCT(invoice_lines.product_id, 0, 90, days) "
                         "RANK TOP 10 FOR EACH customers.id")
        self.assertEqual(connection["prefix"], "datasets/uci-retail/v1/")
        values = yaml.safe_load((ROOT / "values.yaml").read_text())
        storage = values["workspace"]["storage"]
        self.assertEqual(storage["prefix"], "artifacts/uci-retail/")
        self.assertEqual(len({connection["expectedPrincipalArn"], storage["auth"]["roleArn"],
                              storage["ballistaAuth"]["roleArn"],
                              values["connectors"]["artifactAccess"]["s3"]["auth"]["roleArn"]}), 4)
        edges = set()
        for alias, ref in graph["tables"].items():
            table = by_kind["Table", ref["tableRef"]["name"]]
            self.assertEqual(table["primaryKey"], "id")
            self.assertEqual((table["featureTimePolicy"], table["eventTime"]),
                             ("RowEventTime", "created_at"))
            self.assertEqual(table["source"]["connectionRef"], {
                "apiVersion": "aws.sources.prokrust.ai/v1beta1", "kind": "S3Connection",
                "name": "uci-retail-s3",
            })
            self.assertEqual(table["source"]["selector"], {
                "schemaVersion": "v1",
                "config": {"kind": "object", "path": connection["prefix"] + manifest[alias]["path"]},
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
