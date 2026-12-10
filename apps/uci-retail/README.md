# UCI Online Retail II

This workspace reads four private, versioned Parquet objects through
[uci-retail-s3](definitions/connections/uci-retail-s3.yaml). The
[graph](definitions/graphs/uci-retail.yaml) connects customers, invoices,
invoice lines and products. The [query](definitions/queries/next-products-90d.yaml)
ranks ten products per customer for the next 90 days. Repeat purchases count.

```sql
PREDICT LIST_DISTINCT(invoice_lines.product_id, 0, 90, days)
RANK TOP 10
FOR EACH customers.id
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
create the tables, graph, query and [snapshot](definitions/snapshot.yaml).
The snapshot verifies all four source reads and materializes the graph.
A full sync can incur CPU and storage costs. It does not start training,
predictions or an inference endpoint. Demo validates a pinned ServingRuntime
for every workspace. The controller can read this template and watch
InferenceServices here. For private parity testing, the controller can also
apply only the named `uci-identity-1209-probe` InferenceService. Remove this
permission after the test.
