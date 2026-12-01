# verielt

verielt checks, runs and signs one SQL transformation that a YAML contract
describes. It is for tables where a wrong number does harm, such as revenue,
billing and payouts.

For each run, verielt does four things:

1. It reads the SQL and rejects known bug classes. Examples are a join that
   repeats rows, a sum of an exchange rate, and USD added to EUR.
2. It runs the SQL on many small generated databases and reports the smallest
   one that breaks a rule in the contract.
3. It runs the SQL in DuckDB over local Parquet files and checks the inputs and
   the output against the contract. It also records which source rows fed each
   output row.
4. If every check passes, it signs an evidence file with an Ed25519 key and
   publishes the output.

A consumer of the data can then check the evidence against a policy of their
own, re-run the pipeline, trace an output row to its source rows and write an
HTML summary.

Everything runs on one machine, with no server. verielt accepts DuckDB SQL
only. The design is in
[docs/designs/verielt-v1.md](docs/designs/verielt-v1.md).

## Install

You need Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run verielt --help
```

`uv run python -m verielt` runs the same command.

DuckDB comes in as a Python package. If git 2.45 or later is on your `PATH`,
the evidence records the git commit of the SQL file and whether the contract's
files differ from that commit. Without git, both fields are `null` and the run
goes on.

## Try the example

The example builds `mart_daily_revenue`, a table of daily revenue in USD, from
orders in three currencies and the refunds against them. The folder holds the
contract, a correct query, a reference query and four buggy queries.

The output below comes from a terminal 100 columns wide. Words in angle
brackets, such as `<run-id>`, stand for values that differ on your machine.
[The example's README](examples/ecommerce_revenue/README.md) shows the failure
cases too.

### Make the input data

```sh
cd examples/ecommerce_revenue
uv run python make_data.py
```

The script writes 1,000 orders to `data/raw/orders.parquet` and 50 refunds to
`data/raw/refunds.parquet`.

### Check a buggy query

`check` runs the static checks, then the fuzzer. It reads no input data. The
`--sql` option checks another SQL file against the same contract.

```sh
uv run verielt check contract.yaml --sql models/buggy_fanout.sql
```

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

The command exits 1. The join repeats an order that has two refunds, so the
smallest failing database has one order and two refunds, and gross revenue
comes out as 4.0 when it should be 2.0.

The other buggy queries fail the same way:

| Query | Rules | Bug |
| --- | --- | --- |
| `buggy_unit_mix` | `SEM002` | It subtracts refunds in USD from order amounts in the order's own currency. |
| `buggy_unconverted_currency` | `SEM007` | It sums order amounts in USD, EUR and BRL without converting them. |
| `buggy_sum_fx_rate` | `SEM001`, `SEM007` | It multiplies the sum of the amounts by the sum of the exchange rates. |

### Check the correct query

```sh
uv run verielt check contract.yaml
```

```text
static checks passed
fuzzer passed: 50 databases checked, seed 42
```

A pass means that the fuzzer found no counterexample among those databases. It
does not mean that the SQL is correct. `--fuzz-cases` and `--seed` change the
count and the seed.

### Create a signing key

```sh
uv run verielt init-keys --out keys
```

```text
key ID: <key-id>
private key: keys/producer.key
public key: keys/producer.pub
```

Only you can read `producer.key`. The command refuses to overwrite either file.
The key ID is the SHA-256 of the raw public key.

### Publish

```sh
uv run verielt run contract.yaml --publish-dir published --key keys/producer.key
```

```text
published
run folder: published/mart_daily_revenue/runs/<run-id>
```

`run` checks the SQL as `check` does, runs it, checks the inputs and the
output, signs the evidence and publishes. It exits 1 and publishes nothing if
any check fails.

### Write a consumer policy

A consumer lists the contract fingerprints and producer keys they trust in a
policy file. `init-policy` writes one from the contract and the public key:

```sh
uv run verielt init-policy --product mart_daily_revenue --contract contract.yaml \
  --key keys/producer.pub --out policy.yaml
