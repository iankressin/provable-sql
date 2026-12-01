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

Everything runs on one machine, with no server. verielt accepts DuckDB SQL
only.

## Status

The Python library covers the producer side. You can load a contract, check
and fuzz SQL, and run the full cycle that checks, signs and publishes. Two
parts are not built yet:

- The `verielt` command. `pyproject.toml` declares it, but `uv run verielt`
  fails with `ModuleNotFoundError: No module named 'verielt.cli'`.
- The consumer tools. They verify a dataset against a policy, re-run a
  pipeline to confirm its evidence, trace one output row to its source rows,
  and write an HTML summary.

The design, including the plan for both parts, is in
[docs/designs/verielt-v1.md](docs/designs/verielt-v1.md).

## Install

You need Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
```

DuckDB comes in as a Python package. If git 2.45 or later is on your `PATH`,
the evidence records the git commit of the SQL file and whether the contract's
files differ from that commit. Without git, both fields are `null` and the run
goes on.

## Try the example

The example builds `mart_daily_revenue`, a table of daily revenue in USD. It
reads orders in three currencies and the refunds against them. The folder
holds the contract, a correct query, a reference query and four buggy queries.
In this walkthrough you publish the correct query, watch verielt block each
buggy one, and then break an input on purpose.

### Make the input data

```sh
cd examples/ecommerce_revenue
uv run python make_data.py
```

The script writes 1,000 orders to `data/raw/orders.parquet` and 50 refunds to
`data/raw/refunds.parquet`.

### Create a signing key

Start Python in the same folder. Run every later step in this one session.

```sh
uv run python
```

```python
from pathlib import Path
from verielt import generate_keypair, run_pipeline

key = generate_keypair(Path("keys"))
print(key.key_id)
```

`generate_keypair` writes `keys/producer.key`, which only you can read, and
`keys/producer.pub`. It refuses to overwrite either file. The key ID is the
SHA-256 of the raw public key.

### Publish the correct query

```python
result = run_pipeline(Path("contract.yaml"), Path("published"), key.private_path)
print(result.status, result.provenance_mode)
for check in result.input_checks + result.invariants:
    print(check.passed, check.id)
```

The run takes a few seconds, most of it in the fuzzer. You see:

```text
published tuple_level
True input_schema:orders
True input_schema:refunds
True input_grain:orders
True input_not_null:orders
True gross_non_negative
True fx_positive
True input_grain:refunds
True input_not_null:refunds
True relationship:refunds:0
True refund_positive
True refunds_within_order
True inv_money_conservation
True inv_non_negative_gross
True inv_reference_equivalence
True output_grain
True output_not_null
True output_types
True provenance
```

The first eleven checks ran on the inputs, before the SQL. The other seven ran
on the output. `tuple_level` means that verielt traced each output row to the
source rows that fed it.

### Watch verielt block the buggy queries

The buggy queries share the contract. The `sql_path` argument runs a different
SQL file against it.

```python
for name in ["buggy_fanout", "buggy_unit_mix", "buggy_unconverted_currency", "buggy_sum_fx_rate"]:
    bad = run_pipeline(
        Path("contract.yaml"),
        Path("published"),
        key.private_path,
        sql_path=Path(f"models/{name}.sql"),
    )
    print(name, bad.status)
    for violation in bad.static.violations:
        print("   ", violation.rule_id)
```

You see:

```text
buggy_fanout blocked_static
    SEM003_UNSAFE_JOIN_FANOUT
buggy_unit_mix blocked_static
    SEM002_UNIT_MISMATCH
buggy_unconverted_currency blocked_static
    SEM007_MIXED_UNIT_AGG
buggy_sum_fx_rate blocked_static
    SEM001_NON_ADDITIVE_AGG
    SEM007_MIXED_UNIT_AGG
```

`blocked_static` means that the run stopped before it read any data. verielt
staged and published nothing. Each query has one bug:

| Query | Bug |
| --- | --- |
| `buggy_fanout` | It joins each order to its refunds, so an order with two refunds counts twice. |
| `buggy_unit_mix` | It subtracts refunds in USD from order amounts in the order's own currency. |
| `buggy_unconverted_currency` | It sums order amounts in USD, EUR and BRL without converting them. |
| `buggy_sum_fx_rate` | It multiplies the sum of the amounts by the sum of the exchange rates. |

Each violation also has a `message` that explains the finding in terms of the
query.

### Find a counterexample with the fuzzer

The static checks caught the fan-out bug by reading the SQL. The fuzzer
catches it by running the SQL. Call `fuzz` on its own:

```python
from verielt import fuzz, load_contract

