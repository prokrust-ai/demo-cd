# Prokrust deployment example

- `apps/<app-name>/`: Kustomize sources and Helm values.
- `.argocd/`: Argo CD application definitions.
- `generated/<app-name>/manifests.yaml`: rendered Kubernetes manifests.

After reviewing a pull request, a maintainer adds `ci/run` to render every app
with Kustomize 5.8.1 and Helm 3.19.0 using `--enable-helm --helm-kube-version 1.35.0`.
The workflow skips README-only changes. For a new revision, review the changes,
then remove and reapply the label.

For branches in this repository, CI commits generated changes only if the branch
still points to the reviewed commit. Fork and Dependabot PRs must include
generated changes in the submitted branch.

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

**Both workspaces require an idle Ballista replacement for 0.46.0.**
The Ballista version stays at 54.1.0, but the scheduler and executor image
digests change. Kubernetes rejects updates to these immutable fields.
Only `spec.capacity` can change in place.

Compare the deployed Git revision with the candidate render before merging.
Use the actual deployed revision in place of the example below.

```sh
previous=$(mktemp -d)
git archive 6f7c2a2 generated | tar -x -C "$previous"
python3 scripts/select_release.py cutover "$previous/generated"
```

This offline check lists immutable Ballista field changes and stops on changes
to `ArtifactStore/default.spec`. Check current UIDs, ownership and idle state
against the cluster separately.

1. Check the AppProject before merging. Confirm that the render keeps every
   existing CRD, connection, table and workload identity. Record model and
   source UIDs. Pause new submissions and let active processing, publication
   and cleanup finish in both workspaces. The `prokrust-crd` Application
   automatically syncs and prunes on merge. Confirm all twelve connection CRDs
   are Established. The GitHub CRD stays under its existing Application.
2. If immutable fields change, [retire the idle Ballista cluster](#replace-an-idle-ballista-cluster)
   in each affected workspace before the first workspace sync. Argo's server-side
   comparison rejects even a dry run of an immutable update. Keep service accounts,
   artifact stores, connections, models, snapshots, studies and prediction runs.
3. Hard-refresh each workspace Application. Check that Argo can compare the
   selected revision without errors. Selectively sync the
   `prokrust-connector-provisioning` Role in each workspace and compare its live
   rules with the render. Existing RoleBindings remain in place.
4. Sync `prokrust-system` at the same revision and wait for the controllers and
   Web API to become Ready. Check the component version and all twelve provider
   registrations. The workspace enrollment hook requires this exact System version.
5. Sync the workspaces with pruning and force disabled. A selective sync of
   infrastructure can recreate cluster defaults, but it skips enrollment.
   Confirm the workload resources are present and unchanged before the full
   workspace sync that runs the enrollment hook.
6. Verify namespace enrollment, artifact identity bindings, policy readiness,
   Ballista ownership, model and source UIDs, and Argo health in both workspaces
   before resuming submissions.

### Replace an idle Ballista cluster

1. Confirm the workspace owns `BallistaCluster/default`. Check for missing or
   changed workload definitions before syncing. Restoring a missing definition
   can submit work. Keep new submissions paused.
2. Confirm `status.capacity.phase` is `Idle` with zero `activeDemand` and
   `reservations`. Verify no scheduler or executor Pods remain. Check for active
   Workflows, producer jobs and pending cleanup. Stop if any state is unknown
   or work is still running.
3. Recheck the cluster UID and resource version. Use a normal delete of that
   single `BallistaCluster/default` with both values as preconditions.
   If it fails, repeat the checks. Wait for the old cluster and its owned
   Deployments, ReplicaSets, Pods, Services and `prokrust-ballista-capacity`
   ConfigMap to disappear. Never force deletion, remove finalizers, or patch
   worker images or ownership.
4. Resume the [upgrade sequence](#upgrade-an-existing-demo-installation) at step 3.
   After workspace sync, verify a new cluster UID, the selected scheduler and executor
   digests, `Configured=True`, and idle capacity. Verify the new capacity
   ledger belongs to this UID.

Each workspace keeps its previous immutable template in
`retained-serving-runtime.yaml`. New policies select the release's own runtime.
Retire the previous template in a separate change once the rollback window
closes and no policy, service or retained execution plan needs it.

### Roll back safely

Changing `spec.capacity.mode` to `AlwaysOn` restores fixed capacity in place.
It leaves the selected images and artifact formats unchanged.

For a release rollback, retain the previous evidence Secret and reviewed
manifests at `6f7c2a2`. First confirm that the previous release can consume
the current artifacts and support any retained execution plans. Pause
submissions and drain work again. Restore the previous System, then each
matching workspace. Reversing an image change requires the same idle replacement
using the **current** cluster UID. Check the actual pins first in a partial rollout.

Keep the current CRD set throughout rollback. Reverting the CRD Application to
a smaller set can prune CRDs and delete stored connections. Never uninstall
the System or recreate a connection to switch between standalone and bundled charts.

[UCI Online Retail II](apps/uci-retail/) reads public Parquet files through a GitHubConnection pinned to a commit.
