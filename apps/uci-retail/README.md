# UCI Online Retail II

This workspace reads [four public Parquet files](https://github.com/prokrust-ai/datasets/tree/e78434217f72860a6c3c2ba698de0693d5b42c9a/uci-retail/v1)
without a GitHub token. The [GitHub connection](definitions/connections/uci-retail-github.yaml)
pins the commit, byte count and SHA-256 of each file. The
[graph](definitions/graphs/uci-retail.yaml) connects customers, invoices,
invoice lines and products. The [90-day query](definitions/queries/next-products-90d.yaml)
ranks ten products per customer. The [14-day query](definitions/queries/next-products-14d.yaml)
ranks five. Both include repeat purchases.

```sql
PREDICT LIST_DISTINCT(invoice_lines.product_id, 0, 14, days)
RANK TOP 5
FOR EACH customers.id
```

## Compare 14-day recommendations

Two studies compare the same twelve profiles by validation NDCG@5. The
[CPU study](definitions/workloads/14d/training-study.yaml) fits independent
experts with `IndependentTemporalV1`. The
[GPU study](definitions/workloads/14d/training-study-gpu.yaml) trains the
default `HeteroCountTimeV2` graph model on CUDA. It validates each epoch and
stops after two checks without improvement or four epochs.

Both use seed 44 and the same snapshot. Ten observation dates fall 14 days apart from
July 22 to November 25, 2011. The final label window ends on December 9.
Only earlier purchases are visible when ranking a customer's next products.

The baseline sets all three strengths to 1. For each repeat/discovery pair
`(1, 1)`, `(1, 0.25)`, `(0.5, 1)` and `(0.25, 1)`, each study tries seasonality
at 1, 0.5 and 0. Both repeat and new products stay eligible. Compare scores
within each group of three to see how the seasonal signal affects ranking.

```sh
kubectl -n uci-retail get trainingstudy next-products-14d-experts next-products-14d-gpu-experts -o json |
  jq -r '["model", "repeat", "discovery", "seasonality", "phase", "validation NDCG@5"],
    (.items[] | .spec.template.model as $model |
    ([$model.linkTraining.experts] + .spec.grid.expertPlans) as $plans |
    (.status.trials[]? | $plans[.candidateIndex] as $p |
     [$model.family, $p.repeat, $p.discovery, $p.seasonality, .phase, .validationScore])) | @tsv'
```

## Data and clock

D. Chen (2012), [Online Retail II](https://doi.org/10.24432/C5CG6D), UCI Machine
Learning Repository. Data licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The [manifest](manifest.json) records source hashes, transformations, schemas,
row counts and checksums.

| Alias | Rows | Availability |
| --- | ---: | --- |
| customers | 5,852 | First retained purchase, with the first observed country |
| products | 4,619 | First retained sale, with the first price and SKU attributes |
| invoices | 36,594 | Last retained line on the invoice |
| invoice_lines | 766,079 | Same clock as the parent invoice |

Treat workbook times as UTC by convention. Use the second worksheet from
December 2010 to avoid overlap. Keep identified customers, positive prices
and quantities, non-cancelled invoices and merchandise stock codes. Group
duplicate product lines on the same invoice, use quantity-weighted prices
and replace identifiers with numeric keys. Stock family is a three-character
SKU prefix. No lifetime customer aggregates or later returns enter features.
The task predicts purchases in this filtered export. A historical replay
assumes complete invoices are available at the stated clock.

## Reproduce the source

The published files are ready to use. To rebuild them from the UCI workbook,
run these commands from the repository root. The script verifies both the
download and workbook before processing.

```sh
work=$(mktemp -d)
uv run scripts/prepare_uci.py "$work/data"
cmp apps/uci-retail/manifest.json "$work/data/manifest.json"
```

For a new revision, pin a new connection to its commit. Update the file sizes,
checksums, manifest and selectors together. Give the preparation a new name.

## Deploy

Private Demo infrastructure supplies the namespace, registry access, Argo
permissions and workload identities. The GitHub runtime uses a dedicated
ServiceAccount with access to S3 staging. The workspace writer and Ballista
use separate roles. The [previous S3 connection](definitions/connections/uci-retail-s3.yaml)
and its rotating Secret remain available for rollback.

Follow the [upgrade order](../../README.md#upgrade-an-existing-demo-installation).
The application controller can discover all twelve connection kinds.
Only GitHub and S3 have runtime access in this workspace. The GitHub runtime runs only in
`uci-retail`. Its [egress settings](../prokrust-system/connectors/github.yaml)
include the addresses of `raw.githubusercontent.com`. Check its DNS records
if the connector reports a timeout.

The enrollment hook runs before the connection. Sync waves then create the
tables, graph, queries, preparations and studies. Use
[uci-retail-github-v1](definitions/snapshot-github.yaml) for a fresh graph
snapshot from GitHub. The completed Demo studies stay bound to
[uci-retail-v1](definitions/snapshot.yaml), which retains its original
publication. The source change leaves those studies and their results intact.

```sh
kubectl -n uci-retail get githubconnection uci-retail-github
kubectl -n uci-retail get tables,graphs,predictionqueries
kubectl -n uci-retail get snapshotpreparation uci-retail-github-v1
```

A full sync on a fresh workspace starts training and can incur CPU, GPU and storage costs. The CPU
study allows three parallel trials, each with four workers, a 1500m CPU request
and a four-CPU limit. The GPU study runs one trial at a time on one NVIDIA GPU.
The workspace shares three producer slots across studies.
An image digest or producer limit change requires
[replacing the idle Ballista cluster](../../README.md#replace-an-idle-ballista-cluster)
before workspace sync. Verify its limit matches the policy and producer
semaphore before syncing the studies.

The workspace sync creates no batch prediction or inference endpoint.
The controller can read the pinned ServingRuntime and watch InferenceServices.
For the cluster-local purchase replay, the controller can create and patch
the InferenceServices named `uci-post-purchase-14d` and
`uci-post-purchase-v2-14d`. Manage the endpoints through the workspace API.
For IndependentTemporalV2, use the exact training snapshot and allow
request context only on `invoice_lines`. See the
[event example](https://docs.prokrust.ai/user/how-to/predict-after-an-event/#rank-links-from-one-event-table).
