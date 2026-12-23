"""Exercise the candidate render, including release selection without registry access."""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts import select_release as release


GENERATED = Path(os.getenv("RENDERED_APPS", "generated"))
UCI_PREDICT = {
    "apiGroups": ["ml.prokrust.ai"], "resources": ["inferenceendpoints"],
    "resourceNames": ["uci-post-purchase-v2-14d"], "verbs": ["predict"],
}


def documents(app):
    content = (GENERATED / app / "manifests.yaml").read_text()
    return [doc for doc in yaml.safe_load_all(content) if doc]


def package(directory, name, version, files):
    path = directory / f"{name}-{version}.tgz"
    with tarfile.open(path, "w:gz") as archive:
        for filename, body in files.items():
            raw = (body if isinstance(body, str) else yaml.safe_dump(body)).encode()
            item = tarfile.TarInfo(f"{name}/{filename}")
            item.size = len(raw)
            archive.addfile(item, io.BytesIO(raw))
    return path


def chart_files(name, s, evidence):
    """Minimal packaged chart tree using the real candidate's public evidence."""
    metadata = {"name": name, "version": s["version"]}
    files = {"Chart.yaml": metadata}
    if name == "prokrust-workspace":
        images = dict(s["images"])
        del images["webApi"]
        files["files/workspace-release.json"] = json.dumps({
            "images": images, "operatorImage": images["operator"], "lock": s["lock"],
        })
        return files
    deps, locks = [], []
    system = name == "prokrust-system"
    if system:
        files["files/runtime-evidence.json"] = evidence
        deps.append({"name": "web-api"})
        locks.append({"name": "web-api"})
    else:
        files["values.yaml"] = {"crdBundleSha256": s["crdBundleSha256"]}
    for provider, version in s["connectorVersions"].items():
        slug = provider.removeprefix("connector-")
        child = provider if system else f"prokrust-{slug}-crds"
        lock = {"name": child, "version": version, "repository": release.CHARTS}
        locks.append(lock)
        dep = dict(lock, condition="features.connectors." + slug)
        if system:
            dep["alias"] = slug
        deps.append(dep)
        files[f"charts/{child}/Chart.yaml"] = {"name": child, "version": version, "appVersion": version}
    metadata["dependencies"] = deps
    files["Chart.lock"] = {"dependencies": locks}
    return files


class SelectionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.apps = self.root / "apps"
        shutil.copytree("apps", self.apps)
        self.s = json.loads(Path("release.json").read_text())

    def helm(self, args, **kwargs):
        name = args[2].split("/")[-1]
        self.assertEqual(args[:5], ["helm", "pull", f"{release.CHARTS}/{name}", "--version", self.s["version"]])
        path = self.root / f"{name}-{args[4]}.tgz"
        shutil.copy(path, args[-1])
        digest = self.s["charts"][name]["ociDigest"]
        return subprocess.CompletedProcess(args, 0, "", f"Digest: {digest}\n")

    def test_derive_apply_and_prepare_share_verified_core_archives(self):
        s = self.s
        name = "prokrust-release-evidence-" + s["evidenceSha256"][:16]
        evidence = release.resource(documents("prokrust-system"), "ConfigMap", name)["data"]["evidence.json"]
        for chart, pins in s["charts"].items():
            files = chart_files(chart, s, evidence)
            path = package(self.root, chart, s["version"], files)
            pins["archiveSha256"] = release.sha(path.read_bytes())
        with patch.object(subprocess, "run", side_effect=self.helm) as run:
            self.assertEqual(release.derive(self.root, s["version"]), s)
            self.assertEqual(run.call_count, 3)
            run.reset_mock()
            release.apply(self.root, s)
            release.apply(self.root, s)
            self.assertEqual(json.loads((self.root / "release.json").read_text()), s)
            if "modelServerCuda" in s["images"]:
                missing = deepcopy(s)
                del missing["images"]["modelServerCuda"]
                with self.assertRaisesRegex(ValueError, "Core release selection mismatch"):
                    release.prepare(self.apps, missing)
                run.reset_mock()
            release.prepare(self.apps, s)
            self.assertEqual(run.call_count, 3)
        for app, name in release.APPS.items():
            path = self.apps / app / "charts" / name / "Chart.yaml"
            self.assertEqual(yaml.safe_load(path.read_text())["version"], s["version"])
            chart, = yaml.safe_load(release.source(self.apps, app).read_text())["helmCharts"]
            self.assertNotIn("repo", chart)
            self.assertNotIn("version", chart)
        # A mismatched CRD may never be adopted under a matching controller name.
        crds = chart_files("prokrust-crds", s, evidence)
        crds["charts/prokrust-github-crds/Chart.yaml"]["appVersion"] = "9.9.9"
        package(self.root, "prokrust-crds", s["version"], crds)
        with patch.object(subprocess, "run", side_effect=self.helm):
            with self.assertRaisesRegex(ValueError, "dependency mismatch"):
                release.derive(self.root, s["version"])
        package(self.root, "prokrust-crds", s["version"], chart_files("prokrust-crds", s, evidence))
        # Image references in the manifest alone do not prove those images.
        system = chart_files("prokrust-system", s, json.dumps(dict(json.loads(evidence), images=[])))
        package(self.root, "prokrust-system", s["version"], system)
        with patch.object(subprocess, "run", side_effect=self.helm):
            with self.assertRaisesRegex(ValueError, "Missing runtime image proof"):
                release.derive(self.root, s["version"])

    def test_apply_updates_all_pins_without_rewriting_controller_settings(self):
        values = self.apps / "prokrust-system/values.yaml"
        original = values.read_bytes()
        self.s["version"] = "2.3.4-rc.1"
        release.apply(self.root, self.s)
        self.assertEqual(values.read_bytes(), original)
        release.sources(self.apps, self.s)
        path = release.source(self.apps, "uci-retail")
        path.write_text(path.read_text().replace(self.s["version"], "1.2.3"))
        with self.assertRaisesRegex(ValueError, "uci-retail core version"):
            release.prepare(self.apps, self.s)

    def test_reject_shadow_charts_and_disabled_providers(self):
        for app in ("prokrust-crd", "prokrust-system"):
            path = release.source(self.apps, app)
            original = path.read_text()
            spec = yaml.safe_load(original)
            spec["helmCharts"].append({"name": "connector-github"})
            path.write_text(yaml.safe_dump(spec))
            with self.assertRaisesRegex(ValueError, "must use only"):
                release.sources(self.apps, self.s)
            path.write_text(original)
            values = path.parent / "values.yaml"
            original = values.read_text()
            values.write_text(original.replace("github: true", "github: false"))
            with self.assertRaisesRegex(ValueError, "must enable"):
                release.sources(self.apps, self.s)
            values.write_text(original)

    def test_reject_mixed_or_unverified_inputs(self):
        mutations = [
            lambda s: s.update(extra="unexpected"),
            lambda s: s["images"].update(operator=s["images"]["trainer"]),
            lambda s: s["releaseVerification"].update(mode="off"),
            lambda s: s["releaseVerification"].update(trustRevision=1),
            lambda s: s["releaseVerification"].update(evidenceSecret="stale"),
            lambda s: s["charts"].pop("prokrust-workspace"),
            lambda s: s["connectors"].pop("connector-s3"),
            lambda s: s["connectorVersions"].pop("connector-postgres"),
            lambda s: s["lock"].update(uri="latest"),
        ]
        for mutate in mutations:
            invalid = deepcopy(self.s)
            mutate(invalid)
            with self.assertRaises(ValueError):
                release.apply(self.root, invalid)
        self.assertFalse((self.root / "release.json").exists())

    def test_optional_cuda_server_must_use_its_own_image(self):
        images = self.s["images"]
        images.pop("modelServerCuda", None)
        release.validate(self.s)
        images["modelServerCuda"] = images["modelServer"]
        with self.assertRaisesRegex(ValueError, "Invalid image for modelServerCuda"):
            release.validate(self.s)
        images["modelServerCuda"] = images["modelServer"].replace("model-server@", "model-server-cuda@")
        with self.assertRaisesRegex(ValueError, "digests must differ"):
            release.validate(self.s)
        del images["modelServer"]
        with self.assertRaisesRegex(ValueError, "runtime image roles"):
            release.validate(self.s)

    def test_reject_private_connector_outside_the_rollback_set(self):
        self.s["connectors"]["connector-s3"] = release.REGISTRY + "connector-s3@sha256:" + "0" * 64
        with self.assertRaisesRegex(ValueError, "Invalid image for connector-"):
            release.validate(self.s)

    def test_reject_retagged_modified_and_unsafe_archives(self):
        name, version = "prokrust-system", self.s["version"]
        pins = self.s["charts"][name]
        with patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "Digest: sha256:" + "2" * 64, "")
            with self.assertRaisesRegex(ValueError, "OCI digest"):
                release.pull(self.root, name, version, pins)
            run.return_value = subprocess.CompletedProcess([], 0, "Digest: " + pins["ociDigest"], "")
            archive = package(self.root, name, version, {"../outside": "unsafe"})
            with self.assertRaisesRegex(ValueError, "archive hash"):
                release.pull(self.root, name, version, pins)
            pins["archiveSha256"] = release.sha(archive.read_bytes())
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                release.pull(self.root, name, version, pins)


