# Example: daily revenue

This example builds `mart_daily_revenue`, daily net revenue in USD, from
`orders` (in USD, EUR and BRL) and `refunds`. The steps below walk through each
scenario in
[tests/test_e2e_scenarios.py](../../tests/test_e2e_scenarios.py). For what each
command does, see the [main README](../../README.md).

| File | What it is |
| --- | --- |
| `contract.yaml` | The contract: inputs, checks, output and three invariants. |
| `make_data.py` | Writes the input data. |
| `models/mart_daily_revenue.sql` | The correct query. |
| `models/ref_daily_revenue.sql` | The reference query for one invariant. |
| `models/buggy_*.sql` | Four queries with one bug each. |

## Set up

Run every command from this folder, in order. Later sections use the files that
earlier ones made.

```sh
uv sync
uv run python make_data.py
mkdir -p scratch
```

The output below comes from a terminal 100 columns wide. Words in angle
brackets, such as `<run-id>`, stand for values that differ on your machine.
`echo $?` after a command shows its exit code.

## 1. A join fan-out stops `check` and `run`

`check` reads no input data, so it works before `make_data.py` too.

```sh
uv run verielt check contract.yaml --sql models/buggy_fanout.sql
```

Exit code 1. The witness holds one order and its two refunds.

```text
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ rule                      ┃ severity ┃ message                     ┃ SQL                         ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ SEM003_UNSAFE_JOIN_FANOUT │ ERROR    │ joining r on [order_id] of  │ LEFT JOIN refunds AS r ON   │
│                           │          │ r does not cover its grain  │ r.order_id = o.order_id     │
│                           │          │ [refund_id], so rows of o   │                             │
│                           │          │ can repeat and              │                             │
│                           │          │ SUM(o.gross_amount *        │                             │
│                           │          │ o.fx_rate) counts them more │                             │
│                           │          │ than once                   │                             │
└───────────────────────────┴──────────┴─────────────────────────────┴─────────────────────────────┘
static checks failed
fuzzer failed: 68 databases checked, seed 42
witness input orders:
┏━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━┓
┃ order_id ┃ order_date ┃ currency ┃ gross_amount ┃ fx_rate ┃
┡━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━┩
│ 0        │ 2026-10-01 │ USD      │ 1.0          │ 2.0     │
└──────────┴────────────┴──────────┴──────────────┴─────────┘
witness input refunds:
┏━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━━┓
┃ refund_id ┃ order_id ┃ refund_amount ┃
┡━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━┩
│ 0         │ 0        │ 1.0           │
│ 00        │ 0        │ 1.0           │
└───────────┴──────────┴───────────────┘
witness output:
┏━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃ order_date ┃ gross_revenue ┃ total_refunds ┃ net_revenue ┃
┡━━━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ 2026-10-01 │ 4.0           │ 2.0           │ 2.0         │
└────────────┴───────────────┴───────────────┴─────────────┘
failed checks:
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━┓
┃ check                     ┃ values          ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━┩
│ inv_money_conservation    │ lhs: 4.0        │
│                           │ rhs: 2.0        │
│                           │ delta: 2.0      │
│                           │ tolerance: 0.01 │
├───────────────────────────┼─────────────────┤
│ inv_reference_equivalence │ tolerance: 0.01 │
│                           │ observed: 1     │
│                           │ expected: 0     │
└───────────────────────────┴─────────────────┘
```

`run` needs a key.

```sh
uv run verielt init-keys --out keys
uv run verielt run contract.yaml --publish-dir published --key keys/producer.key \
  --sql models/buggy_fanout.sql
```

`init-keys` exits 0:

```text
key ID: <key-id>
private key: keys/producer.key
public key: keys/producer.pub
```

`run` exits 1, prints `blocked_static` and the same rule table, and creates no
`published` folder.

## 2. The other three bugs stop `check`

```sh
uv run verielt check contract.yaml --sql models/buggy_sum_fx_rate.sql --fuzz-cases 5
uv run verielt check contract.yaml --sql models/buggy_unit_mix.sql --fuzz-cases 5
uv run verielt check contract.yaml --sql models/buggy_unconverted_currency.sql --fuzz-cases 5
```

Each exits 1 with a rule table:

| File | Rules in the table |
| --- | --- |
| `buggy_sum_fx_rate.sql` | `SEM001_NON_ADDITIVE_AGG`, `SEM007_MIXED_UNIT_AGG` |
| `buggy_unit_mix.sql` | `SEM002_UNIT_MISMATCH` |
| `buggy_unconverted_currency.sql` | `SEM007_MIXED_UNIT_AGG` |

Each table is followed by:

```text
static checks failed
fuzzer passed: 5 databases checked, seed 42
```

Five databases are too few for the fuzzer to find these bugs. With the default
50 it finds each one and prints a witness.

## 3. The correct query publishes, verifies, traces and reports

```sh
uv run verielt check contract.yaml --fuzz-cases 10 --seed 1
uv run verielt run contract.yaml --publish-dir published --key keys/producer.key
uv run verielt init-policy --product mart_daily_revenue --contract contract.yaml \
  --key keys/producer.pub --out policy.yaml
uv run verielt verify published/mart_daily_revenue --policy policy.yaml
```

All four exit 0. They print, in turn:

```text
static checks passed
fuzzer passed: 10 databases checked, seed 1
```

```text
published
run folder: published/mart_daily_revenue/runs/<run-id>
```

```text
wrote <example-folder>/policy.yaml
```

```text
ok   current_run: CURRENT names run <run-id>
ok   evidence: published/mart_daily_revenue/runs/<run-id>/mart_daily_revenue.evidence.json
ok   key: key <key-id> is in the policy
ok   signature: valid under the policy's key <key-id>
ok   product: evidence is for 'mart_daily_revenue'; the policy is for 'mart_daily_revenue'
ok   contract: contract 032e2de1d2554e7936e2117300aaa3dbd068e48b5a8f2a76d778405505bfca06 is approved by the policy
ok   data: published/mart_daily_revenue/runs/<run-id>/mart_daily_revenue.parquet
ok   data: published/mart_daily_revenue/runs/<run-id>/mart_daily_revenue.provenance.parquet
ok   output_digest: mart_daily_revenue.parquet: <fingerprint>; signed: <fingerprint>
ok   provenance_digest: mart_daily_revenue.provenance.parquet: <fingerprint>; signed: <fingerprint>
ok   static_checks: passed: True; rules violated: none
ok   input_checks: all 11 passed
ok   invariants: all 7 passed
ok   required_invariants: inv_money_conservation passed
ok   required_invariants: inv_non_negative_gross passed
ok   required_invariants: inv_reference_equivalence passed
ok   provenance_mode: provenance mode: tuple_level
ok   freshness: signed at <time>, checked at <time>
verified
```

Trace the row for 1 October and write the summary page:

```sh
uv run verielt trace published mart_daily_revenue --where order_date=2026-10-01 \
  --contract contract.yaml
uv run verielt report published/mart_daily_revenue --policy policy.yaml --out card.html
```

Both exit 0. The trace prints the output row, 34 order IDs from `o0001`, the
refund IDs `r001`, `r002`, `r021`, `r027` and `r028`, and then the raw rows.
Its last lines are:

```text
raw rows of refunds (5 of 5):
┏━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━┓
┃ refund_id ┃ order_id ┃ refund_amount      ┃
┡━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━┩
│ r001      │ o0001    │ 128.03130000000002 │
│ r002      │ o0001    │ 128.03130000000002 │
│ r021      │ o0241    │ 0.18               │
│ r027      │ o0331    │ 138.91             │
│ r028      │ o0271    │ 2.26               │
└───────────┴──────────┴────────────────────┘
```

`report` prints:

```text
wrote card.html
verified
```

Open `card.html` in a browser. It needs no network.

Save a copy of the good publish. Later sections change `published` and then
restore it.

```sh
cp -R published scratch/good
RUN=$(cat published/mart_daily_revenue/CURRENT)
RUN_DIR=published/mart_daily_revenue/runs/$RUN
EVIDENCE=$RUN_DIR/mart_daily_revenue.evidence.json
```

## 4. An edited row fails `verify`, and `report` still writes

Write a helper that adds 1.0 to the first value of a float column:

```sh
cat > scratch/edit.py <<'PY'
import sys

import pyarrow as pa
import pyarrow.parquet as pq

path, column = sys.argv[1], sys.argv[2]
table = pq.read_table(path)
values = table.column(column).to_pylist()
values[0] += 1.0
index = table.schema.get_field_index(column)
pq.write_table(table.set_column(index, column, pa.array(values, pa.float64())), path)
PY
uv run python scratch/edit.py $RUN_DIR/mart_daily_revenue.parquet gross_revenue
uv run verielt verify published/mart_daily_revenue --policy policy.yaml
```

