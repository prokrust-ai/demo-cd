#!/usr/bin/env python3
"""Check rendered Demo Applications against an explicit AppProject policy."""

import argparse
from pathlib import Path
import sys

import yaml


# Argo CD also filters the resource tree by project permissions. These
# descendants belong to the controllers and must stay out of the render.
ENDPOINT_CHILDREN = (
    ("serving.kserve.io", "InferenceService"),
    ("apps", "Deployment"),
    ("apps", "ReplicaSet"),
    ("", "Pod"),
    ("", "Service"),
    ("autoscaling", "HorizontalPodAutoscaler"),
)


def documents(path):
    return [doc for doc in yaml.safe_load_all(path.read_text()) if doc is not None]


def group_kind(resource):
    return resource["apiVersion"].rpartition("/")[0], resource["kind"]


def matches_rule(rules, group, kind, name):
    return any(
        rule["group"] == group
        and rule["kind"] == kind
        and rule.get("name") in (None, "", name)
        for rule in rules
    )


def check(project, applications, rendered):
    spec = project["spec"]
    project_name = project["metadata"]["name"]
    cluster = spec["clusterResourceWhitelist"]
    namespaced = spec["namespaceResourceWhitelist"]
    cluster_denied = spec.get("clusterResourceBlacklist", [])
    namespace_denied = spec.get("namespaceResourceBlacklist", [])
    destinations = {(item["server"], item["namespace"]) for item in spec["destinations"]}
    if spec.get("permitOnlyProjectScopedClusters"):
        raise ValueError("The Demo preflight requires explicit server and namespace permissions")
    policy_values = [
        *spec["sourceRepos"],
        *(value for destination in destinations for value in destination),
        *(value for rule in cluster + namespaced + cluster_denied + namespace_denied for value in rule.values()),
    ]
    if any(any(char in value for char in "*?[]{") or value.startswith("!") for value in policy_values):
        raise ValueError("The Demo preflight requires literal AppProject rules")

    scopes = {(rule["group"], rule["kind"]): False for rule in cluster + cluster_denied}
    scopes.update({(rule["group"], rule["kind"]): True for rule in namespaced + namespace_denied})
    for resources in rendered.values():
        for resource in resources:
            if group_kind(resource) == ("apiextensions.k8s.io", "CustomResourceDefinition"):
                crd = resource["spec"]
                scopes[(crd["group"], crd["names"]["kind"])] = crd["scope"] == "Namespaced"

    errors = []

    def check_resource(resource, app_name, server, default_namespace):
        group, kind = group_kind(resource)
        metadata = resource["metadata"]
        name = metadata["name"]
        namespace = metadata.get("namespace") or default_namespace
        location = f"{app_name}: {group or 'core'}/{kind} {name}"
        is_namespaced = scopes.get((group, kind), True)
        if is_namespaced:
            if (server, namespace) not in destinations:
                errors.append(f"{location} targets forbidden destination {server}/{namespace}")
            permitted = matches_rule(namespaced, group, kind, name)
            denied = matches_rule(namespace_denied, group, kind, name)
        else:
            if metadata.get("namespace"):
                errors.append(f"{location} specifies a namespace on a cluster-scoped resource")
            permitted = matches_rule(cluster, group, kind, name)
            denied = matches_rule(cluster_denied, group, kind, name)
        if not permitted or denied:
            errors.append(f"{location} is forbidden by AppProject {project_name}")
        if (group, kind) == ("ml.prokrust.ai", "InferenceEndpoint"):
            for child_group, child_kind in ENDPOINT_CHILDREN:
                if (not matches_rule(namespaced, child_group, child_kind, None)
                        or matches_rule(namespace_denied, child_group, child_kind, None)):
                    errors.append(f"{location}: AppProject {project_name} hides "
                                  f"{child_group or 'core'}/{child_kind}")

    checked_paths = set()
    for app in applications:
        app_spec = app["spec"]
        app_name = app["metadata"]["name"]
        destination = app_spec["destination"]
        server, namespace = destination["server"], destination["namespace"]
        source = app_spec["source"]
        path = source["path"]
        if app_spec["project"] != project_name:
            errors.append(f"{app_name}: expected project {project_name}, got {app_spec['project']}")
        if source["repoURL"] not in spec["sourceRepos"]:
            errors.append(f"{app_name}: source repository is forbidden by AppProject {project_name}")
        if (server, namespace) not in destinations:
            errors.append(f"{app_name}: default destination {server}/{namespace} is forbidden")
        check_resource(app, app_name, server, project["metadata"]["namespace"])
        if path not in rendered:
            errors.append(f"{app_name}: no rendered manifests at {path}")
            continue
        checked_paths.add(path)
        for resource in rendered[path]:
            check_resource(resource, app_name, server, namespace)

    for path in sorted(rendered.keys() - checked_paths):
        errors.append(f"{path}: rendered manifests have no Argo CD Application")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(".github/demo-app-project.yaml"))
    parser.add_argument("--generated", type=Path, default=Path("generated"))
    args = parser.parse_args()
    try:
        if args.project == Path("-"):
            project = yaml.safe_load(sys.stdin)
        else:
            project = yaml.safe_load(args.project.read_text())
        if group_kind(project) != ("argoproj.io", "AppProject"):
            raise ValueError("Expected an Argo CD AppProject")
        applications = [
            doc for path in sorted(Path(".argocd").glob("*.yaml")) for doc in documents(path)
        ]
        if not applications or any(group_kind(app) != ("argoproj.io", "Application") for app in applications):
            raise ValueError("Expected Argo CD Applications in .argocd/")
        rendered = {
            f"generated/{path.parent.name}": documents(path)
            for path in sorted(args.generated.glob("*/manifests.yaml"))
        }
        errors = check(project, applications, rendered)
    except (KeyError, TypeError, ValueError, OSError, yaml.YAMLError) as error:
        parser.exit(1, f"AppProject preflight: {error}\n")
    if errors:
        parser.exit(1, "\n".join(errors) + "\n")
    print(f"AppProject {project['metadata']['name']} permits {len(applications)} Applications and their manifests")


if __name__ == "__main__":
    main()