cat policy.yaml
```

```text
wrote <example-folder>/policy.yaml
apiVersion: verielt/v1
kind: ConsumerTrustPolicy
product_name: mart_daily_revenue
approved_contract_sha256:
- 032e2de1d2554e7936e2117300aaa3dbd068e48b5a8f2a76d778405505bfca06
trusted_keys:
- key_id: <key-id>
  public_key_path: keys/producer.pub
requirements:
  require_static_checks_passed: true
  require_fuzz_checks_passed: false
  require_all_invariants_passed: true
  required_invariant_ids:
  - inv_money_conservation
  - inv_non_negative_gross
  - inv_reference_equivalence
  require_tuple_provenance: true
  max_age_hours: 24.0
```

The policy approves the contract's current fingerprint and requires every
invariant that the contract lists.

### Verify

A consumer runs `verify` before reading the data:

```sh
uv run verielt verify published/mart_daily_revenue --policy policy.yaml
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

It exits 0 when every line is `ok`. Otherwise each failed line starts with
`FAIL` and a reason code, the last line is `NOT verified`, and it exits 1. The
policy above accepts evidence for 24 hours.

### Trace one output row

```sh
uv run verielt trace published mart_daily_revenue --where order_date=2026-10-01 \
  --contract contract.yaml
```

```text
output row:
┏━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━┓
┃ order_date ┃ gross_revenue ┃ total_refunds ┃ net_revenue ┃
┡━━━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━┩
│ 2026-10-01 │ 6060.482      │ 397.4126      │ 5663.0694   │
└────────────┴───────────────┴───────────────┴─────────────┘
source IDs of orders (34): o0001, o0031, o0061, ..., o0991
source IDs of refunds (5): r001, r002, r021, r027, r028
raw rows of orders (34 of 34):
┏━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━┓
┃ order_id ┃ order_date ┃ currency ┃ gross_amount ┃ fx_rate ┃
┡━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━┩
│ o0001    │ 2026-10-01 │ EUR      │ 474.19       │ 1.08    │
│ o0031    │ 2026-10-01 │ USD      │ 250.08       │ 1.0     │
│ o0061    │ 2026-10-01 │ EUR      │ 342.95       │ 1.08    │
...
│ o0931    │ 2026-10-01 │ USD      │ 48.35        │ 1.0     │
│ o0961    │ 2026-10-01 │ BRL      │ 341.58       │ 0.18    │
│ o0991    │ 2026-10-01 │ EUR      │ 340.06       │ 1.08    │
└──────────┴────────────┴──────────┴──────────────┴─────────┘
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

Each `...` marks rows or IDs cut here: the trace prints all 34 orders. Give one `--where` for each column
of the output grain, with the value written as DuckDB prints it. Without
`--contract`, `trace` prints the output row and the source IDs but no raw rows.
`trace` checks that the output and provenance files match the evidence, but
checks no signature, so run `verify` first on data you do not trust.

### Write a summary page

```sh
uv run verielt report published/mart_daily_revenue --policy policy.yaml --out card.html
```

```text
wrote card.html
verified
```

`card.html` is one page with no scripts or external links. It shows the result
of `verify`, each invariant with its values, and the checks the run recorded.
It is a summary and proves nothing on its own. When nobody the policy trusts
signed the evidence, the page says so and shows each result as a claim.
`report` exits 0 once it has written the page, even when the page says
`Not verified`.

### Replay the run

A consumer who has the contract, the SQL and the inputs can run the pipeline
again and compare the result with the evidence:

```sh
RUN=$(cat published/mart_daily_revenue/CURRENT)
uv run verielt replay contract.yaml \
  --evidence published/mart_daily_revenue/runs/$RUN/mart_daily_revenue.evidence.json \
  --policy policy.yaml