`verify` exits 1. Its output matches section 3 except for these lines:

```text
FAIL OUTPUT_DIGEST_MISMATCH output_digest: mart_daily_revenue.parquet: <fingerprint>; signed: <fingerprint>
NOT verified
```

```sh
uv run verielt report published/mart_daily_revenue --policy policy.yaml \
  --evidence $EVIDENCE --out card.html
```

`report` exits 0: it wrote the page. The page says `Not verified`.

```text
wrote card.html
NOT verified
```

`trace` refuses the edited file:

```sh
uv run verielt trace published mart_daily_revenue --where order_date=2026-10-01
```

Exit code 1:

```text
error: published/mart_daily_revenue/runs/<run-id>/mart_daily_revenue.parquet: its fingerprint differs from the run's evidence; run `verielt verify`
```

Restore the publish:

```sh
rm -rf published && cp -R scratch/good published
```

## 5. Replay reproduces a publish

Replay the run from section 3:

```sh
uv run verielt replay contract.yaml --evidence $EVIDENCE --policy policy.yaml
```

Exit code 0:

```text
reproduced
duckdb: <version> in the evidence, <version> here
git commit: <commit>; dirty: <true-or-false>
```

`reproduced` means that the replay's own checks all passed, and that its
fingerprints and check results match the evidence, as do the fingerprints of
the data file and the provenance file beside it. Replay does not check the
policy's `requirements` or the evidence's age; `verify` checks those. Outside a git
work tree the last line reads `git commit: none recorded; dirty: unknown`.
Every replay below ends with the same version and git lines, unless it prints
`rejected`.

`--fuzz` runs the fuzzer again too. Publish into a second folder without the
fuzzer, then replay that run with `--fuzz`:

```sh
uv run verielt run contract.yaml --publish-dir published_nofuzz --key keys/producer.key --no-fuzz
uv run verielt replay contract.yaml \
  --evidence published_nofuzz/mart_daily_revenue/runs/$(cat published_nofuzz/mart_daily_revenue/CURRENT)/mart_daily_revenue.evidence.json \
  --policy policy.yaml --fuzz
```

Exit code 0. The run has no fuzz result, so replay says that it skipped that
comparison:

```text
reproduced
note: the evidence records no fuzz run, so replay skipped the fuzz comparison
duckdb: <version> in the evidence, <version> here
git commit: <commit>; dirty: <true-or-false>
```

## 6. Replay names a changed input

```sh
cp data/raw/orders.parquet scratch/orders.parquet
uv run python scratch/edit.py scratch/orders.parquet gross_amount
uv run verielt replay contract.yaml --evidence $EVIDENCE --policy policy.yaml \
  --input orders=scratch/orders.parquet
```

Exit code 1:

```text
not_reproduced
difference in artifacts.inputs.orders: replay: <fingerprint>; signed: <fingerprint>
duckdb: <version> in the evidence, <version> here
git commit: <commit>; dirty: <true-or-false>
```

## 7. Replay names changed SQL

```sh
uv run verielt replay contract.yaml --evidence $EVIDENCE --policy policy.yaml \
  --sql models/buggy_fanout.sql
```

Exit code 1:

```text
not_reproduced
difference in artifacts.sql_raw_sha256: replay: <fingerprint>; signed: <fingerprint>
duckdb: <version> in the evidence, <version> here
git commit: <commit>; dirty: <true-or-false>
```

## 8. A float tolerance

To make a difference in one float, change a recorded value by one part in 10¹²
and sign the evidence again. Only the holder of the private key can do this.

