# TheLook workspace

The `thelook-ecommerce` Argo CD Application installs the public workspace chart in
the existing `thelook-ecommerce` namespace and enrolls it with `prokrust-system`.
It uses manual sync with server-side apply and shared-resource protection.

The Demo profile uses ARM64, IPv6, regional STS, the existing S3 endpoint CIDRs,
and the namespace-local `harbor-reader` image pull Secret. Worker accounts use the
working-store IRSA role. The two Ballista accounts use the separate Ballista role.
The ephemeral-storage quota is 128 GiB requested and 256 GiB limited. Guest and
admin OIDC bindings use the system's `sso` provider and its role claim.

Online inference uses the cluster-local KServe runtime. Both System and Workspace
set `serving.enabled: true`. The chart installs the runtime, network policies
and `prokrust-kserve-runtime` service account. A model starts serving only when
an InferenceEndpoint selects it.

The workspace enables connector discovery for the six providers in the system chart.
Each provider grants its controller access to this namespace through its system
chart value `workspaceRbacBindings`.

BigQuery pods run as `prokrust-connector-runtime-bigquery` and exchange a projected
service-account token directly with Google STS. Each connector uses
`prokrust-connector-runtime-<provider>`. All six accounts reference
`harbor-reader` and disable automatic API-token mounting. Only BigQuery projects
the configured Google workload identity audience. BigQuery also uses its dedicated AWS staging role to read versioned connector control objects and write staged artifacts. New pods receive separate Google and regional AWS STS token projections. Its runtime egress permits DNS and HTTPS to the configured Google APIs, regional STS and S3 endpoint addresses.

The workspace declares the BigQuery artifact binding under `connectors.artifactAccess.bigquery`. The service account and its IRSA annotation are managed in `connector-runtime-accounts.yaml`. The BigQuery controller owns the network policy for each connection, so `connectors.artifactNetworkPolicy.enabled` is false.

## TheLook definitions

The [definitions](definitions/) directory belongs to this Application. Edit the
source YAML there and render the workspace through the repository workflow.

| Sync wave | Resources |
| --- | --- |
| 1 | Seven [tables](definitions/tables/) using the existing `thelook-bigquery` connection |
| 2 | The [thelook-main graph](definitions/graphs/thelook-main.yaml) and its nine relations |
| 3 | [90-day](definitions/queries/personal-recommendations-90d.yaml) and [14-day](definitions/queries/post-order-recommendations-14d.yaml) recommendation queries |

The BigQuery connection must exist in the workspace. Sync waves order submission.
After a manual sync, check that all ten resources report `Ready` at their current
generation. Syncing these definitions does not launch training or prediction jobs.

For an existing workspace, compare the live specs before syncing. Server-side
apply can adopt matching objects in place. Deleting and recreating them assigns
new UIDs, so snapshots and other records pinned to the old objects can lose
their link to the current definitions.

## Before syncing

- Apply the Demo-managed `prokrust` AppProject update. It authorizes Argo CD to
  target `thelook-ecommerce` and deploy `LimitRange`, `ResourceQuota`,
  `ProkrustAccessBinding`, `Table`, `Graph` and `PredictionQuery` resources.
  Run the [live AppProject preflight](../../README.md) before syncing.
- Sync `prokrust-system` before this workspace when changing connector identities or token admission.
- Sync the private registry application and wait for the workspace's
  `harbor-reader` ExternalSecret to report Ready.

After sync, verify the enrollment hook completes and the workspace namespace
reports `prokrust.ai/enrollment-phase=Ready`. The workspace chart manages the default policy, S3 artifact store, and on-demand Ballista cluster. The existing Ballista service accounts keep their separate IRSA role.
