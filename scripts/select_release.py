#!/usr/bin/env python3
"""Select a verified release and check the exact inputs and outputs of Demo rendering."""
import argparse
import base64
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
# Each entry must resolve to one CRD, one controller and one registration.
PROVIDERS = {
    "adls": ("AdlsConnection", "azure.sources.prokrust.ai"),
    "bigquery": ("BigQueryConnection", "google.sources.prokrust.ai"),
    "databricks": ("DatabricksConnection", "sources.prokrust.ai"),
    "gcs": ("GCSConnection", "google.sources.prokrust.ai"),
    "github": ("GitHubConnection", "sources.prokrust.ai"),
    "iceberg": ("IcebergConnection", "apache.sources.prokrust.ai"),
    "paimon": ("PaimonConnection", "apache.sources.prokrust.ai"),
    "postgres": ("PostgresConnection", "sources.prokrust.ai"),
    "redshift": ("RedshiftConnection", "aws.sources.prokrust.ai"),
    "s3": ("S3Connection", "aws.sources.prokrust.ai"),
    "snowflake": ("SnowflakeConnection", "sources.prokrust.ai"),
    "synthetic": ("SyntheticConnection", "sources.prokrust.ai"),
}
DISCOVERY_ONLY = {"adls", "databricks", "postgres", "redshift", "snowflake"}
CHARTS = "oci://ar.prokrust.io/charts"
REGISTRY = "ar.prokrust.io/prokrust/"
CONNECTOR_REGISTRY = "ar.prokrust.io/connectors/"
# Only the exact 0.46.0 connector set may use the former private path on rollback.
LEGACY_CONNECTORS_SHA256 = "bbc8c7dd3578809bbfc64b6077a8cf63691aa3853dc7a56fc0f6a4277c90330e"
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-rc\.[1-9][0-9]*)?"
HASH = r"[a-f0-9]{64}"
DIGEST = "sha256:" + HASH


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate(s):
    require(set(s) == {"version", "charts", "images", "connectors", "connectorVersions",
                       "lock", "crdBundleSha256", "releaseVerification", "evidenceSha256"},
            "Unexpected release fields")
    require(re.fullmatch(HASH, s["evidenceSha256"]), "Invalid evidence hash")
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
    require(set(proof) == {"mode", "trustRevision", "trustDigest", "manifestDigest"}
            and proof["mode"] == "enforce"
            and type(proof["trustRevision"]) is int and proof["trustRevision"] >= 2
            and re.fullmatch(DIGEST, proof["trustDigest"]) and re.fullmatch(DIGEST, proof["manifestDigest"]),
            "Invalid release verification pins")
    # The signed lock selects whether this release includes a CUDA server.
    images = s["images"]
    require(set(images) in (set(ROLES), set(ROLES) | {"modelServerCuda"}), "Unexpected runtime image roles")
    expected = {"connector-" + slug for slug in PROVIDERS}
    require(set(s["connectors"]) == set(s["connectorVersions"]) == expected
            and all(re.fullmatch(VERSION, version) for version in s["connectorVersions"].values()),
            "Expected matching bundled connector versions and images")
    for role, image in images.items():
        repo = re.sub("[A-Z]", lambda m: "-" + m[0].lower(), role)
        require(re.fullmatch(re.escape(f"{REGISTRY}{repo}@") + DIGEST, image), f"Invalid image for {role}")
    if "modelServerCuda" in images:
        require(images["modelServerCuda"].split("@")[1] != images["modelServer"].split("@")[1],
                "CPU and CUDA model server digests must differ")
    pins = json.dumps(s["connectors"], sort_keys=True, separators=(",", ":")).encode()
    registry = REGISTRY if sha(pins) == LEGACY_CONNECTORS_SHA256 else CONNECTOR_REGISTRY
    for name, image in s["connectors"].items():
        require(re.fullmatch(re.escape(f"{registry}{name}@") + DIGEST, image), f"Invalid image for {name}")


def source(apps, app):
    return apps / app / "kustomization.yaml"