```

```text
reproduced
duckdb: <version> in the evidence, <version> here
git commit: <commit>; dirty: <true-or-false>
```

Outside a git work tree the last line reads
`git commit: none recorded; dirty: unknown`.

`replay` also fingerprints the data file and the provenance file in the
evidence file's folder, and lists a difference if either is missing or does
not match the evidence. It does not apply the policy's `requirements` or check
how old the evidence is, so run `verify` for those.

### Clean up

```sh
rm -rf data keys published .hypothesis __pycache__ policy.yaml card.html
```

## How a run works

`verielt run` calls `run_pipeline`, which takes these steps in order and stops
at the first failure:

1. It loads the contract and the private key. A bad contract raises
   `ContractError`, and a bad key file raises `KeyFileError`.
2. It runs the static checks. If one fails, it returns `blocked_static`.
3. It runs the fuzzer, unless you pass `--no-fuzz`. If the fuzzer finds a
   counterexample, the run returns `blocked_fuzz`. If every database the fuzzer
   generates breaks an assumption, the fuzzer raises `ContractError`.
4. It creates a staging folder, `.staging/<run_id>/`, in the product folder.
5. It reads each input once, then runs the input checks and the assumptions.
6. It runs the SQL, writes the output to Parquet and reads the file back.
7. It runs the invariants and the built-in output checks on the file as read
   back.
8. It runs an instrumented copy of the SQL to record provenance, then checks
   that the copy's rows match the output.
9. It signs the evidence, moves the staging folder to `runs/<run_id>/` and
   points `CURRENT` at it.

A failure in steps 5 to 8 returns `audit_failed` and leaves the staging folder
in place, with an unsigned `failed_evidence.json`. An exception after step 4
also returns `audit_failed`, with stage `exception`. verielt never publishes
output that failed a check.

The provenance rewriter does not handle some SQL, such as window functions,
set operations and functions whose value can change between runs. For that
SQL, step 8 falls back to `table_level_fallback` provenance. The run can still
publish, and the evidence records the reason. The provenance file then holds
one row for each input, with no row-level trace.

## What the evidence proves

The table lists what a consumer can and cannot prove from a run's evidence.

| Claim | Proved? |
| --- | --- |
| The output file is the file the producer published. | Yes. The signed evidence holds a fingerprint of the output's data, and any change to the data changes it. |
| A key the consumer trusts signed the evidence. | Yes. `verify` checks the Ed25519 signature against a key in the consumer's own policy. |
| The producer built the output under a contract the consumer approved. | Yes. The policy lists the contract fingerprints the consumer accepts. |
| The listed checks ran and passed. | Only for a consumer who has the inputs and runs `verielt replay`. For anyone else, it is the producer's signed claim. |
| The SQL is correct for every input. | No. The fuzzer searched a fixed number of small databases. |
| The numbers match business intent. | Only for the intent that the contract states as invariants. |
| A business owner approved the invariants. | No. The policy records which contract the consumer accepted, not who reviewed it. |
| The inputs were complete and correct. | No. The evidence shows which inputs the run used and that they met the contract's assumptions. |
| The output is the producer's latest run. | No. Anyone who can write the publish folder can point `CURRENT` at an older signed run. `max_age_hours` bounds how old it can be. |

## Commands

`uv run verielt <command> --help` lists every option.

| Command | Does | Exits 0 when |
| --- | --- | --- |
| `init-keys --out DIR` | Writes a key pair and prints the key ID. | It wrote the pair. |
| `init-policy --product NAME --contract FILE --key PUB --out FILE` | Writes a consumer policy. It refuses to overwrite one. | It wrote the policy. |
| `check CONTRACT [--sql FILE] [--fuzz-cases N] [--seed S]` | Runs the static checks and the fuzzer. | Both pass. |
| `run CONTRACT --publish-dir DIR --key KEY [--sql FILE] [--no-fuzz]` | Checks, runs, signs and publishes. | It published. |
| `verify TARGET --policy FILE [--evidence FILE]` | Checks a published dataset against a policy. | Every check passes. |
| `replay CONTRACT --evidence FILE --policy FILE [--sql FILE] [--input NAME=PATH] [--fuzz] [--accept-tolerance REL]` | Runs a signed run again, compares it with the evidence and checks the published files beside it. | The result is `reproduced` or `reproduced_within_tolerance`. |
| `trace DIR PRODUCT --where COL=VALUE [--contract FILE] [--raw NAME=PATH] [--run ID]` | Shows the source rows behind one output row. | It found the row. |
| `report TARGET --policy FILE --out FILE [--evidence FILE]` | Verifies and writes the HTML summary. | It wrote the page, verified or not. |

`TARGET` is a product folder, such as `published/mart_daily_revenue`, or a
published Parquet file together with `--evidence`. A bad contract, policy or
key file, or an argument value the command checks itself, such as an unknown
input name or a negative `--accept-tolerance`, prints `error: ...` and exits 1.
`verify` reports a problem in the published files as a `FAIL` line. A wrong
command line prints the usage line and exits 2: a missing or unknown option,
`--fuzz-cases` below 1, a `NAME=PATH` or `COL=VALUE` with no `=`, or a name
given twice in `--where`, `--raw` or `--input`.

`replay` reports one of these outcomes:

| Outcome | Meaning |
| --- | --- |
| `reproduced` | The replay's own checks all passed, and its fingerprints and check results match the evidence, as do the fingerprints of the published files beside it. |
| `reproduced_within_tolerance` | Only floats differ, by no more than `--accept-tolerance`. |
| `not_reproduced` | Any other difference, including floats beyond `--accept-tolerance` or with no tolerance set. Each difference is listed. |
| `inconclusive` | The DuckDB version, or the Hypothesis version with `--fuzz`, differs from the evidence. |
| `rejected` | The signature, product or contract approval failed, so nothing ran. |

## Contract reference

A contract is a YAML file. verielt resolves every relative path in it against
the contract's own folder. For a full example, see
[examples/ecommerce_revenue/contract.yaml](examples/ecommerce_revenue/contract.yaml).

### Top-level fields

| Field | Meaning |
| --- | --- |
| `apiVersion` | Always `verielt/v1`. |
| `kind` | Always `DataProductContract`. |
| `metadata.name` | The product name. It names the product folder and the output files, so it must be 1 to 128 letters, digits, `.`, `_` or `-`, and start with a letter or digit. |
| `metadata.version`, `metadata.owner` | Free text. Both are required. |
| `metadata.description` | Optional free text. |
| `inputs` | A map from input name to table. Each name becomes a DuckDB table name, so it must be a plain SQL identifier. |
| `assumptions` | Optional rules that span inputs. Each has `id`, `description` and `sql`. The SQL returns the number of rows that break the rule, and the check passes at 0. |
| `transformation.dialect` | Always `duckdb`. |
| `transformation.sql_path` | The SQL file to run. It must hold exactly one `SELECT`. |
| `transformation.allow_fanout` | `true` turns off rule `SEM003`. The default is `false`. |
| `transformation.allow_mixed_units` | `true` turns off rule `SEM007`. The default is `false`. |
| `output` | The output table. |
| `invariants` | The rules the output must meet. |

### Tables

An input takes all of these fields. The output takes only `grain`, `columns`
and `odcs`.

| Field | Meaning |
| --- | --- |
| `path` | The Parquet file to read. |
| `grain` | The columns that identify one row. verielt checks that they are unique. |
| `columns` | A map from column name to column. |
| `odcs` | `{ path, schema }`. It imports the column names, types, nullability and grain from an ODCS v3 file. An imported column may then add only `unit`, `unit_column`, `additivity` and `converts`. |
| `relationships` | Foreign keys. Each has `columns`, `references: { input, columns }` and `cardinality`, which is `many_to_one` or `one_to_one`. The referenced columns must be the referenced input's grain. |
| `checks` | Per-row rules. Each has `id`, `sql` and an optional `description`. The SQL is a condition on one row, and a row fails when the condition is not true, which includes NULL. |

### Columns

| Field | Meaning |
| --- | --- |
| `type` | The DuckDB type, such as `VARCHAR`, `DOUBLE` or `DATE`. |
| `nullable` | `false` makes verielt check that the column holds no NULL. A grain column cannot be nullable, and leaving it unset counts as `false`. |
| `unit` | A fixed unit, such as `USD`. |
| `unit_column` | The column that names each row's unit, such as `currency`. A column sets `unit` or `unit_column`, not both. |
| `additivity` | `additive`, `semi_additive` or `non_additive`. A non-additive value, such as a rate, must not be summed. |
| `converts` | `{ unit_column, to }`. It marks a rate that converts the unit named in `unit_column` to the unit `to`. |

### Invariants

Every invariant has `type`, `id` and `description`. In invariant SQL, each
input is a table named after its key in `inputs`, and the output is
`__output__`.

| `type` | Other fields | Passes when |
| --- | --- | --- |
| `conservation` | `lhs`, `rhs`, `tolerance` | The two queries return numbers no more than `tolerance` apart. |
| `assertion` | `sql`, `expected` | The query returns the value `expected`. |
| `row_preservation` | `input`, `relation` | The output's row count is equal to (`eq`), at most (`le`) or at least (`ge`) the input's. |
| `reference_equivalence` | `reference_sql_path`, `tolerance` | The reference query gives the same rows, matched on the output grain. Floats may differ by up to `tolerance`. Every other value must be equal. |

IDs must be plain SQL identifiers and unique across invariants, checks and
assumptions. The built-in IDs `output_grain`, `output_not_null`,
`output_types` and `provenance` are reserved.

### Built-in checks

verielt adds these checks to every run:

| Check ID | Passes when |
| --- | --- |
| `input_schema:<input>` | The input has every declared column with the declared type. Extra columns are allowed. |
| `input_grain:<input>` | The input's grain is unique. |
| `input_not_null:<input>` | No `nullable: false` column holds a NULL. |
| `relationship:<input>:<n>` | Every key of relationship `n` exists in the referenced input. For `one_to_one`, each key also appears once. |
| `output_grain` | The output's grain is unique. |
| `output_not_null` | No `nullable: false` output column holds a NULL. |
| `output_types` | The output has exactly the declared columns, each with its declared type. |
| `provenance` | The instrumented copy of the SQL gives the same rows as the output. |

### Static rules

| Rule | Fires when |
| --- | --- |
| `SEM000_CHECKER_ERROR` | verielt cannot parse the SQL, the SQL is not exactly one query, or a rule raised an exception. |
| `SEM001_NON_ADDITIVE_AGG` | `SUM` runs over a non-additive or semi-additive value, or `AVG` over a non-additive one. |
| `SEM002_UNIT_MISMATCH` | An expression combines values in different units, or an output column's unit differs from the contract's. |
| `SEM003_UNSAFE_JOIN_FANOUT` | A join can repeat rows, and the query then applies `SUM`, `AVG` or a non-distinct `COUNT` to them. It allows `SUM` or `AVG` of an unrepeated additive measure times one `non_additive` column from a table whose grain the join covers, such as `SUM(oi.quantity * p.unit_price)`. |
| `SEM004_CROSS_JOIN` | The query has a cross join, or a join with no equality between its two sides. |
| `SEM005_OUTPUT_SCHEMA_MISMATCH` | The output column names differ from `output.columns`. |
| `SEM006_UNKNOWN_INPUT` | The query reads a table that is neither an input nor one of its own CTEs. |
| `SEM007_MIXED_UNIT_AGG` | `SUM` or `AVG` runs over values whose unit changes from row to row, and the query does not group by the unit column. |

## Python API

The package exports these functions. They raise a `verielt.errors.VerieltError`
for a problem in your files or arguments.

| Function | Does |
| --- | --- |
| `load_contract(path, sql_override=None)` | Loads and validates a contract and returns a `LoadedContract`. `sql_override` replaces `transformation.sql_path`. |
| `check_sql(contract, sql)` | Runs the static rules. Pass `loaded.spec` as `contract`. |
| `fuzz(contract, sql, num_cases=50, seed=42, max_shrink_runs=500)` | Runs the fuzzer. Pass a `LoadedContract` as `contract`. |
| `generate_keypair(out_dir)` | Writes `producer.key` and `producer.pub` and returns the key ID and both paths. |
| `run_pipeline(contract_path, publish_dir, private_key_path, *, sql_path=None, run_fuzzer=True, fuzz_cases=50, seed=42)` | Runs the steps in [How a run works](#how-a-run-works) and returns a `RunResult`. |
| `write_policy(product, contract_path, public_key_path, out_path)` | Writes a consumer policy. |
| `load_policy(path)` | Loads and validates a consumer policy. It fails if a key ID does not match its public key file. |
| `verify_dataset(target, policy_path, evidence_path=None, now=None)` | Runs the checks of `verify` and returns a report with `verified` and `items`. |
| `replay(contract_path, evidence_path, policy_path, input_overrides=None, sql_path=None, run_fuzzer=False, accept_tolerance=None)` | Runs a signed run again and returns a report with `outcome` and `differences`. |
| `trace_output_row(published_dir, product_name, grain_filter, raw_input_paths=None, run_id=None, max_raw_rows=100, contract_path=None)` | Returns one output row, its source IDs and, with the contract, the raw rows. |
| `render_card(target, policy_path, out_path, evidence_path=None, now=None)` | Verifies, writes the HTML summary and returns the verification report. |

### Run results

`RunResult.status` is one of these values:

| `status` | Meaning |
| --- | --- |
| `published` | Every check passed. `run_dir` and `evidence_path` point at the published run. |
| `blocked_static` | A static rule fired. `static.violations` lists the findings. |
| `blocked_fuzz` | The fuzzer found a counterexample. `fuzz.witness` holds it. |
| `audit_failed` | A check failed or the run raised an exception after staging began. `stage` says where, and `staging_dir` holds the failed run. |

`stage` is one of `input_checks`, `transformation`, `invariants`,
`provenance` or `exception`. For `exception`, `error` holds the exception's
type and message. The other fields are `static`, `fuzz`, `run_id`,
`input_checks`, `invariants` and `provenance_mode`. Each entry in
`input_checks` and `invariants` has `id`, `passed`, and, where they apply,
`lhs`, `rhs`, `delta`, `tolerance`, `observed`, `expected` and `error`.

## Published files

```text
published/
  mart_daily_revenue/
    CURRENT                      the run_id of the latest published run
    runs/<run_id>/
      mart_daily_revenue.parquet
      mart_daily_revenue.provenance.parquet
      mart_daily_revenue.evidence.json
    .staging/<run_id>/           a run that failed its audit
      failed_evidence.json
