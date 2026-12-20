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

The application controller can discover all twelve installed connection kinds.
Only the six existing providers have `workspaceRbacBindings` for this namespace.
GitHub remains scoped to UCI. The five newly installed providers have no runtime
identities in this workspace.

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
| 0 | [BigQuery connection](definitions/connections/thelook-bigquery.yaml) using workload identity federation |
| 1 | Seven [tables](definitions/tables/) from the public TheLook dataset |
| 2 | The [thelook-main graph](definitions/graphs/thelook-main.yaml) and its nine relations |
| 3 | [90-day](definitions/queries/personal-recommendations-90d.yaml) and [14-day](definitions/queries/post-order-recommendations-14d.yaml) recommendation queries |
| 4 | [Snapshot preparation](definitions/workloads/90d/snapshot-preparation.yaml) for all seven graph tables |
| 5 | [Training study](definitions/workloads/90d/training-study.yaml) for the 90-day query |
| 6 | [Batch prediction](definitions/workloads/90d/batch-prediction.yaml) using the winning model |

**A full manual sync submits work that can incur BigQuery, GPU and CPU costs.**
For a definitions-only rollout, selectively sync waves 0 through 3 by resource.
Sync waves order submission. The Operator resolves the named producers and waits
for their outputs. Check current-generation readiness for the connection, tables,
graph and queries, then verify the preparation reaches Ready and the study and
prediction succeed. The 14-day query has no scheduled workload here.

The study omits `spec.template.model.family`. The training CRDs must default
this field and `TrainingRun.spec.model.family` to `HeteroCountTimeV2` before
syncing the workload. Existing manifests may still specify this value.

The preparation covers November 1, 2020 through November 1, 2026 UTC. Training
anchors end by August 1, 2026, leaving the full 90-day outcome window. Two
sequential GPU trials compare learning rates 0.001 and 0.0003 with seed 44.
The study selects by validation NDCG@10. The batch job inherits the winning
model's query and scores users at November 1, 2026 UTC using the same prepared
graph. It writes Parquet. The Operator creates the trial TrainingRuns. Use new
workload names for a new execution or changed inputs.

For an existing workspace, compare the live specs before syncing. Server-side
apply can adopt matching objects in place. Deleting and recreating them assigns
new UIDs, so snapshots and other records pinned to the old objects can lose
their link to the current definitions.

## Before syncing

- Apply the Demo-managed `prokrust` AppProject update. It authorizes Argo CD to
  target `thelook-ecommerce` and deploy the workspace resources, including
  the connector, definitions, preparation, study, training runs and batch prediction.
  Run the [live AppProject preflight](../../README.md) before syncing.
- Sync `prokrust-system` before this workspace when changing connector identities or token admission.
- If scheduler or executor image digests change, follow the
  [idle Ballista replacement procedure](../../README.md#replace-an-idle-ballista-cluster)
  before syncing the workspace. Keep the existing Ballista service accounts.
- Sync the private registry application and wait for the workspace's
  `harbor-reader` ExternalSecret to report Ready.

After sync, verify the enrollment hook completes and the workspace namespace
reports `prokrust.ai/enrollment-phase=Ready`. The workspace chart manages the default policy, S3 artifact store, and on-demand Ballista cluster. The existing Ballista service accounts keep their separate IRSA role.
