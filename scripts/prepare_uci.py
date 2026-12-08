# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = ["duckdb==2.0.1", "fastexcel==0.22.0", "pyarrow==26.0.1"]
# ///
"""Prepare a deterministic Prokrust purchase graph from UCI Online Retail II.

D. Chen (2012), Online Retail II, UCI Machine Learning Repository.
https://doi.org/10.24432/C5CG6D | CC BY 4.0 https://creativecommons.org/licenses/by/4.0/
Changes include overlap removal, filtering, surrogate IDs, invoice-level
availability, first-observation attributes and aggregated invoice products.

Run with uv run prepare_uci.py <new-output-directory> outside the checkout.
Optionally supply --archive /path/to/online-retail-ii.zip to work offline.
One Parquet file per table. Keep the manifest separate from table selectors.
"""

import argparse
import hashlib
import io
import json
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

import duckdb
import fastexcel
import pyarrow as pa
import pyarrow.parquet as pq

SOURCE = "https://archive.ics.uci.edu/static/public/502/online+retail+ii.zip"
ZIP_SHA = "572e36277c2390fbfde10664750731e0a86f55e33470d91919085f0408e67bfb"
XLSX_SHA = "bcbe73b35f5b7babf197fb0cb983a11f5d9ff929078d4aa53d171b1f2df2e980"
EXPECTED = {
    "customers": 5852,
    "products": 4619,
    "invoices": 36594,
    "invoice_lines": 766079,
}
UTC_NS = pa.timestamp("ns", tz="UTC")
TYPES = {
    "created_at": UTC_NS,
    "country": pa.string(),
    "stock_code": pa.string(),
    "stock_family": pa.string(),
    "first_price": pa.float64(),
    "unit_price": pa.float64(),
    **{
        col: pa.int64()
        for col in (
            "id",
            "customer_id",
            "product_id",
            "invoice_id",
            "quantity",
            "line_count",
        )
    },
}
ATTRIBUTION = {
    "citation": "Chen, D. (2012). Online Retail II. UCI Machine Learning Repository. https://doi.org/10.24432/C5CG6D",
    "license": "CC BY 4.0 https://creativecommons.org/licenses/by/4.0/",
    "changes": "Combined and filtered worksheets, replaced IDs, aggregated invoice products, derived event times and first-seen attributes.",
}


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def extract(db, archive):
    check(
        hashlib.sha256(archive).hexdigest() == ZIP_SHA,
        "source archive checksum mismatch",
    )
    with ZipFile(io.BytesIO(archive)) as src:
        data = src.read("online_retail_II.xlsx")
    check(hashlib.sha256(data).hexdigest() == XLSX_SHA, "workbook checksum mismatch")
    book = fastexcel.read_excel(data)
    for idx, expected in enumerate((525461, 541910)):
        sheet = book.load_sheet(
            idx,
            dtypes={"Invoice": "string", "StockCode": "string", "Customer ID": "float"},
            schema_sample_rows=20000,
        ).to_arrow()
        check(len(sheet) == expected, f"unexpected sheet {idx} size")
        db.register("sheet", sheet)
        db.execute(f"""
            create temp table sheet{idx} as
            select trim(Invoice) as inv, trim(StockCode) as sku,
                   "Customer ID"::bigint as customer, trim(Country) as country,
                   InvoiceDate as t, Quantity::bigint as qty, Price::decimal(12,4) as price
            from sheet
        """)
        db.unregister("sheet")


def normalize(db):
    # The sheets overlap. The later sheet contains every eligible pair in the overlap.
    check(
        not db.sql("""
        select inv, sku, customer from sheet0 where t >= '2010-12-01'
        and customer is not null and qty > 0 and price > 0
        except select inv, sku, customer from sheet1
    """).fetchall(),
        "second sheet no longer covers the overlap",
    )
    db.execute("""
        create temp table retained as
        select *, max(t) over (partition by inv) as created_at
        from (from sheet0 where t < '2010-12-01' union all from sheet1)
        where customer is not null and qty > 0 and price > 0
          and not starts_with(upper(inv),'C')
          and regexp_full_match(sku,'[0-9]{5}[A-Za-z]*');
    """)
    check(
        db.sql("select count(*) from retained").fetchall()[0][0] == 788187,
        "unexpected retained count",
    )
    check(
        not db.sql("""
        select inv from retained group by inv
        having count(distinct customer) != 1 or count(distinct country) != 1
    """).fetchall(),
        "ambiguous invoice",
    )
    # Use the time of the last retained line for the entire invoice. The
    # source gives no timezone. Preserve workbook wall time as UTC for a
    # reproducible benchmark, without implying knowledge of the original zone.
    # IDs increase in first-appearance order. Never use them as numeric features.
    db.execute("""
        create temp table lines as
        select customer, inv, sku, country, created_at, sum(qty)::bigint as quantity,
               sum(qty * price) / sum(qty) as unit_price
        from retained group by all;

        create temp table customer_map as
        select row_number() over (order by min(created_at), customer) as id,
               customer, min(created_at) as created_at,
               first(country order by created_at, inv) as country
        from lines group by customer;

        create temp table product_map as
        select row_number() over (order by min(created_at), sku) as id,
               min(created_at) as created_at, sku as stock_code,
               left(sku, 3) as stock_family,
               first(unit_price order by created_at, inv) as first_price
        from lines group by sku;

        create temp table invoice_map as
        select row_number() over (order by l.created_at, l.inv) as id,
               l.inv, c.id as customer_id, l.created_at, count(*) as line_count
        from lines l join customer_map c using(customer)
        group by l.created_at, l.inv, c.id;

        create temp view customers as select id, created_at, country from customer_map;
        create temp view products as select * from product_map;
        create temp view invoices as select id, customer_id, created_at, line_count from invoice_map;
        create temp view invoice_lines as
        select row_number() over (order by i.id, p.id) as id,
               i.id as invoice_id, i.customer_id, p.id as product_id,
               i.created_at, l.quantity, l.unit_price
        from lines l join invoice_map i using(inv)
        join product_map p on p.stock_code = l.sku;
    """)


