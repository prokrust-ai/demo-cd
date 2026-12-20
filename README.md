# Prokrust deployment example

- `apps/<app-name>/`: Kustomize sources and Helm values.
- `.argocd/`: Argo CD application definitions.
- `generated/<app-name>/manifests.yaml`: rendered Kubernetes manifests.

Each pull request renders every app with Kustomize 5.8.1 and Helm 3.19.0,
using `--enable-helm --helm-kube-version 1.35.0`. Generated changes are committed
to the same branch. Fork and Dependabot PRs must include generated changes because
their workflow tokens are read-only.

## Select a release

Start with a verified, public selection file for one release and the connector
images used by this installation. Keep the evidence bundle outside Git. Provision
its immutable Secret in `prokrust-system` with key `evidence.json` under the name
in `releaseVerification.evidenceSecret` before syncing System.

```sh
python3 scripts/select_release.py apply /path/to/selection.json
```

Review `release.json`, the four Kustomizations and the System values together.
The core CRDs, System and both workspaces use one version. Pin connector charts
separately in the System Kustomization. GitHub also ships a standalone
`prokrust-github-crds` chart. Pin it in the CRD Kustomization at the same
version as `connector-github`. Both charts must verify against that provider's
repository, tag and selected image. Include all verified connector images in
the selection. After changing connector versions, run the following command
with Helm and Cosign available.

```sh
python3 scripts/select_release.py pin-connectors apps
```

Cosign verifies each chart by its OCI digest. It requires GitHub Actions to
identify the signer as `prokrust-ai/github-workflows/.github/workflows/publish.yml`
at a stable `v1.x.y` tag. Minor and patch updates need no Demo changes.
A new major version requires review. The caller must match the connector
repository and release tag. The signed version and image digest must match
the selected release. The six original stable chart digests and the Synthetic
pilot retain their exact pre-rename `connector-releases` signing identities.
Only the exact chart digests from the two earlier Demo selections can use the
legacy `helm-charts` signer for rollback. A failed check leaves
`apps/prokrust-system/connectors/charts.json` unchanged. Review the refreshed
pins with the image selection.

The render workflow downloads each chart once, checks its OCI digest and
archive hash against the reviewed pins, and renders the verified local copies.
It checks rendered controller settings, workspace runtime locks, runtime images
and connector registrations against the selection. These consistency checks
require a selection verified independently before review. They start with the
first selected release. The workflow never reads cluster credentials or evidence.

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

Start chart sync only after the check passes.

[UCI Online Retail II](apps/uci-retail/) reads public Parquet files through a GitHubConnection pinned to a commit.
