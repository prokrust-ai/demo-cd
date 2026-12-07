"""Check the named inputs of the declarative TheLook workload before sync."""
from datetime import datetime, timedelta
from pathlib import Path
import unittest

import yaml


ROOT = Path("apps/thelook-ecommerce/definitions")


class TheLookWorkloadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        paths = yaml.safe_load((ROOT / "kustomization.yaml").read_text())["resources"]
        cls.objects = {}
        for path in paths:
            obj = yaml.safe_load((ROOT / path).read_text())
            key = (obj["kind"], obj["metadata"]["name"])
            if key in cls.objects:
                raise ValueError(f"Duplicate TheLook resource {key}")
            cls.objects[key] = obj

    def source(self, consumer, ref, kind):
        self.assertEqual(ref.get("kind", kind), kind)
        self.assertNotIn("expected", ref)
        producer = self.objects[kind, ref["name"]]
        self.assertEqual(producer["metadata"]["namespace"], consumer["metadata"]["namespace"])
        wave = "argocd.argoproj.io/sync-wave"
        self.assertLess(int(producer["metadata"]["annotations"][wave]),
                        int(consumer["metadata"]["annotations"][wave]))
        return producer

    def test_batch_uses_study_and_same_preparation(self):
        batch, = [v for (kind, _), v in self.objects.items() if kind == "PredictionRun"]
        study = self.source(batch, batch["spec"]["modelSource"], "TrainingStudy")
        template = study["spec"]["template"]
        self.assertEqual(template["queryRef"]["name"], "personal-recommendations-90d")
        self.assertNotIn("queryRef", batch["spec"])  # Inherit the winning model's query.
        query = self.source(study, template["queryRef"], "PredictionQuery")
        self.assertEqual(batch["spec"]["graphSnapshotSource"], template["graphSnapshotSource"])
        prep = self.source(study, template["graphSnapshotSource"], "SnapshotPreparation")
        self.assertEqual(query["spec"]["graphRef"], prep["spec"]["graphRef"])
        graph = self.source(prep, prep["spec"]["graphRef"], "Graph")
        self.assertEqual(set(prep["spec"]["tables"]), set(graph["spec"]["tables"]))
        for table in graph["spec"]["tables"].values():
            obj = self.source(graph, table["tableRef"], "Table")
            self.source(obj, obj["spec"]["source"]["connectionRef"], "BigQueryConnection")

        coverage = prep["spec"]["coverage"]
        start = datetime.fromisoformat(coverage["completeFrom"])
        through = datetime.fromisoformat(coverage["completeThrough"])
        anchor = datetime.fromisoformat(batch["spec"]["anchorTime"])
        self.assertLessEqual(start, datetime.fromisoformat(template["anchors"]["start"]))
        self.assertLessEqual(datetime.fromisoformat(template["anchors"]["end"]) + timedelta(days=90), through)
        self.assertLessEqual(start, anchor)
        self.assertLessEqual(anchor, through)