def materialize(db, table, path):
    data = db.sql(f"select * from {table} order by id").to_arrow_table()
    schema = pa.schema(
        [pa.field(n, TYPES[n], nullable=False) for n in data.column_names],
        metadata=ATTRIBUTION,
    )
    data = data.cast(schema, safe=True).combine_chunks()
    pq.write_table(
        data,
        path,
        version="2.6",
        compression="zstd",
        compression_level=5,
        row_group_size=65536,
        write_statistics=True,
    )
    stored = pq.ParquetFile(path).read()
    check(stored.equals(data, check_metadata=True), f"Parquet mismatch for {table}")
    check(len(stored) == EXPECTED[table], f"unexpected row count for {table}")
    check(
        stored["id"].to_pylist() == list(range(1, len(stored) + 1)),
        f"invalid IDs for {table}",
    )
    db.register("out_" + table, stored)
    return {
        "path": path.name,
        "rows": len(stored),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "bytes": path.stat().st_size,
        "columns": {f.name: str(f.type) for f in stored.schema},
        "first_event": stored["created_at"][0].as_py().isoformat(),
        "last_event": stored["created_at"][-1].as_py().isoformat(),
    }


def verify(db):
    check(
        db.sql("""
        select count(*) from out_invoice_lines l
        left join out_invoices i on i.id=l.invoice_id
        left join out_customers c on c.id=l.customer_id
        left join out_products p on p.id=l.product_id
        where i.id is null or c.id is null or p.id is null
           or i.customer_id != l.customer_id or i.created_at != l.created_at
           or c.created_at > l.created_at or p.created_at > l.created_at
           or l.quantity <= 0 or l.unit_price <= 0 or not isfinite(l.unit_price)
    """).fetchall()[0][0]
        == 0,
        "broken reference, timestamp, quantity or price",
    )
    check(
        not db.sql("""
        select i.id from out_invoices i left join out_invoice_lines l on i.id=l.invoice_id
        group by i.id, i.line_count having count(distinct l.product_id) != i.line_count
    """).fetchall(),
        "incomplete invoice",
    )
    results = {}
    for day, expected in [
        ("2010-12-01", (49956, 21645)),
        ("2011-03-01", (55081, 22708)),
        ("2011-06-01", (56557, 24779)),
    ]:
        counts = db.sql(f"""
            with history as (select distinct customer_id,product_id from out_invoice_lines
                            where created_at <= timestamptz '{day} 00:00:00+00'),
                 labels as (select distinct customer_id,product_id from out_invoice_lines
                            semi join history using(customer_id)
                            where created_at > timestamptz '{day} 00:00:00+00'
                              and created_at <= timestamptz '{day} 00:00:00+00' + interval 90 day)
            select count(*), count(h.product_id) from labels l left join history h using(customer_id,product_id)
        """).fetchall()[0]
        check(counts == expected, f"label or repeat discrepancy at {day}")
        results[day] = {"labels": counts[0], "repeats": counts[1]}
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output directory must be new")
    if args.archive:
        archive = args.archive.read_bytes()
    else:
        with urlopen(SOURCE, timeout=120) as response:
            archive = response.read()
    with duckdb.connect(config={"threads": 4}) as db:
        db.execute("set timezone='UTC'")
        extract(db, archive)
        normalize(db)
        args.output.mkdir(mode=0o700, parents=True)
        tables = {
            name: materialize(db, name, args.output / f"{name}.parquet")
            for name in EXPECTED
        }
        manifest = {
            **ATTRIBUTION,
            "source": SOURCE,
            "zip_sha256": ZIP_SHA,
            "xlsx_sha256": XLSX_SHA,
            "clock": "Workbook wall time treated as UTC. All retained invoice products appear at the final retained line.",
            "tables": tables,
            "controls_90d": verify(db),
        }
        (args.output / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n"
        )
        print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
