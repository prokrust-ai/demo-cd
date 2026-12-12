"""Release selection and render checks use local fixtures without registry access."""
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts import select_release as release


SHA = "1" * 64
DIGEST = "sha256:" + SHA
REPOS = {
    "operator": "operator", "webApi": "web-api", "dataJob": "data-job",
    "batchPredictor": "batch-predictor", "batchPredictorCuda": "batch-predictor-cuda",
    "trainer": "trainer", "trainerCuda": "trainer-cuda", "modelServer": "model-server",
    "ballistaScheduler": "ballista-scheduler", "ballistaExecutor": "ballista-executor",
}


def image(repo):
    return f"ar.prokrust.io/prokrust/{repo}@{DIGEST}"


def selection():
    charts = yaml.safe_load(Path("apps/prokrust-system/kustomization.yaml").read_text())["helmCharts"]
    connectors = [c["name"] for c in charts if c["name"].startswith("connector-")]
    return {
        "version": "2.0.0-rc.1", "crdBundleSha256": SHA,
        "releaseVerification": {"mode": "enforce", "trustRevision": 1, "trustDigest": DIGEST,
                                "manifestDigest": DIGEST, "evidenceSecret": "prokrust-release-evidence-123456abcdef"},
        "charts": {name: {"ociDigest": DIGEST, "archiveSha256": SHA} for name in set(release.APPS.values())},
        "images": {role: image(repo) for role, repo in REPOS.items()},
        "connectors": {name: image(name) for name in connectors},
        "lock": {"uri": "oci://" + image("workspace-runtime-lock"), "digest": DIGEST},
    }


def package(name, version, filename="Chart.yaml"):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        metadata = f"name: {name}\nversion: {version}\n".encode()
        item = tarfile.TarInfo(f"{name}/{filename}")
        item.size = len(metadata)
        archive.addfile(item, io.BytesIO(metadata))
    return buf.getvalue()


class SelectionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.apps = self.root / "apps"
        shutil.copytree("apps", self.apps)
        self.s = selection()

    def test_apply_and_prepare_share_one_verified_archive_per_chart(self):
        archives = {}
        for name, pins in self.s["charts"].items():
            archives[name] = package(name, self.s["version"])
            pins["archiveSha256"] = hashlib.sha256(archives[name]).hexdigest()

        versions = release.connector_versions(release.sources(self.apps, self.s, updating=True))
        for name, version in versions.items():
            archives[name] = package(name, version)

        def helm(args, **kwargs):
            if args[0] == "cosign":
                self.assertIn("--certificate-identity", args)
                self.assertTrue(args[-1].endswith("@" + DIGEST))
                return subprocess.CompletedProcess(args, 0)
            name = args[2].split("/")[-1]
            self.assertEqual(args[:5], ["helm", "pull", f"{release.CHARTS}/{name}",
                                       "--version", versions.get(name, self.s["version"])])
            path = Path(args[-1]) / f"{name}-{args[4]}.tgz"
            path.write_bytes(archives[name])
            return subprocess.CompletedProcess(args, 0, "", "Digest: " + DIGEST + "\n")

        system = release.source(self.apps, "prokrust-system")
        original = yaml.safe_load(system.read_text())["helmCharts"][1:]
        release.apply(self.root, self.s)
        release.apply(self.root, self.s)
        self.assertEqual(json.loads((self.root / "release.json").read_text()), self.s)
        self.assertEqual(yaml.safe_load(system.read_text())["helmCharts"][1:], original)
        with patch.object(subprocess, "run", side_effect=helm) as run:
            release.pin_connectors(self.apps, self.s)
            self.assertEqual(run.call_count, 2 * len(versions))
            run.reset_mock()
            release.prepare(self.apps, self.s)
            self.assertEqual(run.call_count, 3 + len(versions))
        for app, name in release.APPS.items():
            metadata = self.apps / app / "charts" / name / "Chart.yaml"
            self.assertEqual(yaml.safe_load(metadata.read_text())["version"], self.s["version"])
            chart = yaml.safe_load(release.source(self.apps, app).read_text())["helmCharts"][0]
            self.assertNotIn("repo", chart)
            self.assertNotIn("version", chart)
        for chart, old in zip(yaml.safe_load(system.read_text())["helmCharts"][1:], original, strict=True):
            self.assertEqual(chart, {k: v for k, v in old.items() if k not in {"repo", "version"}})
            path = system.parent / "charts" / chart["name"] / "Chart.yaml"
            self.assertEqual(yaml.safe_load(path.read_bytes())["version"], old["version"])

    def test_connector_verification_failure_keeps_previous_pins(self):
        release.apply(self.root, self.s)
        path = release.connector_lock(self.apps)
        path.write_text("{}")
        with patch.object(subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 0, "Digest: " + DIGEST, ""),
                subprocess.CalledProcessError(1, "cosign")]):
            with self.assertRaises(subprocess.CalledProcessError):
                release.pin_connectors(self.apps, self.s)
        self.assertEqual(path.read_text(), "{}")
        with self.assertRaisesRegex(ValueError, "Connector chart set"):
            release.prepare(self.apps, self.s)

    def test_reject_mixed_or_unverified_inputs(self):
        mutations = [
            lambda s: s.update(extra="unexpected"),
            lambda s: s["images"].update(operator=image("trainer")),
            lambda s: s["releaseVerification"].update(mode="off"),
            lambda s: s["releaseVerification"].update(trustRevision=0),
            lambda s: s["charts"].pop("prokrust-workspace"),
            lambda s: s["connectors"].pop("connector-s3"),
            lambda s: s["lock"].update(uri="latest"),
        ]
        for mutate in mutations:
            invalid = deepcopy(self.s)
            mutate(invalid)
            with self.assertRaises(ValueError):
                release.apply(self.root, invalid)
        self.assertFalse((self.root / "release.json").exists())
        release.apply(self.root, self.s)
        path = release.source(self.apps, "uci-retail")
        path.write_text(path.read_text().replace(self.s["version"], "1.2.3"))
        with self.assertRaisesRegex(ValueError, "uci-retail core version"):
            release.prepare(self.apps, self.s)

    def test_reject_retagged_modified_and_unsafe_archives(self):
        name = "prokrust-system"
        version = self.s["version"]
        archive = self.root / f"{name}-{version}.tgz"
        pins = self.s["charts"][name]
        with patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "Digest: sha256:" + "2" * 64, "")
            with self.assertRaisesRegex(ValueError, "OCI digest"):
                release.pull(self.root, name, version, pins)
            run.return_value = subprocess.CompletedProcess([], 0, "Digest: " + DIGEST, "")
            archive.write_bytes(package(name, version, "../outside"))
            with self.assertRaisesRegex(ValueError, "archive hash"):
                release.pull(self.root, name, version, pins)
            pins["archiveSha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                release.pull(self.root, name, version, pins)


def obj(kind, name, **fields):
    return dict(kind=kind, metadata={"name": name}, **fields)


def deployment(name, container, ref, **pod):
    target = dict(name=container, image=ref)
    pod["containers"] = [target]
    return obj("Deployment", name, spec={"template": {"spec": pod}}), target


class RenderTest(unittest.TestCase):
    def test_controller_proof_and_connector_registration(self):
        s = selection()
        s["connectors"] = {"connector-s3": image("connector-s3")}
        versions = {"connector-s3": "1.0.1"}
        docs = []
        proof = dict(s["releaseVerification"], version=s["version"], operator=image("operator"),
                     webApi=image("web-api"), crdBundleSha256=SHA)
        secret = proof.pop("evidenceSecret")
        producers = {role: {"images": [ref for key, ref in s["images"].items() if key.startswith(role)]}
                     for role in ("dataJob", "trainer", "batchPredictor")}
        for name in ("prokrust-application-controller", "prokrust-ballista-cluster-controller"):
            volumes = [{"name": "release-evidence", "secret": {"secretName": secret}}]
            doc, target = deployment(name, "operator", image("operator"), volumes=volumes)
            target["env"] = [{"name": "PROKRUST_RELEASE_VERIFICATION", "value": json.dumps(proof)},
                             {"name": "RP_PRODUCER_PROVENANCE", "value": json.dumps(producers)}]
            target["volumeMounts"] = [{"name": "release-evidence", "mountPath": "/var/run/prokrust-release",
                                       "readOnly": True}]
            docs.append(doc)
        docs.append(deployment("prokrust-web-api", "web-api", image("web-api"))[0])
        docs.append(deployment("prokrust-system-connector-s3", "controller", image("connector-s3"))[0])
        descriptor = json.dumps({"runtimeImages": [{"role": role, "digest": DIGEST}
                                                   for role in ("runtime", "controller")]})
        registration = {"id": "prokrust.ai/s3", "release": "1.0.1",
                        "descriptor": {"file": "descriptor.json",
                                       "sha256": "sha256:" + hashlib.sha256(descriptor.encode()).hexdigest()}}
        docs.append(obj("ConfigMap", "prokrust-connector-s3-registry",
                        data={"descriptor.json": descriptor, "registration.json": json.dumps(registration)}))
        release.check_system(docs, s, versions)
        with self.assertRaisesRegex(ValueError, "registration mismatch"):
            release.check_system(docs, s, {"connector-s3": "1.0.2"})
        wrong = deepcopy(s)
        wrong["connectors"]["connector-s3"] = image("connector-s3").replace(SHA, "2" * 64)
        with self.assertRaisesRegex(ValueError, "connector-s3 image mismatch"):
            release.check_system(docs, wrong, versions)
        wrong = deepcopy(s)
        wrong["releaseVerification"]["trustRevision"] += 1
        with self.assertRaisesRegex(ValueError, "verification pins"):
            release.check_system(docs, wrong, versions)
        volumes[0]["secret"]["secretName"] = "stale"
        with self.assertRaisesRegex(ValueError, "evidence mismatch"):
            release.check_system(docs, s, versions)

    def test_workspace_lock_and_images(self):
        s = selection()
        execution = {"images": dict(s["images"]), "release": {"lock": dict(s["lock"]), "mode": "Qualification"},
                     "serving": {"runtime": {"name": "model"}}, "ballista": {"clusterName": "default"}}
        del execution["images"]["webApi"]
        docs = [obj("ProkrustPolicy", "default", spec={"execution": execution}),
                obj("BallistaCluster", "default", spec={"schedulerImage": image("ballista-scheduler"),
                                                       "executorImage": image("ballista-executor")}),
                obj("ServingRuntime", "model", spec={"containers": [{"name": "kserve-container",
                                                                     "image": image("model-server")}]})]
        release.check_workspace(docs, s, "example")
        execution["release"]["lock"]["digest"] = "sha256:" + "2" * 64
        with self.assertRaisesRegex(ValueError, "images or lock"):
            release.check_workspace(docs, s, "example")
