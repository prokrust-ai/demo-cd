# Prokrust deployment example

- `apps/<app-name>/`: Kustomize sources and Helm values.
- `.argocd/`: Argo CD application definitions.
- `generated/<app-name>/manifests.yaml`: rendered Kubernetes manifests.

Each pull request renders every app with Kustomize 5.8.1 and Helm 3.19.0,
using `--enable-helm --helm-kube-version 1.35.0`. Generated changes are committed
to the same branch. Fork and Dependabot PRs must include generated changes because
their workflow tokens are read-only.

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

[UCI Online Retail II](apps/uci-retail/) shows how to use versioned Parquet objects through an S3Connection.