loaded = load_contract(Path("contract.yaml"), sql_override=Path("models/buggy_fanout.sql"))
found = fuzz(loaded, loaded.sql_text)
print(found.passed)
print(found.witness.inputs)
print([failure.id for failure in found.witness.failures])
```

You see:

```text
False
{'orders': [{'order_id': '0', 'order_date': datetime.date(2026, 10, 1), 'currency': 'USD', 'gross_amount': 1.0, 'fx_rate': 2.0}], 'refunds': [{'refund_id': '0', 'order_id': '0', 'refund_amount': 1.0}, {'refund_id': '00', 'order_id': '0', 'refund_amount': 1.0}]}
['inv_money_conservation', 'inv_reference_equivalence']
```

The smallest failing database has one order and two refunds against it. The
join repeats the order, so gross revenue comes out as 4.0 when it should be
2.0. `found.witness.output` holds the wrong output rows.

By default `fuzz` checks 50 generated databases with seed 42. The
`num_cases` and `seed` arguments change both. A pass means that the fuzzer
found no counterexample among those databases. It does not mean that the SQL
is correct.

### Look at what verielt published

```python
import duckdb

run = result.run_dir
duckdb.sql(f"SELECT * FROM '{run}/mart_daily_revenue.parquet' ORDER BY order_date LIMIT 3").show()
duckdb.sql(
    f"SELECT order_date, _prov_refunds FROM '{run}/mart_daily_revenue.provenance.parquet' ORDER BY order_date LIMIT 3"
).show()
```

You see the output, then its provenance:

```text
┌────────────┬───────────────────┬───────────────────┬───────────────────┐
│ order_date │   gross_revenue   │   total_refunds   │    net_revenue    │
│    date    │      double       │      double       │      double       │
├────────────┼───────────────────┼───────────────────┼───────────────────┤
│ 2026-10-01 │          6060.482 │          397.4126 │         5663.0694 │
│ 2026-10-02 │         6958.2756 │             21.57 │         6936.7056 │
│ 2026-10-03 │ 7199.903800000001 │ 78.85000000000001 │ 7121.053800000001 │
└────────────┴───────────────────┴───────────────────┴───────────────────┘

┌────────────┬────────────────────────────────┐
│ order_date │         _prov_refunds          │
│    date    │           varchar[]            │
├────────────┼────────────────────────────────┤
│ 2026-10-01 │ [r001, r002, r021, r027, r028] │
│ 2026-10-02 │ [r032, r046]                   │
│ 2026-10-03 │ [r026, r035, r049]             │
└────────────┴────────────────────────────────┘
```

The provenance file repeats the output grain and adds one `_prov_<input>`
column for each input. Each value lists the grain keys of the source rows that
fed that output row. Five refunds fed the total for 1 October.

### Break an input on purpose

With `break_assumption=True`, `make_data` adds a refund that is larger than its
order. That breaks the contract's `refunds_within_order` assumption.

```python
from make_data import make_data

make_data(Path("."), break_assumption=True)
broken = run_pipeline(Path("contract.yaml"), Path("published"), key.private_path)
print(broken.status, broken.stage)
print([check.id for check in broken.input_checks if not check.passed])
print(Path("published/mart_daily_revenue/CURRENT").read_text().strip() == result.run_id)
make_data(Path("."))
```

You see:

```text
audit_failed input_checks
['refunds_within_order']
True
```

verielt stopped before the SQL ran. It wrote an unsigned record of the failure
to `broken.evidence_path`, under `published/mart_daily_revenue/.staging/`.
`CURRENT` still names the good run, so a reader who follows `CURRENT` never
sees the bad data. The last line of the block restores the good data.

### Write a consumer policy

A consumer lists the contract fingerprints and producer keys it trusts in a
policy file. `write_policy` writes one from the contract and the public key:

```python
from verielt import write_policy

write_policy("mart_daily_revenue", Path("contract.yaml"), key.public_path, Path("policy.yaml"))
print(Path("policy.yaml").read_text())
```

You see:

```yaml
apiVersion: verielt/v1
kind: ConsumerTrustPolicy
product_name: mart_daily_revenue
approved_contract_sha256:
- 032e2de1d2554e7936e2117300aaa3dbd068e48b5a8f2a76d778405505bfca06
trusted_keys:
- key_id: 5caa6fff57a9339cbb5eec4d52ca5e94b6fb46cf4fdc76cbd9592e9495de54e1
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

Your `key_id` differs. The policy approves the contract's current fingerprint
and requires every invariant that the contract lists. The tool that checks a
dataset against a policy is one of the consumer tools that are not built yet.

### Clean up

`.gitignore` covers every file the walkthrough made except `policy.yaml`. To
start over, delete them all:

```sh
rm -rf data keys published .hypothesis __pycache__ policy.yaml
```

## How a run works

`run_pipeline` takes these steps in order and stops at the first failure:

1. It loads the contract and the private key. A bad contract raises
   `ContractError`, and a bad key file raises `KeyFileError`.
2. It runs the static checks. If one fails, it returns `blocked_static`.
3. It runs the fuzzer, unless you pass `run_fuzzer=False`. If the fuzzer finds
   a counterexample, the run returns `blocked_fuzz`. If every database the
   fuzzer generates breaks an assumption, the fuzzer raises `ContractError`.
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
| A key the consumer trusts signed the evidence. | Yes. The consumer checks the Ed25519 signature against a key in its own policy. |
| The producer built the output under a contract the consumer approved. | Yes. The policy lists the contract fingerprints the consumer accepts. |
| The listed checks ran and passed. | Only for a consumer who re-runs the pipeline on the same inputs. For anyone else, it is the producer's signed claim. |
| The SQL is correct for every input. | No. The fuzzer searched a fixed number of small databases. |
| The numbers match business intent. | Only for the intent that the contract states as invariants. |
| A business owner approved the invariants. | No. The policy records which contract the consumer accepted, not who reviewed it. |
| The inputs were complete and correct. | No. The evidence shows which inputs the run used and that they met the contract's assumptions. |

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
| `SEM002_UNIT_MISMATCH` | An expression combines values in different units, or an output column's unit differs from the contract's. An amount times a `converts` rate is in the rate's `to` unit when the two come from the same row, or when a join or filter that holds on the product's rows makes their unit columns equal, in the same scope or in a CTE that keeps both columns. |
| `SEM003_UNSAFE_JOIN_FANOUT` | A join can repeat rows, and the query then applies `SUM`, `AVG` or a non-distinct `COUNT` to them. It allows `SUM` or `AVG` of an unrepeated additive measure times one `non_additive` column from a table whose grain the join covers, such as `SUM(oi.quantity * p.unit_price)`. |
| `SEM004_CROSS_JOIN` | The query has a cross join, or a join with no equality between its two sides. |
| `SEM005_OUTPUT_SCHEMA_MISMATCH` | The output column names differ from `output.columns`. |
| `SEM006_UNKNOWN_INPUT` | The query reads a table that is neither an input nor one of its own CTEs. |
| `SEM007_MIXED_UNIT_AGG` | `SUM` or `AVG` runs over values whose unit changes from row to row, and the query does not group by the unit column. |

A test such as `currency = 'USD'` fixes the unit of `currency` to `USD` where it holds. verielt reads it in a `WHERE` term, in the `WHEN` of a `CASE WHEN`, which fixes only its own `THEN` value, in the first argument of `IF`, which fixes only the true branch, and in an aggregate's `FILTER (WHERE ...)`, which fixes only that aggregate. It does not read `!=`, `NOT`, an `IN` list or a simple `CASE currency WHEN 'USD' ...`. A test in a `WHEN`, an `IF` or a `FILTER` counts only where the value it guards then has one unit that verielt reads in full. Where it does not, verielt reads that value as if the test were not there. That happens when the branches' units clash, or when a branch is neither a constant nor `NULL` and verielt cannot tell its unit, such as `ROUND(gross_amount, 2)` in the `ELSE`. So `CASE WHEN currency = 'USD' THEN gross_amount ELSE ROUND(gross_amount, 2) END` still varies by `currency`.

## Python API

The package exports these functions:

| Function | Does |
| --- | --- |
| `load_contract(path, sql_override=None)` | Loads and validates a contract and returns a `LoadedContract`. `sql_override` replaces `transformation.sql_path`. |
| `check_sql(contract, sql)` | Runs the static rules. Pass `loaded.spec` as `contract`. |
| `fuzz(contract, sql, num_cases=50, seed=42)` | Runs the fuzzer. Pass a `LoadedContract` as `contract`. |
| `generate_keypair(out_dir)` | Writes `producer.key` and `producer.pub` and returns the key ID and both paths. |
| `run_pipeline(contract_path, publish_dir, private_key_path, *, sql_path=None, run_fuzzer=True, fuzz_cases=50, seed=42)` | Runs the steps in [How a run works](#how-a-run-works) and returns a `RunResult`. |
| `write_policy(product, contract_path, public_key_path, out_path)` | Writes a consumer policy. |
| `load_policy(path)` | Loads and validates a consumer policy. It fails if a key ID does not match its public key file. |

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

## Policy reference

The consumer tools, which are not built yet, read the policy file. Its
`requirements` fields say what a consumer demands of a run.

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
