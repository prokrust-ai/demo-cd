#!/usr/bin/env python3
"""Select a verified release and check the exact inputs and outputs of Demo rendering."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

import yaml


APPS = {"prokrust-crd": "prokrust-crds", "prokrust-system": "prokrust-system",
        "thelook-ecommerce": "prokrust-workspace", "uci-retail": "prokrust-workspace"}
ROLES = ("operator", "ballistaScheduler", "ballistaExecutor", "dataJob",
         "batchPredictor", "batchPredictorCuda", "trainer", "trainerCuda", "modelServer", "webApi")
# Only GitHub uses a standalone provider CRD chart in this core release.
CRD_PROVIDERS = {"prokrust-github-crds": "connector-github"}
CHARTS = "oci://ar.prokrust.io/charts"
REGISTRY = "ar.prokrust.io/prokrust/"
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-rc\.[1-9][0-9]*)?"
HASH = r"[a-f0-9]{64}"
DIGEST = "sha256:" + HASH
ISSUER = "https://token.actions.githubusercontent.com"
PRODUCT_SIGNER_PATTERN = (
    r"^https://github\.com/prokrust-ai/github-workflows/\.github/workflows/publish\.yml"
    r"@refs/tags/v1\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)
# Only these already published charts can use the previous repository name.
PRE_RENAME_TAGS = {
    "sha256:e57718d871b951290d2666d92f4a6406c4f135693305b8d2fb497b29c081cb6b": "v1.0.1",  # connector-synthetic 1.6.0-rc.3
    "sha256:0a0dbf67d99a595e30ab20af4bd334ec745bf0b4996a3356a53712a088248438": "v1.0.4",  # connector-bigquery 1.7.0
    "sha256:8fd624842cd7ce84d39d7ee74de55b2df5bd8e4d8faa30e530c6e42ee029f017": "v1.0.4",  # connector-gcs 1.6.0
    "sha256:ac2e79a378710b5f6081a93cf0df0af187f30cc024a391e81d8d28214b7352c0": "v1.0.4",  # connector-iceberg 1.6.0
    "sha256:4c20d089fba19b59a1fdac61b5859e657da93abb8646ee797ff168a53b814c41": "v1.0.4",  # connector-paimon 1.6.0
    "sha256:70991f7db804543768702dacbc7b7ae90fd3a9eed2ede68f18bd47ecc594a01e": "v1.0.4",  # connector-s3 1.6.0
    "sha256:5908b313ba1eda8aaae15aa05e632ebe0fdc3bc0b58dec1068c6918d75391f3e": "v1.0.4",  # connector-synthetic 1.6.0
}
LEGACY_SIGNER = "https://github.com/prokrust-ai/helm-charts/.github/workflows/publish.yaml@refs/heads/main"
# The two reviewed releases before product publication. Never extend this rollback list.
LEGACY_CHARTS = {
    ("connector-bigquery", "1.7.0-rc.1"): "sha256:fdeae4eeb8961fcc96a51144cf2c3638aedbd43a6146625eaed37bd6d33fe71f",
    ("connector-bigquery", "1.7.0-rc.2"): "sha256:adfa5eb9a61f2f097a3253a483d3626323f63c9bc8b47f2698b3280dac4c931b",
    ("connector-gcs", "1.6.0-rc.1"): "sha256:2b75c5d9479ae6346cc6a0ce212be9ccb587a0fd5c349684e6d48483fcd3aa33",
    ("connector-gcs", "1.6.0-rc.2"): "sha256:19f581451979970e0e8cff44637a91da38a9114190d1a2fdcc2a3eccda1c9e92",
    ("connector-iceberg", "1.6.0-rc.1"): "sha256:5e5637042c2415c5cbf8e0b0e1d464dd933f29a6c20be73e82894422945dee6f",
    ("connector-iceberg", "1.6.0-rc.2"): "sha256:fef926b84c5fb95ad7e006ecd16d19715c72bb3f8e7b2e86eb68564455704790",
    ("connector-paimon", "1.6.0-rc.1"): "sha256:6f01d4b3e8b15bb152c5058bd93217753ec1eceba2bbe5aefe27003c0128606d",
    ("connector-paimon", "1.6.0-rc.2"): "sha256:a41e9adb68b6f18bc75004d85ed2b947b596b1123e852863abb2a6a850fa87b2",
    ("connector-s3", "1.6.0-rc.1"): "sha256:4fa750051b46ce2103a5cea3359dbf73e0154565d829fee76b0f71b1565f61aa",
    ("connector-s3", "1.6.0-rc.2"): "sha256:7c0db394cfcf3b7481c7a516ce50c348fcb3a4dd481fcbcd6449af0e78a65c21",
    ("connector-synthetic", "1.6.0-rc.1"): "sha256:bf91819f023cc9c63fd3f97163c766066425ec871e3086fd56e7230fbf44ac7b",
    ("connector-synthetic", "1.6.0-rc.2"): "sha256:68bb2da10804ed9ca166e9bda43818343c808a0548ba1aa54611b9955a695253",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate(s):
    # Only publish the public selection. Never copy credentials or evidence to Git.
    require(set(s) == {"version", "charts", "images", "connectors", "lock",
                       "crdBundleSha256", "releaseVerification"}, "Unexpected release fields")
    require(re.fullmatch(VERSION, s["version"]) and re.fullmatch(HASH, s["crdBundleSha256"]),
            "Invalid version or CRD bundle hash")
    require(set(s["charts"]) == set(APPS.values()), "Expected all three core charts")
    for name, pins in s["charts"].items():
        require(set(pins) == {"ociDigest", "archiveSha256"}
                and re.fullmatch(DIGEST, pins["ociDigest"]) and re.fullmatch(HASH, pins["archiveSha256"]),
                f"Invalid chart pins for {name}")
    lock = s["lock"]
    require(set(lock) == {"uri", "digest"} and re.fullmatch(DIGEST, lock["digest"])
            and re.fullmatch(re.escape(f"oci://{REGISTRY}workspace-runtime-lock@") + DIGEST, lock["uri"]),
            "Invalid workspace lock")
    proof = s["releaseVerification"]
    require(set(proof) == {"mode", "trustRevision", "evidenceSecret", "trustDigest", "manifestDigest"}
            and proof["mode"] == "enforce"
            and type(proof["trustRevision"]) is int and proof["trustRevision"] > 0
            and re.fullmatch(DIGEST, proof["trustDigest"]) and re.fullmatch(DIGEST, proof["manifestDigest"])
            and re.fullmatch(r"prokrust-release-evidence-[a-f0-9]{12}", proof["evidenceSecret"]),
            "Invalid release verification pins")
    require(set(s["images"]) == set(ROLES), "Expected all runtime images")
    require(s["connectors"] and all(re.fullmatch(r"connector-[a-z0-9-]+", name) for name in s["connectors"]),
            "Invalid connector name")
    for role, image in {**s["images"], **s["connectors"]}.items():
        repo = re.sub("[A-Z]", lambda m: "-" + m[0].lower(), role)
        require(re.fullmatch(re.escape(f"{REGISTRY}{repo}@") + DIGEST, image), f"Invalid image for {role}")


def source(apps, app):
    return apps / app / "kustomization.yaml"


def system_values(apps):
    return apps / "prokrust-system" / "values.yaml"


def sources(apps, s, *, updating=False):
    specs = {}
    for app, name in APPS.items():
        spec = yaml.safe_load(source(apps, app).read_text())
        require(not spec.get("helmGlobals"), f"{app} must use the default local charts directory")
        charts = spec["helmCharts"]
        names = {name}
        if app == "prokrust-system":
            names.update(s["connectors"])
        if app == "prokrust-crd":
            names.update(chart for chart, provider in CRD_PROVIDERS.items() if provider in s["connectors"])
        require(len(charts) == len(names) and {c["name"] for c in charts} == names,
                f"{app} chart set does not match selection")
        for chart in charts:
            require(chart["repo"] == CHARTS and re.fullmatch(VERSION, chart["version"]),
                    f"{app} requires a pinned chart")
            if chart["name"] == name and not updating:
                require(chart["version"] == s["version"], f"{app} core version mismatch")
        specs[app] = spec
    versions = connector_versions(specs)
    for chart, provider in CRD_PROVIDERS.items():
        if provider in versions:
            require(versions[chart] == versions[provider], f"{provider} CRD and controller versions differ")
    if not updating:
        require(yaml.safe_load(system_values(apps).read_text())["releaseVerification"]
                == s["releaseVerification"], "System verification values mismatch")
    return specs


def apply(root, s):
    validate(s)
    apps = root / "apps"
    specs = sources(apps, s, updating=True)
    changes = {}
    for app, name in APPS.items():
        path = source(apps, app)
        # Preserve comments and indentation. Check the parsed result before any write.
        chart = next(c for c in specs[app]["helmCharts"] if c["name"] == name)
        chart["version"] = s["version"]
        pattern = rf"(^ *- name: {name}\n +repo: {re.escape(CHARTS)}\n +version: ).+$"
        changes[path] = re.sub(pattern, lambda m: m[1] + s["version"], path.read_text(), flags=re.M)
        require(yaml.safe_load(changes[path]) == specs[app], f"Cannot update {path}")
    path = system_values(apps)
    original = path.read_text()
    values = yaml.safe_load(original)
    values["releaseVerification"] = s["releaseVerification"]
    block = yaml.safe_dump({"releaseVerification": s["releaseVerification"]})
    changes[path] = re.sub(r"^releaseVerification:\n(?: +.+\n)*", "", original, flags=re.M).rstrip() + "\n" + block
    require(yaml.safe_load(changes[path]) == values, f"Cannot update {path}")
    changes[root / "release.json"] = json.dumps(s, indent=2, sort_keys=True) + "\n"
    for path, text in changes.items():
        path.write_text(text)


def pull(directory, name, version, pins):
    result = subprocess.run(["helm", "pull", f"{CHARTS}/{name}", "--version", version,
                             "--destination", str(directory)], capture_output=True, text=True,
                            timeout=120, check=True)
    digests = re.findall(r"^Digest: (\S+)$", result.stdout + "\n" + result.stderr, re.M)
    require(digests == [pins["ociDigest"]], f"{name} OCI digest mismatch")
    archive = directory / f"{name}-{version}.tgz"
    require(hashlib.sha256(archive.read_bytes()).hexdigest() == pins["archiveSha256"],
            f"{name} archive hash mismatch")
    with tarfile.open(archive, "r:gz") as package:
        for item in package:
            require(item.name.startswith(name + "/") and ".." not in Path(item.name).parts
                    and (item.isfile() or item.isdir()), f"Unsafe chart entry in {name}")
        package.extractall(directory, filter="data")
    metadata = yaml.safe_load((directory / name / "Chart.yaml").read_text())
    require(metadata["name"] == name and metadata["version"] == version, f"{name} metadata mismatch")
    if name.startswith("connector-") or name in CRD_PROVIDERS:
        require(metadata.get("appVersion") == version, f"{name} appVersion mismatch")


def connector_lock(apps):
    return apps / "prokrust-system" / "connectors" / "charts.json"


def connector_versions(specs):
    return {c["name"]: c["version"] for app in ("prokrust-system", "prokrust-crd")
            for c in specs[app]["helmCharts"] if c["name"] != APPS[app]}


def legacy_chart(name, version, digest):
    expected = LEGACY_CHARTS.get((name, version))
    require(expected is None or digest == expected, f"{name} legacy chart digest mismatch")
    return expected is not None


def verify_connector_chart(name, version, digest, image):
    ref = f"{CHARTS.removeprefix('oci://')}/{name}@{digest}"
    if legacy_chart(name, version, digest):
        identity = ["--certificate-identity", LEGACY_SIGNER]
    else:
        if tag := PRE_RENAME_TAGS.get(digest):
            publisher = ["--certificate-identity",
                         f"https://github.com/prokrust-ai/connector-releases/.github/workflows/publish.yml@refs/tags/{tag}"]
        else:
            publisher = ["--certificate-identity-regexp", PRODUCT_SIGNER_PATTERN]
        provider = CRD_PROVIDERS.get(name, name)
        identity = [*publisher, "--certificate-github-workflow-repository", f"prokrust-ai/{provider}",
                    "--certificate-github-workflow-ref", f"refs/tags/v{version}",
                    "-a", f"version={version}", "-a", f"imageDigest={image.split('@')[1]}"]
    subprocess.run(["cosign", "verify", "--certificate-oidc-issuer", ISSUER, *identity, ref],
                   check=True, timeout=120, stdout=subprocess.DEVNULL)


def pin_connectors(apps, s):
    versions = connector_versions(sources(apps, s))
    verified = {}
    for name, version in sorted(versions.items()):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            result = subprocess.run(["helm", "pull", f"{CHARTS}/{name}", "--version", version,
                                     "--destination", temp], capture_output=True, text=True,
                                    timeout=120, check=True)
            digests = re.findall(r"^Digest: (\S+)$", result.stdout + "\n" + result.stderr, re.M)
            require(len(digests) == 1 and re.fullmatch(DIGEST, digests[0]), "Missing OCI digest")
            digest = digests[0]
            verify_connector_chart(name, version, digest, s["connectors"][CRD_PROVIDERS.get(name, name)])
            archive = directory / f"{name}-{version}.tgz"
            verified[name] = {"version": version, "ociDigest": digest,
                              "archiveSha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    connector_lock(apps).write_text(json.dumps(verified, indent=2, sort_keys=True) + "\n")


def prepare(apps, s):
    specs = sources(apps, s)
    connectors = json.loads(connector_lock(apps).read_text())
    versions = connector_versions(specs)
    require(set(connectors) == set(versions), "Connector chart set mismatch")
    for name, pins in connectors.items():
        require(set(pins) == {"ociDigest", "archiveSha256", "version"}
                and pins["version"] == versions[name] and re.fullmatch(DIGEST, pins["ociDigest"])
                and re.fullmatch(HASH, pins["archiveSha256"]), f"Invalid connector chart pins for {name}")
        legacy_chart(name, pins["version"], pins["ociDigest"])
    with tempfile.TemporaryDirectory() as scratch:
        directory = Path(scratch)
        for name, pins in s["charts"].items():
            pull(directory, name, s["version"], pins)
        for name, pins in connectors.items():
            pull(directory, name, pins["version"], pins)
        for app, spec in specs.items():
            home = apps / app / "charts"
            home.mkdir(exist_ok=False)
            for chart in spec["helmCharts"]:
                name = chart["name"]
                del chart["repo"], chart["version"]
                shutil.copytree(directory / name, home / name)
            source(apps, app).write_text(yaml.safe_dump(spec, sort_keys=False))


def one(items, label):
    matches = list(items)
    require(len(matches) == 1, f"Expected exactly one {label}")
    return matches[0]


def named(items, name):
    return one((item for item in items if item["name"] == name), name)


def resource(docs, kind, name):
    return one((doc for doc in docs if doc["kind"] == kind and doc["metadata"]["name"] == name),
               f"{kind}/{name}")


def check_system(docs, s, versions):
    def check_image(deployment, container, image):
        pod = resource(docs, "Deployment", deployment)["spec"]["template"]["spec"]
        target = named(pod["containers"], container)
        require(target["image"] == image, f"{deployment} image mismatch")
        return pod, target

    images = s["images"]
    proof = dict(s["releaseVerification"], version=s["version"], operator=images["operator"],
                 webApi=images["webApi"], crdBundleSha256=s["crdBundleSha256"])
    secret = proof.pop("evidenceSecret")
    for controller in ("prokrust-application-controller", "prokrust-ballista-cluster-controller"):
        pod, operator = check_image(controller, "operator", images["operator"])
        pins = named(operator["env"], "PROKRUST_RELEASE_VERIFICATION")["value"]
        require(json.loads(pins) == proof, f"{controller} verification pins mismatch")
        volume = named(pod["volumes"], "release-evidence")["secret"]
        mount = named(operator["volumeMounts"], "release-evidence")
        require(volume["secretName"] == secret and mount["readOnly"]
                and mount["mountPath"] == "/var/run/prokrust-release", f"{controller} evidence mismatch")
        if controller == "prokrust-application-controller":
            producers = json.loads(named(operator["env"], "RP_PRODUCER_PROVENANCE")["value"])
            expected = {"dataJob": [images["dataJob"]],
                        "trainer": [images["trainer"], images["trainerCuda"]],
                        "batchPredictor": [images["batchPredictor"], images["batchPredictorCuda"]]}
            require({role: sorted(p["images"]) for role, p in producers.items()}
                    == {role: sorted(refs) for role, refs in expected.items()}, "Producer images mismatch")
    check_image("prokrust-web-api", "web-api", images["webApi"])
    registries = {f"prokrust-{name}-registry" for name in s["connectors"]}
    for deployment in ("prokrust-application-controller", "prokrust-web-api"):
        pod = resource(docs, "Deployment", deployment)["spec"]["template"]["spec"]
        mounted = {volume["configMap"]["name"] for volume in pod["volumes"] if "configMap" in volume}
        require(registries <= mounted, f"{deployment} missing connector registry")
    for name, image in s["connectors"].items():
        check_image("prokrust-system-" + name, "controller", image)
        data = resource(docs, "ConfigMap", f"prokrust-{name}-registry")["data"]
        registration = json.loads(data["registration.json"])
        descriptor = data["descriptor.json"]
        digest = "sha256:" + hashlib.sha256(descriptor.encode()).hexdigest()
        require(registration["release"] == versions[name]
                and registration["id"] == "prokrust.ai/" + name.removeprefix("connector-")
                and registration["descriptor"] == {"file": "descriptor.json", "sha256": digest},
                f"{name} registration mismatch")
        runtime = json.loads(descriptor)["runtimeImages"]
        require(len(runtime) == 2 and {item["role"] for item in runtime} == {"controller", "runtime"}
                and all(item["digest"] == image.split("@")[1] for item in runtime),
                f"{name} runtime image mismatch")


def check_workspace(docs, s, app):
    images = dict(s["images"])
    del images["webApi"]
    policy = resource(docs, "ProkrustPolicy", "default")["spec"]["execution"]
    require(policy["images"] == images and policy["release"]["lock"] == s["lock"]
            and policy["release"]["mode"] == "Qualification",
            f"{app} workspace images or lock mismatch")
    cluster = resource(docs, "BallistaCluster", policy["ballista"]["clusterName"])["spec"]
    require(cluster["schedulerImage"] == images["ballistaScheduler"]
            and cluster["executorImage"] == images["ballistaExecutor"], f"{app} Ballista image mismatch")
    runtime = resource(docs, "ServingRuntime", policy["serving"]["runtime"]["name"])["spec"]
    require(named(runtime["containers"], "kserve-container")["image"] == images["modelServer"],
            f"{app} serving image mismatch")


def check(apps, generated, s):
    specs = sources(apps, s)
    versions = {c["name"]: c["version"] for c in specs["prokrust-system"]["helmCharts"]}
    for app, name in APPS.items():
        content = (generated / app / "manifests.yaml").read_text()
        docs = [doc for doc in yaml.safe_load_all(content) if doc]
        if name == "prokrust-crds":
            if "connector-github" in versions:
                crd = resource(docs, "CustomResourceDefinition", "githubconnections.sources.prokrust.ai")["spec"]
                require(crd["group"] == "sources.prokrust.ai" and crd["scope"] == "Namespaced"
                        and crd["names"]["kind"] == "GitHubConnection"
                        and named(crd["versions"], "v1beta1")["served"], "GitHubConnection CRD mismatch")
        elif name == "prokrust-system":
            check_system(docs, s, versions)
        else:
            check_workspace(docs, s, app)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("apply", "pin-connectors", "prepare", "check"))
    parser.add_argument("path", type=Path, help="Selection file, scratch apps, or rendered apps")
    args = parser.parse_args()
    if args.command == "apply":
        apply(Path.cwd(), json.loads(args.path.read_text()))
        return
    selection = Path("release.json")
    if not selection.exists():
        require("releaseVerification" not in yaml.safe_load(system_values(Path("apps")).read_text()),
                "Missing release.json")
        return
    s = json.loads(selection.read_text())
    validate(s)
    if args.command == "pin-connectors":
        pin_connectors(args.path, s)
    elif args.command == "prepare":
        require(args.path.resolve() != Path("apps").resolve(), "Use a scratch copy of apps/")
        prepare(args.path, s)
    else:
        check(Path("apps"), args.path, s)


if __name__ == "__main__":
    main()