def sources(apps, s, *, updating=False):
    specs = {}
    for app, name in APPS.items():
        spec = yaml.safe_load(source(apps, app).read_text())
        require(not spec.get("helmGlobals"), f"{app} must use the default local charts directory")
        charts = spec["helmCharts"]
        require(len(charts) == 1 and charts[0]["name"] == name, f"{app} must use only {name}")
        chart = charts[0]
        require(chart["repo"] == CHARTS and re.fullmatch(VERSION, chart["version"])
                and chart["valuesFile"] == "values.yaml", f"{app} requires a pinned chart")
        if not updating:
            require(chart["version"] == s["version"], f"{app} core version mismatch")
        specs[app] = spec
    for app in ("prokrust-crd", "prokrust-system"):
        values = yaml.safe_load((apps / app / "values.yaml").read_text())
        flags = values["features"]["connectors"]
        require(set(flags) == set(PROVIDERS) and all(v is True for v in flags.values()),
                f"{app} must enable exactly the selected bundled connectors")
        if app == "prokrust-system":
            require(values["releaseVerification"] == {"mode": "enforce"},
                    "System requires automatic bundled release verification")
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
    changes[root / "release.json"] = json.dumps(s, indent=2, sort_keys=True) + "\n"
    for path, text in changes.items():
        path.write_text(text)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def pull(directory, name, version, pins):
    result = subprocess.run(["helm", "pull", f"{CHARTS}/{name}", "--version", version,
                             "--destination", str(directory)], capture_output=True, text=True,
                            timeout=120, check=True)
    digests = re.findall(r"^Digest: (\S+)$", result.stdout + "\n" + result.stderr, re.M)
    require(len(digests) == 1 and re.fullmatch(DIGEST, digests[0]), f"{name} OCI digest missing")
    if "ociDigest" in pins:
        require(digests == [pins["ociDigest"]], f"{name} OCI digest mismatch")
    archive = directory / f"{name}-{version}.tgz"
    require(sha(archive.read_bytes()) == pins["archiveSha256"],
            f"{name} archive hash mismatch")
    with tarfile.open(archive, "r:gz") as package:
        for item in package:
            require(item.name.startswith(name + "/") and ".." not in Path(item.name).parts
                    and (item.isfile() or item.isdir()), f"Unsafe chart entry in {name}")
        package.extractall(directory, filter="data")
    metadata = yaml.safe_load((directory / name / "Chart.yaml").read_text())
    require(metadata["name"] == name and metadata["version"] == version, f"{name} metadata mismatch")
    return digests[0]


def bundled_versions(directory):
    """Match both chart locks to their packaged provider metadata and flags."""
    versions = {}
    for parent in ("prokrust-system", "prokrust-crds"):
        system = parent == "prokrust-system"
        chart = directory / parent
        deps = yaml.safe_load((chart / "Chart.yaml").read_text())["dependencies"]
        locked = yaml.safe_load((chart / "Chart.lock").read_text())["dependencies"]
        expected = {f"connector-{slug}" if system else f"prokrust-{slug}-crds": slug
                    for slug in PROVIDERS}
        names = set(expected) | ({"web-api"} if system else set())
        for entries in (deps, locked):
            require(len(entries) == len(names) and {d["name"] for d in entries} == names,
                    f"{parent} dependency set mismatch")
        for name, slug in expected.items():
            dep = named(deps, name)
            lock = named(locked, name)
            metadata = yaml.safe_load((chart / "charts" / name / "Chart.yaml").read_text())
            version = versions.setdefault("connector-" + slug, lock["version"])
            require(dep["repository"] == lock["repository"] == CHARTS
                    and dep["condition"] == "features.connectors." + slug
                    and (not system or dep.get("alias") == slug)
                    and metadata["name"] == name
                    and dep["version"] == lock["version"] == metadata["version"]
                    == metadata.get("appVersion") == version, f"{name} dependency mismatch")
    return versions