```

The evidence file holds `schema_version`, `payload` and `signature`. The
payload holds fingerprints of the inputs, the output, the provenance, the SQL
and the contract. It also holds every check result, the provenance mode, and
the versions of verielt, DuckDB, sqlglot and Python.

The provenance file repeats the output grain and adds one `_prov_<input>`
column for each input, which lists the IDs of the source rows that fed that
output row; each ID comes from the input's grain columns. The provenance mode
`tuple_level` means that verielt traced every output row this way.

## Policy reference

`verify`, `replay` and `report` read the policy file. `replay` uses its keys,
product name and approved contracts. `verify` and `report` also apply its
`requirements`, which say what a consumer demands of a run. `verify` always
requires every recorded input check to have passed.

| Field | Meaning |
| --- | --- |
| `apiVersion`, `kind` | Always `verielt/v1` and `ConsumerTrustPolicy`. |
| `product_name` | The product the policy covers. |
| `approved_contract_sha256` | The contract fingerprints the consumer accepts. It needs at least one. |
| `trusted_keys` | Each entry has `key_id` and `public_key_path`. The path resolves against the policy's folder. |
| `requirements.require_static_checks_passed` | Default `true`. |
| `requirements.require_fuzz_checks_passed` | Default `false`. |
| `requirements.require_all_invariants_passed` | Default `true`. |
| `requirements.required_invariant_ids` | Invariants that must appear in the evidence and pass. Default empty. |
| `requirements.require_tuple_provenance` | Default `true`, which rejects a run with `table_level_fallback` provenance. |
| `requirements.max_age_hours` | The oldest evidence the consumer accepts. Default `24`. |

The contract fingerprint covers the resolved contract and the content of every
file it names, except the input data and the transformation SQL. So a fix to
the SQL does not force every consumer to approve the contract again.

## Develop

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
uv run mypy src evals tools .github/factory/factory.py
uv run python -m evals
```

`uv run pytest` skips one timing test. To run it, set `VERIELT_PERF=1`.

`uv run python -m evals` scores verielt against the suites in `evals/suites/`. A
suite is a contract and a folder of cases. A case is a query, `<id>.sql`, and
its pin, `<id>.yaml`. The pin says whether the query is correct or buggy, and
lists what the static rules and the fuzzer report for it. The command prints
one row for each case, then how many of the bugs verielt caught and how many
correct queries it blocked. It exits 1 when a measurement differs from its pin.
So a change to what verielt blocks must change a pin in the same commit.
