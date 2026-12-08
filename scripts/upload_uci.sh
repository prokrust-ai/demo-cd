#!/usr/bin/env bash
# Seed or verify the private source objects declared in the UCI workspace.
# No overwrite or delete. Run with an authorized, short-lived Demo session.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
data=${1:?Pass the directory produced by prepare_uci.py}
manifest="$root/apps/uci-retail/manifest.json"
bucket=prokrust-demo-working-390992144652-us-west-2-an
owner=390992144652
prefix=datasets/uci-retail/v1
export AWS_REGION=us-west-2 AWS_PAGER=""

cmp "$manifest" "$data/manifest.json"
for table in customers products invoices invoice_lines; do
    name="$table.parquet"
    file="$data/$name"
    expected=$(jq -er --arg t "$table" '.tables[$t].sha256' "$manifest")
    actual=$(openssl dgst -sha256 -binary "$file" | od -An -v -tx1 | tr -d ' \n')
    [[ "$expected" == "$actual" ]] || { echo "Digest mismatch for $name" >&2; exit 1; }
done

for table in customers products invoices invoice_lines; do
    name="$table.parquet"
    file="$data/$name"
    key="$prefix/$name"
    hash=$(openssl dgst -sha256 -binary "$file" | openssl base64 -A)
    scope=(--bucket "$bucket" --expected-bucket-owner "$owner")
    prior=$(aws s3api list-object-versions "${scope[@]}" --prefix "$key" --output json)
    count=$(jq -er --arg k "$key" '[.Versions[]?,.DeleteMarkers[]?] | map(select(.Key == $k)) | length' <<<"$prior")
    if [[ "$count" == 0 ]]; then
        aws s3api put-object "${scope[@]}" --key "$key" --body "$file" \
            --if-none-match '*' --server-side-encryption AES256 \
            --content-type application/vnd.apache.parquet --checksum-sha256 "$hash" >/dev/null
    fi
    aws s3api head-object "${scope[@]}" --key "$key" --checksum-mode ENABLED --output json |
        jq -er --arg k "$key" --arg hash "$hash" '
            select(.VersionId and .VersionId != "null" and .ChecksumSHA256 == $hash
                   and .ServerSideEncryption == "AES256") | [$k,.VersionId,.ContentLength] | @tsv'
done