def selection(directory, version, charts):
    """Read public pins from independently verified core archives."""
    raw = (directory / "prokrust-system/files/runtime-evidence.json").read_bytes()
    evidence = json.loads(raw)
    trust, manifest, lock = (base64.b64decode(evidence[k]["payload"], validate=True)
                             for k in ("trust", "manifest", "lock"))
    claims, runtime = json.loads(manifest), json.loads(lock)
    require(claims["kind"] == "SystemRuntime" and claims["schemaVersion"] == 2
            and claims["version"] == version and runtime["kind"] == "WorkspaceRuntimeLock"
            and runtime["systemChart"] == {"version": version, "contentDigest": claims["systemContentDigest"]}
            and claims["lock"]["digest"] == "sha256:" + sha(lock), "Inconsistent signed runtime claims")
    workspace = json.loads((directory / "prokrust-workspace/files/workspace-release.json").read_text())
    require(workspace["images"] == runtime["images"] and workspace["lock"] == claims["lock"]
            and workspace["operatorImage"] == runtime["images"]["operator"], "Workspace release mismatch")
    crds = yaml.safe_load((directory / "prokrust-crds/values.yaml").read_text())
    require(crds["crdBundleSha256"] == claims["crdBundleSha256"], "CRD bundle mismatch")
    images = dict(runtime["images"], webApi=claims["webApi"])
    connectors = {"connector-" + slug: ref for slug, ref in claims["connectors"].items()}
    # A signed manifest only suffices when every selected image has its own proof.
    proofs = set()
    for envelope in evidence["images"]:
        identity = json.loads(base64.b64decode(envelope["payload"], validate=True))["critical"]
        proofs.add(identity["identity"]["docker-reference"] + "@" + identity["image"]["docker-manifest-digest"])
    require(set(images.values()) | set(connectors.values()) <= proofs, "Missing runtime image proof")
    s = {"version": version, "charts": charts, "images": images, "connectors": connectors,
         "connectorVersions": bundled_versions(directory), "lock": claims["lock"],
         "crdBundleSha256": claims["crdBundleSha256"], "evidenceSha256": sha(raw),
         "releaseVerification": {"mode": "enforce", "trustRevision": json.loads(trust)["revision"],
                                 "trustDigest": "sha256:" + sha(trust),
                                 "manifestDigest": "sha256:" + sha(manifest)}}
    validate(s)
    return s


def derive(verified, version):
    require(version and re.fullmatch(VERSION, version), "Specify a release with --version")
    with tempfile.TemporaryDirectory() as scratch:
        directory = Path(scratch)
        charts = {}
        for name in sorted(set(APPS.values())):
            archive = verified / f"{name}-{version}.tgz"
            pins = {"archiveSha256": sha(archive.read_bytes())}
            pins["ociDigest"] = pull(directory, name, version, pins)
            charts[name] = pins
        return selection(directory, version, charts)


def prepare(apps, s):
    specs = sources(apps, s)
    with tempfile.TemporaryDirectory() as scratch:
        directory = Path(scratch)
        for name, pins in s["charts"].items():
            pull(directory, name, s["version"], pins)
        require(selection(directory, s["version"], s["charts"]) == s, "Core release selection mismatch")
        for app, spec in specs.items():
            home = apps / app / "charts"
            home.mkdir(exist_ok=False)
            chart = spec["helmCharts"][0]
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