```sh
cat > scratch/resign.py <<'PY'
import base64
import json
import sys
from pathlib import Path

from verielt.evidence import canonical_payload_bytes
from verielt.runtime.attestation import load_private_key

path, case = Path(sys.argv[1]), sys.argv[2]
document = json.loads(path.read_text(encoding="utf-8"))
check = document["payload"]["runtime_invariants"][0]
if case == "nudge":
    check["lhs"] *= 1 + 1e-12
else:
    check["id"] = "[bold]\x1b[2Jfake"
    check["passed"] = False
key = load_private_key(Path("keys/producer.key"))
signature = key.sign(canonical_payload_bytes(document["payload"]))
document["signature"]["signature_b64"] = base64.b64encode(signature).decode("ascii")
path.write_text(json.dumps(document, indent=2), encoding="utf-8")
PY
uv run python scratch/resign.py $EVIDENCE nudge
uv run verielt replay contract.yaml --evidence $EVIDENCE --policy policy.yaml
uv run verielt replay contract.yaml --evidence $EVIDENCE --policy policy.yaml \
  --accept-tolerance 1e-9
```

Without a tolerance, exit code 1:

```text
not_reproduced
difference in runtime_invariants.inv_money_conservation.lhs: replay: 185278.984; signed: 185278.9840001853
largest relative float difference: 1.000135495765878e-12
duckdb: <version> in the evidence, <version> here
git commit: <commit>; dirty: <true-or-false>
```

With it, exit code 0, and the first line changes:

```text
reproduced_within_tolerance
difference in runtime_invariants.inv_money_conservation.lhs: replay: 185278.984; signed: 185278.9840001853
largest relative float difference: 1.000135495765878e-12
duckdb: <version> in the evidence, <version> here
git commit: <commit>; dirty: <true-or-false>
```

```sh
rm -rf published && cp -R scratch/good published
```

## 9. Replay rejects an untrusted key

Write a policy that trusts a different key:

```sh
uv run verielt init-keys --out scratch/other_keys
uv run verielt init-policy --product mart_daily_revenue --contract contract.yaml \
  --key scratch/other_keys/producer.pub --out scratch/other_policy.yaml
uv run verielt replay contract.yaml --evidence $EVIDENCE --policy scratch/other_policy.yaml
```

Replay exits 1 and runs nothing:

```text
rejected
difference in key: UNTRUSTED_KEY: key <key-id> is not in the policy
```

## 10. A broken assumption blocks `run`

`--break-assumption` adds a refund larger than its order.

```sh
uv run python make_data.py --break-assumption
uv run verielt run contract.yaml --publish-dir published_broken --key keys/producer.key --no-fuzz
```

Exit code 1:

```text
audit_failed
failed stage: input_checks
failed checks:
┏━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃ check                ┃ values      ┃
┡━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ refunds_within_order │ observed: 1 │
│                      │ expected: 0 │
└──────────────────────┴─────────────┘
files kept in: published_broken/mart_daily_revenue/.staging/<run-id>
```

The folder `.staging/<run-id>/` holds `failed_evidence.json`, and the product
folder has no `CURRENT`. Restore the data:

```sh
uv run python make_data.py
```

## 11. A counterexample blocks `run`

This query is right on the example data, which has refunds, and returns nothing
for a database without any. The static checks pass, so only the fuzzer can
catch it.

```sh
{ echo 'SELECT * FROM ('
  cat models/mart_daily_revenue.sql
  echo ') WHERE EXISTS (SELECT 1 FROM refunds)'; } > scratch/nothing_without_refunds.sql
uv run verielt check contract.yaml --sql scratch/nothing_without_refunds.sql
uv run verielt run contract.yaml --publish-dir published --key keys/producer.key \
  --sql scratch/nothing_without_refunds.sql
```

Both exit 1. `check` prints `static checks passed` and
`fuzzer failed: 2 databases checked, seed 42` before the witness. `run` prints:

```text
blocked_fuzz
witness input orders:
┏━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━┓
┃ order_id ┃ order_date ┃ currency ┃ gross_amount ┃ fx_rate ┃
┡━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━┩
│ a        │ 2026-10-01 │ USD      │ 1.0          │ 1.0     │
└──────────┴────────────┴──────────┴──────────────┴─────────┘
witness input refunds: no rows
witness output: no rows
failed checks:
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━┓
┃ check                     ┃ values          ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━┩
│ inv_money_conservation    │ lhs: 0.0        │
│                           │ rhs: 1.0        │
│                           │ delta: 1.0      │
│                           │ tolerance: 0.01 │
├───────────────────────────┼─────────────────┤
│ inv_reference_equivalence │ tolerance: 0.01 │
│                           │ observed: 2     │
│                           │ expected: 0     │
└───────────────────────────┴─────────────────┘
```

## 12. `trace` cases

