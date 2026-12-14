# UCI Online Retail II

This workspace reads four private, versioned Parquet objects through
[uci-retail-s3](definitions/connections/uci-retail-s3.yaml). The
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
row counts and checksums. The public repository contains no customer rows.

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

Use a private directory outside this repository. The script checks the
download and workbook before processing. The upload uses AWS CLI v2, jq,
OpenSSL and an authorized short-lived session. It refuses to replace existing
objects and verifies the current version, checksum and encryption.

```sh
work=$(mktemp -d)
uv run scripts/prepare_uci.py "$work/data"
bash scripts/upload_uci.sh "$work/data"
```

Keep data private. For changed inputs, use a new immutable prefix, connection
and snapshot name and update the manifest and table selectors together.
The connector resolves current object versions when planning a snapshot.

## Deploy

Private Demo infrastructure supplies the namespace, registry access, Argo
permissions, workload identities and rotating source Secret. Sync System
before the workspace so S3 controller access and browser targets exist.
The source reader, connector staging role, workspace writer and Ballista
have separate permissions. No source keys are stored in this repository.

The workspace enrollment hook runs before the connection. Sync waves then
create the tables, graph, queries, [snapshot](definitions/snapshot.yaml) and studies.
The snapshot verifies all four source reads and materializes the graph.
A full sync starts training and can incur CPU, GPU and storage costs. The CPU
study allows three parallel trials, each with four workers, a 1500m CPU request
and a four-CPU limit. The GPU study runs one trial at a time on one NVIDIA GPU.
The workspace shares three producer slots across studies.
When upgrading a workspace with a different producer limit,
drain producers and replace the idle `BallistaCluster/default` once. Verify
its limit matches the policy and producer semaphore before syncing the studies.

The workspace creates no batch prediction or inference endpoint.
Demo validates a pinned ServingRuntime
for every workspace. The controller can read this template and watch
InferenceServices here, with no permission to create or patch them.