def check_system(docs, s):
    def check_image(deployment, container, image):
        pod = resource(docs, "Deployment", deployment)["spec"]["template"]["spec"]
        target = named(pod["containers"], container)
        require(target["image"] == image, f"{deployment} image mismatch")
        return pod, target

    images = s["images"]
    bundled = {name.removeprefix("connector-"): ref for name, ref in s["connectors"].items()}
    proof = dict(s["releaseVerification"], version=s["version"], operator=images["operator"],
                 webApi=images["webApi"], crdBundleSha256=s["crdBundleSha256"], bundledConnectors=bundled)
    evidence = "prokrust-release-evidence-" + s["evidenceSha256"][:16]
    raw = resource(docs, "ConfigMap", evidence)["data"]["evidence.json"]
    require(sha(raw.encode()) == s["evidenceSha256"], "Rendered evidence mismatch")
    for controller in ("prokrust-application-controller", "prokrust-ballista-cluster-controller"):
        pod, operator = check_image(controller, "operator", images["operator"])
        pins = named(operator["env"], "PROKRUST_RELEASE_VERIFICATION")["value"]
        require(json.loads(pins) == proof, f"{controller} verification pins mismatch")
        volume = named(pod["volumes"], "release-evidence")
        mount = named(operator["volumeMounts"], "release-evidence")
        require(volume.get("configMap", {}).get("name") == evidence
                and volume["configMap"]["items"] == [{"key": "evidence.json", "path": "evidence.json"}]
                and mount["readOnly"] and mount["mountPath"] == "/var/run/prokrust-release",
                f"{controller} evidence mismatch")
        if controller == "prokrust-application-controller":
            producers = json.loads(named(operator["env"], "RP_PRODUCER_PROVENANCE")["value"])
            expected = {"dataJob": [images["dataJob"]],
                        "trainer": [images["trainer"], images["trainerCuda"]],
                        "batchPredictor": [images["batchPredictor"], images["batchPredictorCuda"]]}
            require({role: sorted(p["images"]) for role, p in producers.items()}
                    == {role: sorted(refs) for role, refs in expected.items()}, "Producer images mismatch")
    check_image("prokrust-web-api", "web-api", images["webApi"])
    registries = {f"prokrust-{name}-registry" for name in s["connectors"]}
    actual = [doc["metadata"]["name"] for doc in docs
              if doc["kind"] == "ConfigMap" and "registration.json" in doc.get("data", {})]
    require(len(actual) == len(registries) and set(actual) == registries, "Unexpected connector registries")
    for deployment, root in (("prokrust-application-controller", "/etc/prokrust/connectors"),
                             ("prokrust-web-api", "/var/run/prokrust-connectors")):
        pod = resource(docs, "Deployment", deployment)["spec"]["template"]["spec"]
        mounts = pod["containers"][0]["volumeMounts"]
        for slug in bundled:
            registry = "prokrust-connector-" + slug + "-registry"
            volume = one((v for v in pod["volumes"] if v.get("configMap", {}).get("name") == registry),
                         f"{deployment} volume for {registry}")
            mount = named(mounts, volume["name"])
            require(mount["readOnly"] and mount["mountPath"] == f"{root}/{slug}",
                    f"{deployment} registry mount mismatch")
    for slug, image in bundled.items():
        name = "connector-" + slug
        version = s["connectorVersions"][name]
        check_image("prokrust-system-" + name, "controller", image)
        data = resource(docs, "ConfigMap", f"prokrust-{name}-registry")["data"]
        registration = json.loads(data["registration.json"])
        descriptor = json.loads(data["descriptor.json"])
        digest = "sha256:" + sha(data["descriptor.json"].encode())
        require(registration["enabled"] and registration["release"] == descriptor["release"] == version
                and registration["id"] == descriptor["providerId"] == "prokrust.ai/" + slug
                and registration["descriptor"] == {"file": "descriptor.json", "sha256": digest},
                f"{name} registration mismatch")
        kind, group = PROVIDERS[slug]
        connection = one(descriptor["connectionKinds"], f"{name} connection")
        require(connection["apiVersion"] == group + "/v1beta1" and connection["kind"] == kind
                and connection["plural"] == slug + "connections" and connection["scope"] == "Namespaced",
                f"{name} connection kind mismatch")
        for schema in (connection["schema"], one(descriptor["selectorSchemas"], f"{name} selector")):
            require(schema["sha256"] == "sha256:" + sha(data[schema["file"]].encode()),
                    f"{name} schema mismatch")
        runtime = descriptor["runtimeImages"]
        require(len(runtime) == 2 and {item["role"] for item in runtime} == {"controller", "runtime"}
                and all(item["digest"] == image.split("@")[1] for item in runtime),
                f"{name} runtime image mismatch")
        settings = resource(docs, "ConfigMap", f"prokrust-system-{name}-settings")["data"]
        config = json.loads(settings["settings.json"])
        require(config["runtimeImage"] == image and config["descriptorDigest"] == digest
                and config["release"] == version and config["runtimeServiceAccountName"]
                == "prokrust-connector-runtime-" + slug, f"{name} runtime settings mismatch")
        if slug in DISCOVERY_ONLY:
            require(config["workspaceRbacBindings"] == [] and not config.get("providerConfig", {}).get("bindings"),
                    f"{name} must remain unbound")
        else:
            workspaces = {"thelook-ecommerce"} if slug != "github" else set()
            if slug in ("s3", "github"):
                workspaces.add("uci-retail")
            require(set(config["workspaceRbacBindings"]) == workspaces, f"{name} workspace binding mismatch")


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
    target = policy["serving"]["runtime"]
    runtime = resource(docs, "ServingRuntime", target["name"])
    require(runtime["metadata"]["annotations"]["prokrust.ai/content-digest"] == target["specDigest"]
            and named(runtime["spec"]["containers"], "kserve-container")["image"] == images["modelServer"],
            f"{app} serving runtime mismatch")
    rules = resource(docs, "Role", "prokrust-connector-provisioning")["rules"]
    for slug in DISCOVERY_ONLY:
        kind, group = PROVIDERS[slug]
        resource_name = slug + "connections"
        grants = [rule for rule in rules if (group in rule["apiGroups"] or "*" in rule["apiGroups"])
                  and (resource_name in rule["resources"] or "*" in rule["resources"])]
        require(grants == [{"apiGroups": [group], "resources": [resource_name], "verbs": ["get", "list"]}],
                f"{app} expected read-only {slug} discovery")
        require(not any(d["kind"] == kind or (d["kind"] == "ServiceAccount" and
                        d["metadata"]["name"] == "prokrust-connector-runtime-" + slug) for d in docs),
                f"{app} unexpected {slug} resource")