A raw file that changed after the run still gives its rows, with a warning:

```sh
uv run verielt trace published mart_daily_revenue --where order_date=2026-10-01 \
  --contract contract.yaml --raw orders=scratch/orders.parquet --run $RUN
```

Exit code 0. The last line is:

```text
warning: input orders has changed since the run
```

Without `--contract`, `trace` gives IDs only:

```sh
uv run verielt trace published mart_daily_revenue --where order_date=2026-10-01
```

Exit code 0. After the output row:

```text
source IDs of orders (34): o0001, o0031, o0061, ..., o0991
source IDs of refunds (5): r001, r002, r021, r027, r028
pass --contract to see the raw rows
```

A row that does not exist:

```sh
uv run verielt trace published mart_daily_revenue --where order_date=1999-01-01
```

Exit code 1:

```text
error: no output row has order_date=1999-01-01
```

A raw file without the contract:

```sh
uv run verielt trace published mart_daily_revenue --where order_date=2026-10-01 \
  --raw orders=data/raw/orders.parquet
```

Exit code 1:

```text
error: raw rows need the contract, which declares each input's grain; pass contract_path (--contract on the command line)
```

## 13. Wrong command lines exit 2

```sh
uv run verielt trace published mart_daily_revenue --where order_date
uv run verielt trace published mart_daily_revenue --where order_date=2026-10-01 --raw orders
uv run verielt trace published mart_daily_revenue --where order_date=2026-10-01 \
  --where order_date=2026-10-01
uv run verielt trace published mart_daily_revenue
```

Each exits 2 and prints the usage line and an error box. The messages are, in
turn:

```text
Invalid value for --where: 'order_date' has no '='
Invalid value for --raw: 'orders' has no '='
Invalid value for --where: 'order_date' is given twice
Missing option '--where'.
```

## 14. Errors in files and arguments exit 1

Each command below exits 1, prints one `error:` line to stderr and prints no
traceback. `scratch/blocker` is a file where a folder should go.

```sh
echo 'in the way' > scratch/blocker
uv run verielt init-keys --out keys
uv run verielt init-keys --out scratch/blocker/keys
uv run verielt run contract.yaml --publish-dir scratch/blocker --key keys/producer.key --no-fuzz
uv run verielt init-policy --product mart_daily_revenue --contract contract.yaml \
  --key keys/producer.pub --out scratch/blocker/policy.yaml
uv run verielt init-policy --product other --contract contract.yaml \
  --key keys/producer.pub --out scratch/wrong_policy.yaml
uv run verielt report published/mart_daily_revenue --policy scratch/missing.yaml \
  --out scratch/other_card.html
```

```text
error: keys/producer.key: already exists; refusing to overwrite
error: scratch/blocker/keys: cannot write the key pair: [Errno 20] Not a directory: 'scratch/blocker/keys'
error: scratch/blocker/mart_daily_revenue: cannot create the staging folder: [Errno 20] Not a directory: 'scratch/blocker/mart_daily_revenue/.staging/<run-id>'
error: <example-folder>/scratch/blocker/policy.yaml: cannot write the policy: [Errno 17] File exists: '<example-folder>/scratch/blocker'
error: <example-folder>/contract.yaml: metadata.name: is 'mart_daily_revenue', but the policy names product 'other'
error: <example-folder>/scratch/missing.yaml: cannot read: No such file or directory
```

## 15. Text from the evidence prints as plain text

Put a control character and `rich` markup into a check ID, and sign again:

```sh
uv run python scratch/resign.py $EVIDENCE control
uv run verielt verify published/mart_daily_revenue --policy policy.yaml
```

`verify` exits 1 and prints both as plain text. The failed lines are:

```text
FAIL INVARIANT_FAILED invariants: failed: [bold]\x1b[2Jfake
FAIL MISSING_REQUIRED_INVARIANT required_invariants: inv_money_conservation is not in the evidence
NOT verified
```

```sh
rm -rf published && cp -R scratch/good published
```

## 16. Run as a module

```sh
uv run python -m verielt --help
```

Exit code 0. It lists `init-keys`, `init-policy`, `check`, `run`, `verify`,
`replay`, `trace` and `report`.

## Clean up

```sh
rm -rf data keys published published_nofuzz published_broken scratch policy.yaml \
  card.html .hypothesis __pycache__
```