class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.selection = json.loads(Path("release.json").read_text())
        cls.system = documents("prokrust-system")

    def test_single_ownership_and_bundled_proofs(self):
        s = self.selection
        self.assertEqual(len(s["connectors"]), 12)
        crds = documents("prokrust-crd")
        release.check_crds(crds)
        github = release.resource(crds, "CustomResourceDefinition", "githubconnections.sources.prokrust.ai")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            release.check_crds(crds + [github])
        release.check_system(self.system, s)
        cfg = release.resource(self.system, "ConfigMap", "prokrust-connector-github-registry")
        with self.assertRaisesRegex(ValueError, "Unexpected connector registries"):
            release.check_system(self.system + [cfg], s)
        docs = deepcopy(self.system)
        name = "prokrust-release-evidence-" + s["evidenceSha256"][:16]
        release.resource(docs, "ConfigMap", name)["data"]["evidence.json"] += " "
        with self.assertRaisesRegex(ValueError, "Rendered evidence mismatch"):
            release.check_system(docs, s)
        wrong = deepcopy(s)
        wrong["releaseVerification"]["trustRevision"] += 1
        with self.assertRaisesRegex(ValueError, "verification pins"):
            release.check_system(self.system, wrong)

    def test_operator_and_web_api_must_mount_each_registration_read_only(self):
        for name in ("prokrust-application-controller", "prokrust-web-api"):
            docs = deepcopy(self.system)
            pod = release.resource(docs, "Deployment", name)["spec"]["template"]["spec"]
            mounts = pod["containers"][0]["volumeMounts"]
            github = next(m for m in mounts if m["mountPath"].endswith("/github"))
            github["readOnly"] = False
            with self.assertRaisesRegex(ValueError, "registry mount mismatch"):
                release.check_system(docs, self.selection)

    def test_reject_modified_schemas_and_unexpected_runtime_grants(self):
        for key in ("connection-v1.json", "selector-v1.json"):
            docs = deepcopy(self.system)
            cfg = release.resource(docs, "ConfigMap", "prokrust-connector-redshift-registry")
            cfg["data"][key] += " "
            with self.assertRaisesRegex(ValueError, "schema mismatch"):
                release.check_system(docs, self.selection)
        docs = deepcopy(self.system)
        settings = release.resource(docs, "ConfigMap", "prokrust-system-connector-adls-settings")["data"]
        config = json.loads(settings["settings.json"])
        config["workspaceRbacBindings"] = ["uci-retail"]
        settings["settings.json"] = json.dumps(config)
        with self.assertRaisesRegex(ValueError, "must remain unbound"):
            release.check_system(docs, self.selection)

    def test_cutover_requires_idle_replacement_even_when_ballista_version_matches(self):
        app = "uci-retail"
        before = documents(app)
        after = deepcopy(before)
        cluster = release.resource(after, "BallistaCluster", "default")["spec"]
        cluster["capacity"] = {"mode": "AlwaysOn"}
        self.assertEqual(release.ballista_changes(before, after, app), [])
        cluster["executorImage"] = "changed"
        cluster["schedulerImage"] = "changed"
        self.assertEqual(release.ballista_changes(before, after, app), ["executorImage", "schedulerImage"])
        self.assertEqual(release.ballista_changes(after, before, app), ["executorImage", "schedulerImage"])
        release.resource(after, "ArtifactStore", "default")["spec"].clear()
        with self.assertRaisesRegex(ValueError, "immutable ArtifactStore"):
            release.ballista_changes(before, after, app)

    def test_browser_inventory_can_list_every_registered_connection_kind(self):
        # ConnectionsPanel requests every kind, including empty collections.
        expected = set()
        for connector in self.selection["connectors"]:
            registry = release.resource(self.system, "ConfigMap", f"prokrust-{connector}-registry")
            for kind in json.loads(registry["data"]["descriptor.json"])["connectionKinds"]:
                expected.add((kind["apiVersion"].split("/")[0], kind["plural"]))

        for app in ("uci-retail", "thelook-ecommerce"):
            docs = documents(app)
            for identity in ("demo-guest", "demo-admin"):
                with self.subTest(workspace=app, identity=identity):
                    access = release.resource(docs, "ProkrustAccessBinding", identity)
                    account = access["spec"]["serviceAccountRef"]["name"]
                    binding = release.resource(docs, "RoleBinding", account)
                    self.assertIn({"kind": "ServiceAccount", "name": account, "namespace": app},
                                  binding["subjects"])
                    self.assertEqual(binding["roleRef"]["kind"], "Role")
                    role = release.resource(docs, "Role", binding["roleRef"]["name"])
                    self.assertEqual(role["metadata"]["namespace"], app)
                    listed = set()
                    for rule in role["rules"]:
                        if identity == "demo-guest" and not (app == "uci-retail" and rule == UCI_PREDICT):
                            self.assertLessEqual(set(rule["verbs"]), {"get", "list", "watch"})
                        if "list" in rule["verbs"] and not rule.get("resourceNames"):
                            listed.update((group, name) for group in rule["apiGroups"]
                                          for name in rule["resources"])
                    self.assertFalse(expected - listed, f"Missing browser list grants: {sorted(expected - listed)}")

    def test_predict_is_limited_to_the_two_uci_browser_accounts_and_one_endpoint(self):
        grants, subjects = [], []
        accounts = {"prokrust-ui-admin", "prokrust-demo-reviewer"}
        for app in release.APPS:
            for obj in documents(app):
                namespace = obj["metadata"].get("namespace")
                name = obj["metadata"]["name"]
                if obj["kind"] in ("Role", "ClusterRole"):
                    for rule in obj.get("rules", []):
                        if ({"ml.prokrust.ai", "*"}.intersection(rule.get("apiGroups", []))
                                and {"inferenceendpoints", "*"}.intersection(rule.get("resources", []))
                                and {"predict", "*"}.intersection(rule["verbs"])):
                            self.assertEqual(rule, UCI_PREDICT)
                            grants.append((obj["kind"], namespace, name))
                elif obj["kind"] == "RoleBinding" and namespace == "uci-retail":
                    ref = obj["roleRef"]
                    if ref["kind"] == "Role" and ref["name"] in accounts:
                        subjects.extend((ref["name"], subject) for subject in obj["subjects"])
        self.assertCountEqual(grants, [("Role", "uci-retail", a) for a in accounts])
        self.assertCountEqual(subjects, [
            (a, {"kind": "ServiceAccount", "namespace": "uci-retail", "name": a}) for a in accounts
        ])

    def test_playground_connects_the_web_api_to_uci_only(self):
        capabilities = release.resource(self.system, "ConfigMap", "prokrust-ui-capabilities")
        self.assertEqual(json.loads(capabilities["data"]["playground.json"]), {"enabled": True})
        web = release.resource(self.system, "Deployment", "prokrust-web-api")["spec"]["template"]
        self.assertEqual(web["metadata"]["labels"]["prokrust.ai/inference-playground"], "true")
        api = next(c for c in web["spec"]["containers"] if c["name"] == "web-api")
        self.assertIn({"name": "PROKRUST_INFERENCE_PLAYGROUND", "value": "true"}, api["env"])
        policies = [
            (obj["metadata"]["namespace"], obj["metadata"]["name"])
            for docs in (self.system, documents("uci-retail"), documents("thelook-ecommerce"))
            for obj in docs if obj["kind"] == "NetworkPolicy" and "playground" in obj["metadata"]["name"]
        ]
        self.assertCountEqual(policies, [
            ("prokrust-system", "prokrust-web-api-playground-egress"),
            ("uci-retail", "prokrust-serving-playground-ingress"),
        ])

    def test_playground_egress_matches_only_the_uci_v2_predictor_service(self):
        policy = release.resource(self.system, "NetworkPolicy", "prokrust-web-api-playground-egress")
        self.assertEqual(policy["spec"], {
            "podSelector": {"matchLabels": {
                "app.kubernetes.io/name": "prokrust-web-api",
                "prokrust.ai/inference-playground": "true",
            }},
            "policyTypes": ["Egress"],
            "egress": [{
                "ports": [{"protocol": "TCP", "port": 8080}],
                "to": [{
                    "namespaceSelector": {"matchLabels": {
                        "kubernetes.io/metadata.name": "uci-retail",
                        "prokrust.ai/installation": "prokrust-system",
                    }},
                    "podSelector": {"matchLabels": {"app": "isvc.uci-post-purchase-v2-14d-predictor"}},
                }],
            }],
        })

    def test_workspace_locks_runtime_retention_and_discovery(self):
        for app in ("uci-retail", "thelook-ecommerce"):
            docs = documents(app)
            release.check_workspace(docs, self.selection, app)
            path = Path("apps") / app / "retained-serving-runtime.yaml"
            retained = list(yaml.safe_load_all(path.read_text()))
            self.assertTrue(retained)
            execution = release.resource(docs, "ProkrustPolicy", "default")["spec"]["execution"]
            for previous in retained:
                self.assertIn(previous, docs)
                projection = {k: previous[k] for k in ("apiVersion", "kind", "spec")}
                projection["namespace"] = app
                digest = release.sha(json.dumps(projection, sort_keys=True, separators=(",", ":")).encode())
                self.assertEqual(previous["metadata"]["name"], "prokrust-serving-v1-" + digest[:12])
                self.assertEqual(previous["metadata"]["annotations"]["prokrust.ai/content-digest"], "sha256:" + digest)
                self.assertNotEqual(previous["metadata"]["name"], execution["serving"]["runtime"]["name"])
            if "modelServerCuda" in self.selection["images"]:
                changed = deepcopy(docs)
                spec = release.resource(changed, "ProkrustPolicy", "default")["spec"]
                del spec["execution"]["images"]["modelServerCuda"]
                with self.assertRaisesRegex(ValueError, "images or lock"):
                    release.check_workspace(changed, self.selection, app)
            wrong = deepcopy(self.selection)
            wrong["lock"]["digest"] = "sha256:" + "3" * 64
            with self.assertRaisesRegex(ValueError, "images or lock"):
                release.check_workspace(docs, wrong, app)
            rules = release.resource(docs, "Role", "prokrust-connector-provisioning")["rules"]
            next(r for r in rules if "postgresconnections" in r["resources"])["verbs"].append("create")
            with self.assertRaisesRegex(ValueError, "read-only postgres"):
                release.check_workspace(docs, self.selection, app)