def check_crds(docs):
    for slug, (kind, group) in PROVIDERS.items():
        plural = slug + "connections"
        crd = resource(docs, "CustomResourceDefinition", f"{plural}.{group}")["spec"]
        require(crd["group"] == group and crd["scope"] == "Namespaced"
                and crd["names"]["kind"] == kind and crd["names"]["plural"] == plural
                and named(crd["versions"], "v1beta1")["served"], f"{kind} CRD mismatch")


def rendered(generated, app):
    content = (generated / app / "manifests.yaml").read_text()
    return [doc for doc in yaml.safe_load_all(content) if doc]


def ballista_changes(before, after, app):
    """Compare Git renders. Only capacity settings can change in place."""
    def spec(docs, kind):
        return resource(docs, kind, "default")["spec"]

    require(spec(before, "ArtifactStore") == spec(after, "ArtifactStore"),
            f"{app} immutable ArtifactStore changed. Stop and review storage separately.")
    old = spec(before, "BallistaCluster")
    new = spec(after, "BallistaCluster")
    return sorted(key for key in old.keys() | new.keys()
                  if key != "capacity" and (key not in old or key not in new or old[key] != new[key]))


def check(apps, generated, s):
    sources(apps, s)
    for app, name in APPS.items():
        docs = rendered(generated, app)
        if name == "prokrust-crds":
            check_crds(docs)
        elif name == "prokrust-system":
            check_system(docs, s)
        else:
            check_workspace(docs, s, app)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("derive", "apply", "prepare", "check", "cutover"))
    parser.add_argument("path", type=Path, help="Verified archives, selection file, scratch apps or rendered apps")
    parser.add_argument("--version", help="Version of the independently verified core charts for derive")
    args = parser.parse_args()
    if args.command == "cutover":
        for app, name in APPS.items():
            if name == "prokrust-workspace":
                fields = ballista_changes(rendered(args.path, app), rendered(Path("generated"), app), app)
                if fields:
                    print(f"{app} requires idle BallistaCluster replacement for {', '.join(fields)}")
                else:
                    print(f"{app} has no immutable BallistaCluster changes")
        return
    if args.command == "derive":
        print(json.dumps(derive(args.path, args.version), indent=2, sort_keys=True))
        return
    if args.command == "apply":
        apply(Path.cwd(), json.loads(args.path.read_text()))
        return
    s = json.loads(Path("release.json").read_text())
    validate(s)
    if args.command == "prepare":
        require(args.path.resolve() != Path("apps").resolve(), "Use a scratch copy of apps/")
        prepare(args.path, s)
    else:
        check(Path("apps"), args.path, s)


if __name__ == "__main__":
    main()
