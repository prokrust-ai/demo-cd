# Prokrust deployment example

- `apps/<app-name>/`: Kustomize sources and Helm values.
- `.argocd/`: Argo CD application definitions.
- `generated/<app-name>/manifests.yaml`: rendered Kubernetes manifests.

Each pull request renders every app with Kustomize 5.8.1 and Helm 3.19.0,
using `--enable-helm --helm-kube-version 1.35.0`. Generated changes are committed
to the same branch. Fork and Dependabot PRs must include generated changes because
their workflow tokens are read-only.

## Select a release

Use the same signed release of `prokrust-crds`, `prokrust-system` and
`prokrust-workspace`. The CRD and System charts bundle all twelve connectors.
The workspace chart supplies the corresponding runtime lock. Keep credentials
and any detached rollback evidence outside Git.

Independently verify the three published chart signatures and release provenance.
Save the verified `<name>-<version>.tgz` archives in one directory. With Helm
3.19.0 and PyYAML 6.0.3 installed, derive and review the public selection.

```sh
scratch=$(mktemp -d)
python3 scripts/select_release.py derive /path/to/verified-charts --version 0.46.0 > "$scratch/selection.json"
python3 scripts/select_release.py apply "$scratch/selection.json"
git diff -- release.json apps
```

`derive` compares the three OCI downloads byte for byte with the supplied
archives. It checks the packaged provider versions against both chart locks,
the release manifest against the workspace lock, and proof coverage for every
image. These consistency checks assume the caller has verified signatures.
`apply` updates all four Kustomizations and `release.json` together.

CI downloads each pinned archive once, checks its OCI digest and SHA-256, then
renders verified local copies. It checks the CRDs, mounted registrations,
schemas, controller images, workspace bindings, runtime locks and signed
evidence against the selection. The System chart projects public evidence in a
content-addressed ConfigMap. Both controllers enforce verification. The workflow
requires no cluster credentials.

## Validate the destination

The render check validates resource kinds and destinations against the Demo
offline policy in `.github/demo-app-project.yaml`. GitHub Actions reads this file
without cluster access. Only the private Demo infrastructure repository deploys
the `prokrust` AppProject. Keep this copy aligned with its permissions.

Before syncing a chart, check the candidate rendered manifests against the
effective AppProject in the Demo cluster. Use PyYAML 6.0.3 and the exact checked
out rollout revision.

```sh
kubectl --context "$DEMO_CONTEXT" -n argocd get appproject prokrust -o yaml \
  | python3 scripts/check_app_project.py --project -
```

## Upgrade an existing Demo installation

1. Check the AppProject before merging. Confirm that the render keeps every
   existing CRD, connection, table and workload identity. Record current model
   UIDs and wait for active producers to finish. The `prokrust-crd` Application
   automatically syncs and prunes on merge. Confirm all twelve connection CRDs
   are Established. The GitHub CRD stays under its existing Application.
2. Selectively sync the `prokrust-connector-provisioning` Role in each workspace
   at the rollout revision. Existing RoleBindings remain in place. This enables
   discovery of the new kinds before the controller starts listing them.
3. Sync `prokrust-system` at the same revision and wait for the controllers and
   Web API to become Ready. Check the component version and all twelve provider
   registrations. The workspace enrollment hook requires this exact System version.
4. Sync the two workspaces in place with pruning and force disabled. Check for
   missing or changed workload definitions first. A sync can submit workloads
   when those definitions are absent. Keep original snapshots, studies and
   prediction runs. Verify policy readiness, model UIDs and Argo health.

Each workspace keeps its previous immutable template in
`retained-serving-runtime.yaml`. New policies select the release's own runtime.
Retire the previous template in a separate change once the rollback window
closes and no policy, service or retained execution plan needs it.

For rollback, keep the previous evidence Secret and the reviewed manifests at
`6f7c2a2`. Restore matching System and workspace versions together. Keep the
current CRD set throughout rollback. Reverting the CRD Application to a smaller
set can prune CRDs and delete stored connections. Never uninstall the System
or recreate a connection to switch between standalone and bundled charts.

[UCI Online Retail II](apps/uci-retail/) reads public Parquet files through a GitHubConnection pinned to a commit.
