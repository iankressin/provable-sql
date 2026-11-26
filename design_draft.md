# verielt v1: Checked, Signed and Traceable SQL Data Products

*   **Author:** iankressin
*   **Status:** Draft
*   **Date:** 2026-11-25

--------------------------------------------------------------------------------

## Overview

`verielt` is a command-line tool and Python library for teams that build
important tables (revenue, billing, payouts) with SQL. It does four things for
one SQL transformation described by a YAML contract:

1.  **Check before running.** It parses the SQL and rejects known bug classes:
    summing a rate, adding USD to EUR, summing amounts in mixed currencies,
    joins that repeat rows, output columns that don't match the contract. It
    then runs the SQL on many small generated databases, looking for inputs
    that break the contract's rules, and reports the smallest such input it
    finds.
2.  **Run, audit, then publish.** It runs the SQL in DuckDB over local Parquet
    files, checks the contract's assumptions about the inputs and its rules
    about the output on the real data, records which source rows fed each
    output row, and publishes the output only if every check passed.
3.  **Sign what happened.** It writes an evidence file holding the input and
    output fingerprints, the SQL and contract fingerprints and every check
    result, signed with the producer's Ed25519 key.
4.  **Let consumers check.** A downstream job verifies the evidence against its
    own trusted keys, approved contracts and required checks before it reads
    the data. A consumer who has the inputs can re-run the pipeline and confirm
    the result. An engineer can trace an output row to its source rows. A
    non-technical reader gets a one-page HTML summary.

v1 runs on one machine with no services: DuckDB, Parquet files and the CLI. It
accepts DuckDB SQL only.

### What the evidence proves, and what it does not

| Claim | Does v1 prove it? | Basis |
| --- | --- | --- |
| The output file is the file the producer published. | Yes | The output's fingerprint is in the signed evidence. Any edit changes it. |
| The holder of a key the consumer trusts signed the evidence. | Yes | The Ed25519 signature is checked against a key from the consumer's own policy. |
| The output was built under a contract the consumer accepted. | Yes | The consumer's policy lists the contract fingerprints it accepts. |
| The listed checks ran and passed. | Only for a consumer who has the inputs and runs `verielt replay`. For everyone else, no: the producer says so and signs it. | Replay re-runs the SQL and checks on the same inputs and compares fingerprints. Without the inputs, the consumer trusts the producer's machine. |
| The SQL is correct for every possible input. | No | The fuzzer searched a fixed number of small generated databases. A pass means it found no counterexample. |
| The numbers match business intent. | Only the intent written as invariants in the contract. | A rule nobody wrote is a rule nobody checks. |
| A business owner approved the invariants. | No | The policy records which contract the consumer accepted, not who reviewed it. |
| The inputs were complete and correct. | No | Input fingerprints show which inputs were used. Input checks show they met the contract's declared assumptions, not that they were right. |

"Proof-carrying" fits the first three rows, and the fourth for consumers who
replay. For the rest, the evidence is a signed claim: the producer cannot deny
making it and nobody can alter it after signing, but nobody else checked it.

## The Problem

Engineers write SQL that is wrong in ways that look right. The common case: a
query joins orders to refunds, and an order with two refunds now appears twice,
so its amount is counted twice. Revenue goes up. Column types are right, no
value is null and the final row count looks normal, so schema tests pass. The
table ships, and someone makes a decision on a wrong number.

Current tools catch structural problems well and these logic problems poorly
(`docs/sota.md`, Part 1):

1.  **Tests share the author's blind spots.** The engineer who misread the join
    usually writes the test too, so the test encodes the same mistake.
2.  **Tests check examples, not all inputs.** A unit test checks the few rows
    someone thought of. SQL's NULL handling and duplicate rows hide bugs in
    cases nobody listed.
3.  **Pipelines report on themselves, unsigned.** Lineage records such as
    OpenLineage are written by the pipeline about itself and carry no
    signature. An outside reader cannot tell whether someone changed them.
4.  **Trust doesn't travel with the data.** A downstream team gets a table and,
    at best, a green badge in a catalog. To learn how a number was made they
    must reverse-engineer the SQL.

The people who pay for this (`docs/users.md`):

*   **Data engineers** debug wrong numbers by hand, writing one-off queries to
    find which source rows rolled up into a bad cell.
*   **Downstream teams, ML jobs and AI agents** read tables with no way to
    refuse bad or edited data before it reaches a model or a report.
*   **Finance and other business owners** are asked to approve SQL they cannot
    read.
*   **Outside recipients** (clients, auditors) receive a file and an assurance.

v1 deals with weak spots 1 and 2 through rules the engineer did not write
(semantic checks) and inputs the engineer did not pick (fuzzing). It deals
with weak spot 4 through signed evidence and row-level tracing. It deals with
weak spot 3 in part: the evidence is signed, and consumers who have the inputs
can replay the run, but for everyone else the pipeline still writes the
evidence about itself.

## Goals

1.  **Catch the target bug classes before any real data is read.**
    `verielt check` reports each of these as a rule violation and exits 1:
    *   SEM001: SUM over a column marked non-additive or semi-additive, or AVG
        over a non-additive column.
    *   SEM002: `+`, `-`, `COALESCE` or `CASE` branches mixing two different
        units, or an output column whose unit differs from the contract.
    *   SEM003: a join that repeats rows whose values are then summed, averaged
        or counted.
    *   SEM004: a cross join.
    *   SEM005: output columns that differ from the contract.
    *   SEM007: SUM or AVG over an amount whose currency varies by row, without
        grouping by, filtering on or converting the currency.

    On the corrected SQL for each rule it exits 0.
2.  **Find a small counterexample for SQL that breaks an invariant.** For the
    reference fan-out bug (orders joined to refunds before summing), the fuzzer
    fails in under 2 seconds and returns a counterexample of at most 4 rows.
    For the fixed SQL it passes all 50 generated cases with seed 42. Shrinking
    stops after a fixed number of SQL runs (500 to start), so every machine
    returns the same witness, even if a slow one takes longer than 2 seconds.
3.  **Never publish data that failed a check.** If the static check, the
    fuzzer, any input check (declared grain, non-null columns, relationships,
    per-row checks, multi-input assumptions) or any runtime invariant fails, or
    any check crashes, the live version of the product stays as it was.
4.  **Let a consumer reject bad data using only the data file, the evidence
    file and their own policy.** `verielt verify` exits 1 when the output
    changed after signing, the signing key is not in the consumer's policy, the
    product or contract is not the one the policy accepts, a required invariant
    is missing or failed, required provenance is missing, or the evidence is
    older than the policy allows. It never trusts the public key embedded in
    the evidence.
5.  **Let a consumer with the inputs reproduce a run.** `verielt replay`
    reports the run as reproduced when the input, SQL and contract fingerprints
    match the evidence and re-running gives the signed output fingerprint, on
    the same DuckDB version. A match only within a float tolerance passes when
    the consumer asks for it with `--accept-tolerance`.
6.  **Trace any output row of a supported query to its exact source rows.** For
    queries built from select, filter, join, group-by and CTEs, `verielt trace`
    returns the source row IDs per input table, and summing the source rows
    reproduces the published value.
7.  **Give non-technical readers a one-page summary.** `verielt report` writes
    one HTML file, with no external links or scripts, that lists each invariant
    in plain words with its left side, right side, difference and tolerance,
    and says plainly that the page is a summary, not proof.
8.  **Same result on every machine.** With the same inputs, SQL, contract,
    seed and DuckDB version, two runs produce the same input and output
    fingerprints and the same check results. The full test suite runs in under
    15 seconds with no network access.
9.  **Leave room for formal methods without breaking the API.** Two interfaces
    defined in v1 let a later version plug in an equivalence checker
    (VeriEQL-style) or a proof system (ZK-SQL).

## Non-Goals

*   **SQL other than DuckDB SQL.** v1 does not translate Snowflake, BigQuery or
    Postgres SQL and does not read dbt projects. *Cost of this choice:*
    `docs/users.md` expects most teams to start with `verielt check` in CI on
    warehouse or dbt SQL. v1 does not serve that path. It serves teams whose
    pipelines already run on DuckDB and Parquet.
*   **Running in a warehouse or lakehouse.** No Snowflake, BigQuery, Databricks,
    Iceberg, lakeFS or Nessie. Write-audit-publish uses local directories.
*   **Proving a run to consumers who lack the inputs.** No zero-knowledge proofs
    and no trusted hardware. Replay needs the inputs; without them the evidence
    is a signed claim.
*   **Proving SQL correct for all inputs.** No SMT solvers or equivalence
    provers. The fuzzer searches; it does not prove.
*   **Checking intent nobody wrote down.** If the contract does not state a
    rule, v1 does not check it.
*   **Recording who reviewed a contract.** The policy pins the contract
    fingerprints a consumer accepts. It does not record a reviewer or carry a
    second signature.
*   **Checking inputs against outside systems of record.** v1 does not reconcile
    raw inputs with a payment gateway or ledger. Bad inputs that meet the
    declared assumptions produce bad, signed outputs.
*   **Pipelines of many models.** One contract covers one SQL transformation.
    v1 does not link evidence across models, so a consumer of model C cannot
    check models A and B through C's evidence.
*   **Non-SQL steps.** No Python UDFs, external API calls or LLM steps inside a
    transformation.
*   **Verifiers in other languages.** The evidence is signed over Python's JSON
    encoding. v1's verifier is Python.
*   **Managed keys.** Keys are local PEM files. No KMS, Sigstore, key rotation or
    revocation.
*   **Currency conversion through a join.** v1 recognises a conversion only when
    the amount and the rate come from the same input row. Converting through a
    joined FX table needs `allow_mixed_units: true`.
*   **Clickable tracing in the HTML card.** The card is static. An engineer runs
    `verielt trace` for the stakeholder.
*   **Generating contracts from data.** No `init --from-parquet` or
    `--from-dbt`. An input or output can import its columns from an existing
    ODCS file; everything else is written by hand.
*   **Row-level tracing for every query shape.** Recursive CTEs, set
    operations, `PIVOT`, window functions and subqueries outside `FROM` fall
    back to table-level provenance, and the evidence says so.
*   **Managing published history.** v1 keeps every published run and never
    deletes old ones. Two runs of the same product at once are not guarded:
    the last to publish becomes live.
*   **Data larger than one machine can handle.** v1 sets no performance target
    beyond the example dataset and the test suite.

## Open Questions

None open. Q1–Q15 were settled while drafting; see "Decisions" at the end of
the Technical Plan. One fact must be measured early, not decided: the shrink
cap that gets the fan-out witness to 4 rows (Q14). The first fuzzer test sets
it.

## Critical User Journeys (CUJs)

### CUJ 1: An engineer catches a join bug before merging

*   **Given**: A contract for `mart_daily_revenue` that declares refunds belong
    to orders (many to one), and SQL that joins `orders` to `refunds` on
    `order_id` before summing `gross_amount`.
*   **When**: The engineer runs `verielt check contract.yaml` locally or in CI.
*   **Then**: The command exits 1, reports SEM003 naming the join, and prints a
    counterexample of at most 4 rows (for example, one order and two refunds)
    with both sides of the broken invariant, showing the order counted twice.
    No real input data is read.

### CUJ 2: An engineer catches a unit or rate bug

*   **Given**: SQL that computes `SUM(fx_rate)`, adds a USD column to an EUR
    column, or sums `gross_amount` (whose currency is set per row by
    `currency`) without converting it.
*   **When**: The engineer runs `verielt check contract.yaml`.
*   **Then**: The command exits 1 with SEM001, SEM002 or SEM007, a message, and
    the SQL fragment at fault.

### CUJ 3: An engineer publishes a checked dataset

*   **Given**: The fixed SQL (refunds summed per order before the join, amounts
    converted to USD) and a key pair from `verielt init-keys`.
*   **When**: The engineer runs
    `verielt run contract.yaml --publish-dir ./published --key ./keys/producer.key`.
*   **Then**: A new folder `./published/mart_daily_revenue/runs/<run_id>/`
    holds the data, provenance and evidence files; `CURRENT` now names that
    run; the command exits 0. If any check fails, the command exits 1,
    `CURRENT` and earlier runs are unchanged, and the failed run's files stay
    under `./published/mart_daily_revenue/.staging/<run_id>/` for debugging.

### CUJ 4: A downstream job refuses bad data

*   **Given**: A consumer (an ML pipeline, an AI agent or an outside client)
    with a `policy.yaml` naming the product, the contract fingerprints it
    accepts, the producer's public key and the required invariants.
*   **When**: The job runs
    `verielt verify ./published/mart_daily_revenue --policy policy.yaml` before
    reading the data.
*   **Then**: Exit 0 on the untouched publish. Exit 1 with a named reason when
    one row was edited (`OUTPUT_DIGEST_MISMATCH`), an unknown key signed the
    evidence (`UNTRUSTED_KEY`), a different product was delivered
    (`WRONG_PRODUCT`), the contract changed (`CONTRACT_NOT_APPROVED`), a
    required invariant is absent (`MISSING_REQUIRED_INVARIANT`), or the
    evidence is older than `max_age_hours` (`EVIDENCE_TOO_OLD`).

### CUJ 5: An engineer explains a number

*   **Given**: A published dataset with tuple-level provenance, and the raw
    input files.
*   **When**: Someone asks why revenue for 2026-10-01 differs from the payment
    processor's figure, and the engineer runs
    `verielt trace ./published mart_daily_revenue --where "order_date=2026-10-01"`.
*   **Then**: The output lists the exact `order_id`s and `refund_id`s behind
    that row, with the raw rows, and their sums equal the published
    `gross_revenue` and `total_refunds`.

### CUJ 6: A finance lead reads the summary

*   **Given**: An engineer ran `verielt report` and posted `card.html` with a
    monthly release.
*   **When**: The finance lead opens it in a browser with no network.
*   **Then**: They see each invariant in plain words with both sides, the
    difference and the tolerance; the input row counts; the static and fuzz
    results; the signing key ID; the time the engineer verified the data; and
    a line saying the page is a summary of signed evidence, with the
    `verielt verify` command that checks it.

### CUJ 7: A consumer with the inputs re-checks the producer

*   **Given**: An internal consumer with read access to the same input Parquet
    files, a copy of the contract and SQL, and a policy that trusts the
    producer.
*   **When**: They run
    `verielt replay contract.yaml --evidence ./published/mart_daily_revenue/runs/<run_id>/mart_daily_revenue.evidence.json --policy policy.yaml`.
*   **Then**: Exit 0 with "reproduced" when the input, SQL and contract
    fingerprints match and the re-run output fingerprint equals the signed one.
    Exit 1 with "not reproduced" and the first difference otherwise, including
    the largest relative float difference. If that difference is all that
    separates the runs (say, a replay on Linux of a macOS run), the consumer
    can rerun with `--accept-tolerance 1e-9` and get exit 0 with "reproduced
    within tolerance". A different DuckDB version is reported as
    "inconclusive" and exits 1.

## Technical Plan (Architecture)

### Shape of the system

verielt is one Python package with four layers that match the four steps in
the Overview. Each layer is a module with plain function entry points; the CLI
is a thin wrapper over them. All state lives in files: the contract, the SQL,
the input Parquet files, a key pair, the publish folder and the consumer's
policy. DuckDB runs inside the Python process, and each command opens its own
in-memory database.

```text
 PRODUCER
 contract.yaml (+ optional ODCS files) + model.sql
        │
        ▼
 ┌─ Layer 1  contracts/ ───────────────────────────────────────────┐
 │ load YAML, import ODCS columns, validate, resolve paths,        │
 │ compute the contract fingerprint                                │
 └───────────────────────────────┬─────────────────────────────────┘
                                 ▼
 ┌─ Layer 2  verielt check ────────────────────────────────────────┐
 │ static_analysis/  SEM000–SEM007 on the SQL syntax tree          │
 │ verification/     Hypothesis builds small databases that obey   │
 │                   the contract; run SQL; evaluate invariants;   │
 │                   shrink the first failure to a witness         │
 └───────────────────────────────┬─────────────────────────────────┘
                                 │ both pass
                                 ▼
 ┌─ Layer 3  verielt run  (write, audit, publish) ─────────────────┐
 │ .staging/<run_id>/                                              │
 │  read each input once → fingerprint → register in DuckDB        │
 │  input checks: grain, non-null, relationships, per-row checks   │
 │  run SQL → output.parquet → fingerprint by reading it back      │
 │  invariants on the real output                                  │
 │  instrumented SQL → provenance.parquet → fingerprint            │
 │  build and sign evidence.json                                   │
 │ rename .staging/<run_id> → runs/<run_id>; swap CURRENT          │
 └───────────────────────────────┬─────────────────────────────────┘
                                 │ data + provenance + evidence
 CONSUMER                        ▼
 ┌─ Layer 4  consumer/ ────────────────────────────────────────────┐
 │ verify   data + evidence + policy               → exit 0 / 1    │
 │ replay   contract + SQL + inputs + evidence     → reproduced?   │
 │ trace    output row → source row IDs → raw rows                 │
 │ report   data + evidence + policy               → card.html     │
 └─────────────────────────────────────────────────────────────────┘
```

### Rules every layer follows

*   **Fail closed.** A rule that crashes, a query that errors, a file that
    can't be read, a non-finite number or a fingerprint that can't be computed
    is a failed check, reported with the error text. No layer turns an error
    into a pass or a skip.
*   **One fingerprint path.** Producer and consumer fingerprint a table the same
    way: read the Parquet file with pyarrow, then hash. The producer never
    hashes an in-memory DuckDB result.
*   **Determinism.** Every DuckDB connection that runs the transformation, an
    invariant, an input check or the provenance query sets `threads = 1`,
    because DOUBLE sums added in a different order across threads can differ
    in the last bits and change the output fingerprint. The fuzzer gets
    `random.Random(seed)` (default 42). Provenance ID lists are sorted.
    Anything that reads the clock takes an optional `now` argument.
*   **Consumer keys only.** The verifier checks signatures with keys loaded from
    the consumer's policy. The key embedded in the evidence is for display.
*   **Contract SQL runs locked down.** Transformation, invariant, check and
    assumption SQL comes from the contract author, and `replay` runs it on the
    consumer's machine. DuckDB SQL can read and write local files and load
    extensions over the network. Every connection therefore loads its inputs
    first, then sets `enable_external_access = false`, turns off extension
    auto-install and auto-load, and sets `lock_configuration = true` before
    any contract SQL runs. Results leave DuckDB as Arrow tables, and pyarrow
    writes the Parquet files.

### Layer 1: Contract (`contracts/`)

**Format.** verielt keeps its own contract format (`apiVersion: verielt/v1`,
`kind: DataProductContract`) and drops the "Extended ODCS" name. An input or
the output may import its columns from an ODCS v3 file. The example below
shows every field v1 adds to `first-draft.md`'s contract; unchanged parts are
elided.

```yaml
apiVersion: "verielt/v1"
kind: "DataProductContract"
metadata: { name: mart_daily_revenue, version: "1.1.0", owner: finance-data-team }

inputs:
  orders:
    path: ./data/raw/orders.parquet
    grain: [order_id]
    columns:
      order_id:     { type: VARCHAR, nullable: false }
      order_date:   { type: DATE,    nullable: false }
      currency:     { type: VARCHAR, nullable: false }
      gross_amount: { type: DOUBLE,  nullable: false, additivity: additive,
                      unit_column: currency }                 # unit varies by row
      fx_rate:      { type: DOUBLE,  nullable: false, additivity: non_additive,
                      converts: { unit_column: currency, to: USD } }
    checks:                                                   # per-row assumptions
      - { id: gross_non_negative, sql: "gross_amount >= 0" }
      - { id: fx_positive,        sql: "fx_rate > 0" }

  refunds:
    path: ./data/raw/refunds.parquet
    odcs: { path: ./odcs/refunds.yaml, schema: refunds }      # names and types from ODCS
    columns:
      refund_amount: { unit: USD, additivity: additive }      # semantics only
    relationships:
      - columns: [order_id]
        references: { input: orders, columns: [order_id] }
        cardinality: many_to_one                              # or one_to_one
    checks:
      - { id: refund_positive, sql: "refund_amount > 0" }

assumptions:                                                  # span inputs
  - id: refunds_within_order
    description: "An order's refunds never exceed its amount in USD."
    sql: "<query returning the number of orders whose refunds exceed them>"

transformation:
  dialect: duckdb
  sql_path: ./models/mart_daily_revenue.sql
  allow_fanout: false
  allow_mixed_units: false

output:      # as in first-draft.md; may also use odcs:
invariants:  # as in first-draft.md; row_preservation gains input: and relation: eq|le|ge
```

**Models.** Pydantic v2: `DataProductContract`, `TableSpec` (`path`, `grain`,
`columns`, `odcs`, `relationships`, `checks`), `ColumnSpec` (`type`,
`nullable`, `unit`, `unit_column`, `additivity`, `converts`),
`RelationshipSpec`, `RowCheckSpec`, `AssumptionSpec` (`id`, `description`,
`sql` returning a count of violating rows), `InvariantSpec` (union on `type`:
`conservation`, `assertion`, `row_preservation`, `reference_equivalence`) and
`ConsumerTrustPolicy`. All relative paths resolve against the contract file's
folder.

**ODCS import.** `odcs.path` names an ODCS v3 file and `odcs.schema` names one
entry of its `schema[]` list (optional when there is only one). From each
ODCS property verielt takes `name`, the type (`physicalType`, or `logicalType`
mapped as string→VARCHAR, integer→BIGINT, number→DOUBLE, boolean→BOOLEAN,
date→DATE, timestamp→TIMESTAMP), `required` (as `nullable: false`) and
`primaryKey` (as the grain, when the verielt file gives none). The verielt
entry for an imported column may add only `unit`, `unit_column`, `additivity`
and `converts`. Load fails if it sets a type, nullability or grain that
differs from the ODCS file, names a column the ODCS file lacks, or the ODCS
file uses a logical type outside that map. verielt does not read ODCS
`customProperties` or `quality` rules in v1, so the semantics live in one
place.

**Load-time validation.** Load fails on: a grain column missing from
`columns`; a missing `sql_path`, `reference_sql_path` or ODCS file; an unknown
invariant type or additivity value; an ID used twice across invariants,
checks and assumptions; an input
name that is not a plain SQL identifier (inputs become DuckDB table names);
`unit` and `unit_column` both set, or `unit_column` naming a column outside the
same table; a relationship whose referenced columns are not exactly the
referenced input's grain, or whose types differ; relationships that form a
cycle.

**Contract fingerprint.** SHA-256 over canonical JSON of the fully resolved
contract (ODCS columns merged in). Each referenced file is replaced by its path
as written plus the SHA-256 of its content, so editing a reference SQL file or
an imported ODCS file changes the fingerprint. Two things are left out: input
data paths (where the data lives is not part of the agreement) and the
transformation SQL (it has its own fingerprint, so fixing the SQL does not
force every consumer to re-approve the contract). This is the value consumers
pin in their policy.

### Layer 2a: Static checks (`static_analysis/`)

**Parsing and the SQL fingerprints.** SQLGlot parses the SQL with
`read="duckdb"`. The evidence records two fingerprints: SHA-256 of the raw
file bytes, and SHA-256 of the SQL that SQLGlot regenerates on one line after
dropping comments and normalising identifier case. The second ignores
whitespace, comments and keyword case; it does not try to detect equal queries
written differently. Aliases are not renamed, because the outer query's
aliases are output column names.

**Units and additivity.** The checker walks the query scope by scope (CTEs and
subqueries first) and gives every expression a unit and an additivity. A unit
is one of: fixed (`USD`), varying by row (`gross_amount` in the currency named
by the same row's `currency`), or unknown (fits anything).

| Expression | Unit | Additivity |
| --- | --- | --- |
| column reference | from the contract, or from the inner scope | same |
| literal | unknown | unknown |
| `a + b`, `a - b` | the shared unit; SEM002 if they differ | additive only if both are |
| `a * k`, `a / k` with `k` a literal | unknown | that of `a` |
| `a * r` where `r` is a `converts` column from the same row whose `unit_column` matches `a`'s | fixed: the `to` unit | that of `a` |
| other `a * b` | unknown | unknown |
| `a / b` with `b` a column | unknown | non-additive |
| `SUM(x)` | that of `x` | additive |
| `AVG(x)` | that of `x` | non-additive |
| `MIN(x)`, `MAX(x)` | that of `x` | unknown |
| `COUNT(...)` | unknown | additive |
| `COALESCE`, `CASE` | the shared unit of the branches; SEM002 if they differ | additive only if every branch is |
| `CAST(x AS ...)` | that of `x` | that of `x` |
| anything else | unknown | unknown |

A column whose unit varies by `currency` becomes fixed inside a scope whose
`WHERE` has `currency = '<literal>'` as a top-level `AND` term. Two varying
units are equal only when they vary by the same column of the same table
alias.

**Rules.** Each finding is a
`SemanticViolation(rule_id, severity, message, sql_snippet)`.
`StaticCheckResult.passed` is false if any ERROR exists.

| Rule | Severity | Fires when |
| --- | --- | --- |
| `SEM000_CHECKER_ERROR` | ERROR | SQLGlot cannot parse the SQL, or a rule raises an exception. |
| `SEM001_NON_ADDITIVE_AGG` | ERROR | `SUM` over a non-additive or semi-additive expression; `AVG` over a non-additive one. |
| `SEM002_UNIT_MISMATCH` | ERROR | Per the table above, or an output column's known unit differs from the contract's. |
| `SEM003_UNSAFE_JOIN_FANOUT` | ERROR | See below. Off when `allow_fanout: true`. |
| `SEM004_CROSS_JOIN` | ERROR | `CROSS JOIN`, a join without `ON`/`USING`, or a comma join whose `WHERE` has no equality between the two sides. |
| `SEM005_OUTPUT_SCHEMA_MISMATCH` | ERROR | The outer `SELECT`'s column names differ from `output.columns` (compared as sets). Types are checked at runtime, where DuckDB knows them. |
| `SEM006_UNKNOWN_INPUT` | ERROR | The query reads a table that is neither a contract input nor one of its own CTEs. |
| `SEM007_MIXED_UNIT_AGG` | ERROR | `SUM` or `AVG` over an expression whose unit varies by row, unless the same scope groups by that unit column. Off when `allow_mixed_units: true`. |

**SEM003, narrowed.** For each join the checker works out the grain of each
side: a contract input's declared grain; for a CTE or subquery with
`GROUP BY k`, the columns `k`; for `SELECT DISTINCT`, all its columns;
otherwise unknown. If side B's equality join keys do not cover B's grain, or
B's grain is unknown, each row of side A can appear more than once. SEM003
fires only if the query then applies something that repetition inflates:
`SUM`, `AVG` or non-distinct `COUNT` over a column of A, or `COUNT(*)`. `MIN`,
`MAX` and `COUNT(DISTINCT ...)` are safe. When no aggregation follows, the
runtime output-grain check catches the repeated rows. Under `first-draft.md`'s
wording, joining orders to refunds and summing only `refund_amount` would fire;
under this rule it does not, because each refund still appears once.

### Layer 2b: Invariants and fuzzer (`verification/`)

**Invariant evaluation (`invariants.py`).** Inputs are DuckDB tables named
after their contract keys; the output is `__output__`.

*   `conservation`: run `lhs` and `rhs`; each must return one row with one
    numeric column. Pass if |lhs − rhs| ≤ tolerance. NULL or a non-finite value
    on either side fails.
*   `assertion`: run `sql`; pass if the single value equals `expected`.
*   `row_preservation`: compare `COUNT(*)` of `__output__` with `COUNT(*)` of
    the named `input` using `relation` (`eq`, `le` or `ge`).
*   `reference_equivalence`: run the reference SQL into `__ref_output__`, then
    full-outer-join it with `__output__` on the output grain. Pass if every
    grain key appears on both sides and every other cell matches: floats within
    `tolerance`, everything else exactly. Joining on grain instead of sorting
    rows stops float noise from misaligning rows.
*   Always run, on any output: the output grain is unique; `nullable: false`
    output columns hold no NULL; output column types match the contract.

Each result records `id`, `description`, `passed`, the left side, right side,
difference and tolerance where they apply, and the error text if a query
failed.

**Input checks (`invariants.py`, used by `run` and `replay`).** On the real
inputs, before the transformation runs:

*   Each input's grain is unique.
*   `nullable: false` columns hold no NULL.
*   Every relationship holds: each child key exists in the referenced input,
    and for `one_to_one` each child key appears once.
*   Every per-row check holds:
    `SELECT COUNT(*) FROM <input> WHERE (<sql>) IS NOT TRUE` returns 0, so a
    check that evaluates to NULL counts as broken.
*   Every multi-input assumption holds: its query, which counts violating rows
    across inputs, returns 0.

SEM003 and row-level provenance both rely on the declared grain, so a run on
inputs that break it must stop.

**Fuzzer (`fuzzer.py`).** Built on Hypothesis's `find(strategy, condition,
settings=..., random=random.Random(seed))`, which returns the smallest example
for which `condition` is true, or raises `NoSuchExample`.

1.  **Strategy.** A composite strategy builds one database per example,
    inputs in relationship order (referenced inputs first). Each input is a
    list of 0–15 rows, unique on its grain. Columns draw from their declared
    type, with NULL allowed only where `nullable: true`. Child key columns draw
    from the keys of the rows already built for the referenced input; if it is
    empty, the child is empty too. `one_to_one` child keys are unique. To make
    rows collide on purpose, DATE columns draw from three dates, `unit_column`
    columns from three currency codes, and numeric columns often from 0.0,
    −0.01, 1e-9 and 1e12.
2.  **Condition.** Load the example into one DuckDB connection reused for the
    whole fuzz run (tables replaced each time). Delete rows that break a
    per-row check, then delete child rows whose parent was removed. If any
    multi-input assumption fails, discard the case: the condition returns
    false and the discard count goes up. A shrunk case that breaks an
    assumption is discarded the same way, so a witness always satisfies the
    contract's assumptions. Otherwise run the SQL and every invariant plus the
    always-run output checks. The condition is true if anything fails,
    including a SQL error on generated data.
    **Shrink cap.** Once a failure has been found, each later call counts as a
    shrink run. After `max_shrink_runs` (default 500, tuned in the first fuzzer
    test) the condition returns false without running anything, so `find`
    keeps the smallest failing case found so far. The cap counts runs, not
    seconds, so every machine returns the same witness.
3.  **Forced cases.** Before calling `find`, evaluate the condition on two
    fixed databases: every input empty, and each input empty in turn with the
    others holding one row. These are tried first, since Hypothesis may not
    produce them within 50 examples.
4.  **Settings.** `max_examples = fuzz_cases` (default 50), `database = None`,
    `deadline = None`, `phases = [generate, shrink]`, and the `too_slow`,
    `data_too_large` and `large_base_example` health checks suppressed.
5.  **Result.** `NoSuchExample` means the fuzz check passed. Otherwise the
    `CounterexampleWitness` holds the rows per input after per-row deletions,
    the output those rows produce, and every failing check with its values.
    The evidence records the Hypothesis version, seed, examples run, cases
    discarded, the shrink cap and the shrink runs used.

Hypothesis shrinks by deleting rows and simplifying values, so a witness
usually reads as one order of 0.0 or 1.0 with two refunds, not random
amounts. If shrinking is slow, the step cap above decides what gives way
(Q14).

### Layer 3a: Row-level provenance (`runtime/provenance.py`)

**Source row IDs.** Each input gets `_src_rid`: the grain value cast to
VARCHAR for a one-column grain, or `to_json([...])` of the grain values for a
multi-column grain. Plain concatenation would let `("a|b","c")` and
`("a","b|c")` collide. The input grain check makes the IDs unique.

**A second, instrumented query.** The published output comes from the user's
SQL unchanged. Provenance comes from a rewritten copy, run separately, so
instrumentation cannot alter published numbers. The runner then checks that
the set of grain keys in the provenance result equals the set in the output;
if not, the run fails.

**Rewrite rules.** The rewriter walks the query scope by scope and adds, for
each input `t` the scope can see, a column `_prov_t` of type `VARCHAR[]`:

*   Scan of input `t`: `_prov_t = [t._src_rid]`.
*   Join: keep both sides' `_prov_*` columns. The missing side of an unmatched
    outer-join row gives NULL, read as an empty list.
*   `WHERE`, `HAVING`, projection, `ORDER BY`, `LIMIT`: carry `_prov_*`
    through.
*   `GROUP BY` or `SELECT DISTINCT`:
    `_prov_t = list_sort(list_distinct(flatten(list(_prov_t))))`.
*   The same input read twice (self-join): the two lists merge into one
    `_prov_t`.

In the fixed showcase SQL, the refunds CTE groups refunds by `order_id` and
carries each order's refund IDs as a list. The outer query joins that to orders
and groups by `order_date`, merging the lists. The sidecar row for a date then
holds every order ID and refund ID behind it.

**Fallback.** Recursive CTEs, set operations (`UNION`, `INTERSECT`, `EXCEPT`),
`PIVOT` and `UNPIVOT`, window functions, subqueries outside `FROM`
(`IN (SELECT ...)`, scalar subqueries) and `LATERAL` give
`mode = "table_level_fallback"` with a `fallback_reason` naming the construct.
The sidecar then lists only the input tables. The run continues; a policy with
`require_tuple_provenance: true` will reject the output.

**Sidecar.** A Parquet file with the output grain columns plus one
`_prov_<input>` column per input, fingerprinted like any other table.

### Layer 3b: Fingerprints and signing (`runtime/hashing.py`, `runtime/attestation.py`)

**Table fingerprint.** `compute_table_digest(path) -> (row_count, sha256_hex)`
reads the Parquet file with pyarrow and:

1.  Sorts columns by name and builds a schema header from `name:type` pairs.
    Types are folded where the reader, not the data, decides them: `string`,
    `large_string` and `string_view` become `string`; binary variants become
    `binary`; dictionary-encoded columns become their value type; lists become
    `list<inner>`. Integer width, decimal precision and scale, and timestamp
    unit and zone stay as they are.
2.  Encodes each cell as a tag byte (`0x00` NULL, `0x01` value), then for
    values an 8-byte big-endian length and the bytes: integers and decimals as
    decimal text; floats as IEEE-754 big-endian bytes, with `-0.0` written as
    `0.0` and every NaN as one fixed NaN; strings as UTF-8; dates and
    timestamps as ISO-8601 text, with zoned timestamps converted to UTC;
    booleans as `true` or `false`; lists as an element count followed by each
    element encoded the same way. The length prefix stops `("ab","c")` and
    `("a","bc")` from producing the same bytes. It replaces
    `first-draft.md`'s `\x00NULL\x00` marker, which a string value could
    contain.
3.  Hashes each row's bytes with SHA-256, sorts the row hashes, and returns
    SHA-256 of the schema header followed by the sorted row hashes. Duplicate
    rows stay in the list, so the fingerprint counts them.

**Keys.** `generate_keypair(out_dir)` writes `producer.key` (PKCS#8 PEM,
unencrypted in v1) and `producer.pub` (SubjectPublicKeyInfo PEM). `key_id` is
SHA-256 of the raw 32-byte public key, not of the PEM text, so a copied key
file with different line endings keeps its ID.

**Evidence envelope.** One JSON object, `{schema_version, payload, signature}`,
as in `first-draft.md`. The signature covers
`json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")`.
Every setting is fixed so the bytes depend only on the payload. A non-finite
number never reaches the payload: the check that produced it fails and records
NULL with an error message. `payload` keeps `first-draft.md`'s fields and adds:

*   `artifacts.contract_sha256`: the contract fingerprint defined in Layer 1.
*   `input_checks`: one result per grain, non-null, relationship, per-row
    check and multi-input assumption.
*   `fuzz_checks`: `engine: "hypothesis"`, `engine_version`, `seed`,
    `examples_run`, `discarded`, `max_shrink_runs`, `shrink_runs`.
*   `provenance.fallback_reason` when the mode is `table_level_fallback`.
*   `execution_env`: `verielt_version`, `duckdb_version`, `sqlglot_version`,
    `python_version`, `threads: 1`, and, when the SQL file sits in a git work
    tree, `git_commit` and `git_dirty`. `git_dirty` is true if the SQL file,
    the contract or any file the contract references has uncommitted changes.
    Both are information only, since `sql_raw_sha256` already fixes the SQL:
    they help a reader find the SQL in history, and `verify` does not check
    them.
*   `proofs: []`, reserved for a later `ProofBackend`.

`verify_bundle_signature(bundle, public_key) -> bool` takes the key as an
argument; it never reads `signature.public_key_pem` from the bundle.

### Layer 3c: Write-audit-publish runner (`runtime/wap_runner.py`)

**Layout.**

```text
<publish_dir>/<product>/
  CURRENT                              # one line: the live run_id
  runs/<run_id>/
    <product>.parquet
    <product>.provenance.parquet
    <product>.evidence.json
  .staging/<run_id>/                   # runs in progress, and failed runs
```

**`run_pipeline(contract_path, publish_dir, private_key_path, run_fuzzer=True,
fuzz_cases=50, now=None) -> RunResult`.**

1.  Load the contract and SQL; run the static checks. Stop on failure;
    nothing is written.
2.  If `run_fuzzer`, run the fuzzer. Stop on a counterexample; nothing is
    written.
3.  Create `.staging/<run_id>/`. Read each input once with pyarrow,
    fingerprint it, and register the same Arrow table in DuckDB, so the data
    hashed is the data queried.
4.  Run the input checks. Run the SQL into `__output__`, write
    `<product>.parquet` to staging, and fingerprint it by reading it back.
5.  Run every invariant on the real data. Run the provenance query, write the
    sidecar, and fingerprint it.
6.  If anything failed, write an unsigned `failed_evidence.json` to staging
    and return `AuditFailedResult`. `CURRENT` and `runs/` are not touched.
7.  Otherwise sign `<product>.evidence.json` into staging, rename
    `.staging/<run_id>/` to `runs/<run_id>/` (one atomic directory rename on
    the same filesystem), write the run ID to `CURRENT.tmp`, flush it to
    disk, and `os.replace` it onto `CURRENT`.

A reader resolves `CURRENT` once and then reads only inside that run folder,
and published run folders never change, so a reader never sees a mix of runs.
Rolling back means pointing `CURRENT` at an earlier run ID.

### Layer 4: Consumer tools (`consumer/`)

**Policy.** `first-draft.md`'s policy plus two required fields:

```yaml
apiVersion: verielt/v1
kind: ConsumerTrustPolicy
product_name: mart_daily_revenue          # new: which product this policy is for
approved_contract_sha256: ["<hex>", ...]  # new: contract fingerprints accepted
trusted_keys:
  - { key_id: "<hex>", public_key_path: ./keys/producer.pub }
requirements: { ... }                     # as in first-draft.md, minus require_valid_signature
```

`require_valid_signature` is gone. The signature is always checked, and a
policy that still sets the field fails to load, since `false` would let
unsigned evidence through.

Loading fails if a `key_id` does not match the key file it names, or if
`approved_contract_sha256` is empty. The list allows several entries so a
consumer can accept the old and new contract while a change rolls out.
`product_name` closes a gap in `first-draft.md`. There, a policy accepted
anything the producer's key signed, so a signed `mart_daily_cost` file with the
same columns, delivered as `mart_daily_revenue`, would pass, because its
fingerprint matches its own evidence.

**`verify_dataset(target, policy_path, evidence_path=None, now=None) -> VerificationReport`.**
`target` is a product folder (resolved through `CURRENT`) or a data file, in
which case `evidence_path` is required. The verifier runs every check, reports
every failure rather than stopping at the first, and sets `verified` only if
none fail.

| Check | Reason code on failure |
| --- | --- |
| Evidence parses and has the expected structure | `MALFORMED_EVIDENCE` |
| `signature.key_id` matches a key loaded from the policy | `UNTRUSTED_KEY` |
| Signature is valid under that policy key | `SIGNATURE_INVALID` |
| `payload.product.name` equals `product_name` | `WRONG_PRODUCT` |
| `artifacts.contract_sha256` is in `approved_contract_sha256` | `CONTRACT_NOT_APPROVED` |
| Recomputed output fingerprint equals the signed one | `OUTPUT_DIGEST_MISMATCH` |
| Provenance sidecar fingerprint matches, when the sidecar is present or required | `PROVENANCE_DIGEST_MISMATCH` |
| Static checks passed (if required) | `STATIC_CHECKS_FAILED` |
| Fuzz checks passed (if required) | `FUZZ_CHECKS_FAILED` |
| All input checks passed | `INPUT_CHECK_FAILED` |
| All invariants passed (if required) | `INVARIANT_FAILED` |
| Each required invariant ID is present and passed | `MISSING_REQUIRED_INVARIANT` or `INVARIANT_FAILED` |
| Provenance mode is `tuple_level` (if required) | `PROVENANCE_NOT_TUPLE_LEVEL` |
| Evidence is at most `max_age_hours` old and no more than 5 minutes in the future | `EVIDENCE_TOO_OLD` or `EVIDENCE_FROM_FUTURE` |

**`replay(contract_path, evidence_path, policy_path, input_overrides=None, sql_path=None, run_fuzzer=False, accept_tolerance=None) -> ReplayReport`.**

1.  Verify the evidence signature, product and contract approval exactly as
    `verify` does.
2.  Load the contract; its fingerprint must equal the evidence's. The SQL's raw
    fingerprint must equal the evidence's.
3.  Read the inputs (paths from the contract, or `--input name=path`
    overrides). Each input fingerprint must equal the evidence's.
4.  Re-run the static checks, the input checks, the SQL, the invariants and the
    provenance query exactly as `run` does, but write nothing to any publish
    folder. With `--fuzz`, re-run the fuzzer with the recorded seed.
5.  Compare the output and provenance fingerprints and each check result with
    the evidence.

When the output fingerprints differ, replay joins the re-run output with the
published one on grain and computes the largest relative difference over
float cells, checking that every other cell is equal. The outcome is one of:

*   `reproduced`: fingerprints and check results match exactly.
*   `reproduced_within_tolerance`: only when `accept_tolerance` is set, the
    non-float cells are equal and the largest relative float difference is at
    most `accept_tolerance`.
*   `not_reproduced`: anything else, naming the first difference and, when
    the outputs differ only in floats, the largest relative difference, so the
    consumer can see whether opting in would help.
*   `inconclusive`: the DuckDB or Hypothesis version differs from the
    evidence. The comparison still runs and is shown.

Exit 0 for `reproduced` and `reproduced_within_tolerance`, 1 otherwise. Without
`--accept-tolerance`, only an exact match passes. The report also shows the
recorded git commit and dirty flag, if any, so the consumer can find the SQL in
history.

**`trace_output_row(published_dir, product_name, grain_filter, raw_input_paths=None, run_id=None) -> TraceResult`.**
Resolves `CURRENT` unless `run_id` is given, finds the output row matching
`grain_filter`, and reads its `_prov_*` lists from the sidecar. With raw input
paths, it returns the matching raw rows (at most 100 per input by default,
plus the total count). Before showing raw rows it fingerprints each raw file
and compares the result with the evidence. On a mismatch it still shows the
rows, marked as coming from a file that changed after the run.

**`render_card(target, policy_path, out_path, evidence_path=None, now=None)`.**
Runs `verify_dataset` on the same target and writes one HTML file with inline
CSS and no scripts. It shows: the verification result and the time it ran;
each invariant's description, left side, right side, difference and
tolerance; input row counts and fingerprints; input check, static check and
fuzz summaries; the signing key ID; the SHA-256 of the evidence file; the git
commit and dirty flag, when recorded; and the `verielt verify` command that
re-checks the data. A fixed line states that the
page is a summary of signed evidence and is not proof on its own, since anyone
can edit an HTML file. `report` therefore takes the data as well as the
evidence; `first-draft.md`'s `report` took only the evidence and could not
check the data's fingerprint.

### CLI (`cli.py`)

| Command | Does | Exit |
| --- | --- | --- |
| `verielt init-keys --out DIR` | Writes a key pair; prints the key ID. | 0, or 1 if the files exist |
| `verielt init-policy --product NAME --contract CONTRACT --key PUB --out FILE` | Writes a policy that trusts the key and pins the contract's current fingerprint, with `first-draft.md`'s default requirements. | 0 written, 1 error |
| `verielt check CONTRACT [--sql FILE] [--fuzz-cases N] [--seed S]` | Static checks, then the fuzzer; prints violations and the witness tables with `rich`. | 0 pass, 1 fail |
| `verielt run CONTRACT --publish-dir DIR --key KEY [--sql FILE] [--no-fuzz]` | Full write-audit-publish; prints the run folder or the failure. | 0 published, 1 blocked |
| `verielt verify TARGET [--evidence FILE] --policy POLICY` | Consumer check; prints each check and reason code. | 0 verified, 1 rejected |
| `verielt replay CONTRACT --evidence FILE --policy POLICY [--sql FILE] [--input NAME=PATH ...] [--fuzz] [--accept-tolerance REL]` | Re-runs the pipeline and compares with the evidence. | 0 reproduced, 1 otherwise |
| `verielt trace DIR PRODUCT --where "col=value" [--raw NAME=PATH ...] [--run ID]` | Source row IDs and raw rows for one output row. | 0 found, 1 not found |
| `verielt report TARGET [--evidence FILE] --policy POLICY --out FILE` | Writes the HTML card. | 0 written, 1 error |

Typer's own exit code 2 marks command-line usage errors in every command.
`--sql` checks or runs a different SQL file against the same contract, which
is how CI checks a changed model and how the example's buggy queries share one
contract. The evidence records the SQL actually used.

### Interfaces for later versions (`verification/protocols.py`)

*   `FormalVerifier` (Protocol): `name: str`;
    `check(contract, sql) -> FormalResult`, where `FormalResult` has `status`
    (`proved`, `refuted` or `unknown`), an optional counterexample shaped like
    the fuzzer's witness, and backend details.
*   `ProofBackend` (Protocol): `name: str`;
    `prove(contract, sql, inputs, output) -> ProofArtifact`;
    `verify(artifact, evidence) -> bool`. Artifacts go in the evidence's
    `proofs` list.

v1 ships no implementation of either.

### Decisions

Made by the author:

*   **Q1 – Contract format:** own verielt format; inputs and output may import
    columns from an ODCS v3 file.
*   **Q2 – Consumer re-check:** add `verielt replay`.
*   **Q4 – Invariant approval:** the policy pins accepted contract
    fingerprints.
*   **Q5 – Evidence envelope:** one JSON object, signed over Python's canonical
    JSON encoding with every setting fixed.
*   **Q7 – Fuzzer input knowledge:** the contract declares relationships and
    per-row checks. The fuzzer obeys them and `run` checks them on real inputs.
*   **Q9 – Publishing:** versioned run folders plus a `CURRENT` pointer swapped
    by atomic rename.
*   **Q10 – Units set by another column:** `unit_column`, `converts` and
    SEM007.
*   **Q12 – Fuzzer engine:** Hypothesis, through `find`.
*   **Q13 – Cross-table value rules:** multi-input `assumptions`, checked on
    real inputs and obeyed by the fuzzer by discarding cases.
*   **Q14 – Slow shrinking:** cap the number of shrink runs, not the time.
*   **Q15 – Replay tolerance:** exact match only, unless the consumer passes
    `--accept-tolerance`.
*   **Git commit (from reconciling with `docs/sota.md`):** recorded as optional
    `git_commit` and `git_dirty` in `execution_env`, for information only.

Taken in drafting because, given the Goals, each had only one defensible
answer. Object at review if any is wrong:

*   **Q3:** the card states that it is a summary, not proof, and `report`
    verifies the data too.
*   **Q6:** one fingerprint path through the Parquet file, folded type names,
    tagged and length-prefixed cells.
*   **Q8:** provenance lists are carried through every scope and merged at each
    `GROUP BY`, in a separate instrumented query.
*   **Q11:** SEM003 fires only when repeated rows feed `SUM`, `AVG` or
    `COUNT`.
*   `threads = 1` for every DuckDB query that feeds a fingerprint or a check.
    Cost: slower on large data, which v1 does not target.
*   Input grain, non-null, relationship and per-row checks run on the real
    data before the transformation.
*   The policy requires `product_name`.
*   `key_id` is computed from the raw public key bytes.
*   `reference_equivalence` compares by joining on grain.
*   New rules `SEM000` (checker error) and `SEM006` (unknown input).
*   Contract SQL runs with DuckDB's external access off and its configuration
    locked.
*   `require_valid_signature` removed from the policy.
*   `--sql` on `check`, `run` and `replay`, and a new `init-policy` command,
    which consumers need now that a policy pins a contract fingerprint.

## Alternatives Considered

Sources: `docs/sota.md` Parts 1–2 (approaches in industry and research),
`docs/first-draft.md` §4 (guardrails), and the decisions made while drafting
this document. No source gave reasons for rejecting data diffing, trusted
execution environments or SmokedDuck. Those three reasons were inferred during
drafting and confirmed by the author at review.

### Approaches to the whole problem

#### Build on existing data-quality tools

Post-run assertions (dbt tests, SQLMesh audits, Great Expectations, Soda,
Pandera) and SQL unit tests with mocked inputs (dbt, SQLMesh).

*   **Pros**: Mature and widely used; run inside the warehouse; no new contract
    format to learn.
*   **Cons**: The engineer who wrote the SQL usually writes the tests too.
    Tests check rows someone picked by hand. Results are unsigned. Nothing links
    an output cell to its source rows (`docs/sota.md`, "Why Current Industry
    SOTA Fails").
*   **Reason for Rejection**: Not adopted as the base, for the four weak spots
    in `docs/sota.md` Part 1. v1 does not replace these tools. Its runtime
    invariants are post-run assertions, and teams can keep both. What v1 adds
    is rules the engineer did not write, generated inputs, signed evidence and
    row-level tracing.

#### Data diffing between versions

Datafold and SQLMesh's table diff compare a branch's output with production's.

*   **Pros**: Shows row by row what a change affects; needs no written rules.
*   **Cons**: Compares against the previous output, which may already be wrong.
    It says what changed, not whether the result is right, and it needs a
    previous version to exist.
*   **Reason for Rejection**: Rejected by author: v1 targets wrong logic in new
    and old SQL alike, and a diff against old
    output cannot detect logic that was always wrong.

#### Lakehouse write-audit-publish (Iceberg branches, lakeFS, Nessie)

*   **Pros**: Zero-copy branches, atomic merge of many files, history and
    rollback built in; standard in larger stacks.
*   **Cons**: Needs a catalog or server, and ties v1 to one table format.
*   **Reason for Rejection**: Rejected by author (`docs/first-draft.md` §4,
    guardrail 1): no external services in v1. Versioned run folders with a
    `CURRENT` pointer give readers the same guarantee on a local filesystem.

#### Translating warehouse SQL, or reading dbt projects

*   **Pros**: Serves the largest group in `docs/users.md`: teams that would
    start with `verielt check` in CI on Snowflake, BigQuery or dbt SQL.
*   **Cons**: SQL translated to DuckDB can behave differently from the
    warehouse (integer division, NULL ordering, date functions), so a fuzz pass
    or a counterexample may not hold there. Reading dbt projects ties v1 to
    dbt's manifest format, which changes between releases.
*   **Reason for Rejection**: Rejected by author: v1 accepts DuckDB SQL only.
    The cost is recorded in Non-Goals.

#### Formal equivalence checking (VeriEQL, QED, SQLSolver)

*   **Pros**: Proves properties over all inputs up to a size bound, not just
    sampled ones. VeriEQL returns concrete counterexamples, as the fuzzer does.
*   **Cons**: Adds an SMT solver dependency. Each tool covers a limited subset
    of SQL. It needs a reference query to compare against.
*   **Reason for Rejection**: Rejected by author for v1
    (`docs/first-draft.md` §4, guardrail 3). The `FormalVerifier` interface lets
    a later version add one.

#### Zero-knowledge SQL proofs (Proof of SQL, PoneglyphDB, Veritas Gateway)

*   **Pros**: A consumer can check that the output came from the committed
    inputs without seeing them. This is the gap `replay` cannot close for
    outside recipients.
*   **Cons**: Specialised proving systems, heavy compute and a narrow SQL
    subset. Like any proof of execution, it proves only that the SQL ran as
    written, even when the SQL is wrong (`docs/sota.md` §2.3).
*   **Reason for Rejection**: Rejected by author for v1
    (`docs/first-draft.md` §4, guardrail 2: no custom cryptography or ZK
    circuits). The `ProofBackend` interface and the evidence's `proofs` list
    reserve a place for it.

#### Trusted execution environments (VeriDB-style enclaves)

*   **Pros**: Near-native speed; a hardware attestation shows which code ran.
*   **Cons**: Needs specific hardware and the vendor's attestation service, and
    moves trust to the chip maker.
*   **Reason for Rejection**: Rejected by author: it breaks guardrail 1 (no external infrastructure) and the goal of running
    on one ordinary machine.

#### Provenance from an instrumented DuckDB (SmokedDuck)

*   **Pros**: Captures row-level provenance inside DuckDB's operators at close
    to normal speed, for more query shapes than a SQL rewrite can follow.
*   **Cons**: A research system, not part of release DuckDB, which the fixed
    stack names (`duckdb >= 1.1`).
*   **Reason for Rejection**: Rejected by author: the fixed tech stack. The SQL rewrite runs on stock DuckDB and falls back
    to table level where it cannot follow the query.

### Options rejected in the Technical Plan decisions

#### Contract format (Q1; chosen: own format with ODCS import)

*   **Own format, no ODCS import.**
    *   **Pros**: One file per pipeline and one validator.
    *   **Cons**: Teams that already keep ODCS files declare every column twice.
    *   **Reason for Rejection**: Rejected by author in favour of allowing
        ODCS import.
*   **ODCS v3 per dataset plus a pipeline file.**
    *   **Pros**: Reuses existing ODCS files and validators.
    *   **Cons**: Several files per pipeline; verielt must validate untyped
        `customProperties` itself; invariants that span tables don't fit
        ODCS's per-dataset `quality` rules; verielt must follow ODCS spec
        changes.
    *   **Reason for Rejection**: Rejected by author.

#### Fuzzer input knowledge (Q7; chosen: declared relationships and per-row checks)

*   **Infer joins from the SQL.**
    *   **Pros**: Nothing new to write.
    *   **Cons**: Learns relationships from the code under test, so a join on
        the wrong column looks normal. Cannot express value rules, so data no
        real system produces trips invariants.
    *   **Reason for Rejection**: Rejected by author.
*   **Small shared value pools.**
    *   **Pros**: Simplest; needs no declarations and no SQL reading.
    *   **Cons**: Random key matches may not produce the one-to-many shape
        within 50 cases; same impossible-data failures as inferring joins.
    *   **Reason for Rejection**: Rejected by author.

#### Units set by another column (Q10; chosen: `unit_column`, `converts`, SEM007)

*   **Fixed units only.**
    *   **Pros**: No new rule or contract field.
    *   **Cons**: Mixed-currency sums pass unless someone writes an invariant
        for them.
    *   **Reason for Rejection**: Rejected by author.

#### Approval of invariants (Q4; chosen: policy pins contract fingerprints)

*   **Approver signatures (`verielt approve`).**
    *   **Pros**: Records who approved the contract.
    *   **Cons**: Approvers need keys and a CLI. `docs/users.md` says
        stakeholders never run one, so an engineer would likely hold the
        approver key.
    *   **Reason for Rejection**: Rejected by author.
*   **Nothing in v1.**
    *   **Pros**: Smallest build.
    *   **Cons**: Invariants stay exposed to the SQL author's blind spots.
    *   **Reason for Rejection**: Rejected by author.

#### Evidence envelope (Q5; chosen: one JSON object signed over Python's canonical encoding)

*   **JSON with the payload stored as signed base64 bytes.**
    *   **Pros**: No re-encoding before verifying; any language can verify.
    *   **Cons**: The payload can't be read without decoding it.
    *   **Reason for Rejection**: Rejected by author.
*   **DSSE envelope holding an in-toto Statement.**
    *   **Pros**: Readable by in-toto and Sigstore tools; a path to keyless
        signing (`docs/users.md`, friction point 5).
    *   **Cons**: Two specs to follow; verielt's fingerprints cover rows, not
        file bytes, so generic tools cannot recompute the subject digest.
    *   **Reason for Rejection**: Rejected by author. The resulting limit, a
        Python-only verifier, is recorded in Non-Goals.

#### Publishing (Q9; chosen: versioned run folders and a `CURRENT` pointer)

*   **Fixed file names, evidence moved last.**
    *   **Pros**: Simplest; keeps `docs/first-draft.md`'s paths.
    *   **Cons**: A reader that skips `verify` can read files from two runs;
        the previous version is lost.
    *   **Reason for Rejection**: Rejected by author.
*   **Evidence inside the Parquet footer.**
    *   **Pros**: Data and evidence publish in one rename.
    *   **Cons**: Tools that rewrite Parquet can drop footer metadata; reading
        the evidence needs a Parquet reader.
    *   **Reason for Rejection**: Rejected by author.

#### Consumer re-check (Q2; chosen: `verielt replay`)

*   **No replay in v1.**
    *   **Pros**: Smaller build.
    *   **Cons**: Every consumer must trust the producer's machine.
    *   **Reason for Rejection**: Rejected by author.

#### Fuzzer engine (Q12; chosen: Hypothesis)

*   **Custom seeded generator.**
    *   **Pros**: Full control, no test-framework assumptions, an explicit
        order of cases.
    *   **Cons**: Shrinks only by deleting rows, so the values left in a
        witness look random.
    *   **Reason for Rejection**: Rejected by author.

#### Cross-table value rules (Q13; chosen: multi-input assumptions)

*   **Per-invariant fuzz opt-out (`fuzz: false`).**
    *   **Pros**: Cheap; the invariant still runs on real data.
    *   **Cons**: The opted-out invariant loses all generated-input coverage,
        and teams may opt out to silence a real bug.
    *   **Reason for Rejection**: Rejected by author.
*   **Accept the gap.**
    *   **Pros**: No new field.
    *   **Cons**: Teams that hit impossible counterexamples will likely turn
        the fuzzer off and lose fan-out detection with it.
    *   **Reason for Rejection**: Rejected by author.

#### Slow shrinking (Q14; chosen: cap shrink runs)

*   **Cap shrinking time.**
    *   **Pros**: The 2-second goal always holds.
    *   **Cons**: The witness depends on machine speed, which breaks Goal 8 and
        makes the 4-row test flaky on slow runners.
    *   **Reason for Rejection**: Rejected by author.
*   **Relax the time goal to 10 seconds.**
    *   **Pros**: Witnesses always fully shrunk.
    *   **Cons**: Slower `check` on every failing PR; tighter 15-second test
        budget.
    *   **Reason for Rejection**: Rejected by author.

#### Replay tolerance (Q15; chosen: exact only, with opt-in tolerance)

*   **Within tolerance passes by default.**
    *   **Pros**: Cross-platform replay works without flags.
    *   **Cons**: A script reading only the exit code cannot tell an exact
        match from a near one.
    *   **Reason for Rejection**: Rejected by author.

#### Git commit in the evidence (reconciliation; chosen: optional, information only)

*   **Leave git out.**
    *   **Pros**: No git calls; `sql_raw_sha256` already identifies the SQL
        exactly.
    *   **Cons**: To find the SQL, a reader has to search history for a file
        with that hash.
    *   **Reason for Rejection**: Rejected by author.

### Parts of `docs/first-draft.md` replaced while drafting

| `first-draft.md` said | This design does | Why |
| --- | --- | --- |
| The producer hashes the DuckDB result as an Arrow table. | Producer and consumer both hash the Parquet file through one function. | Arrow type names can differ between the two paths, so untouched data could fail verification. |
| NULL is written as `\x00NULL\x00`; fields are joined without framing. | Each cell is tagged and length-prefixed. | A string can contain the marker, and unframed fields let different rows produce the same bytes. |
| `key_id` is SHA-256 of the PEM text. | `key_id` is SHA-256 of the raw key bytes. | Changing line endings alters PEM text but not the key. |
| SEM003 fires on any join whose keys miss the joined table's grain. | SEM003 fires only when repeated rows feed `SUM`, `AVG` or `COUNT`. | The broad rule flags valid SQL, and false alarms push users to set `allow_fanout: true`, which turns the rule off. |
| Provenance columns are added to the query that produces the output. | Provenance comes from a separate instrumented query. | Instrumentation cannot change published numbers. |
| `reference_equivalence` compares sorted rows. | It joins on the output grain. | Float noise can change sort order and misalign rows. |
| The policy accepts anything the trusted key signed. | The policy also pins `product_name` and approved contract fingerprints. | A signed file from another product, or one built under a weakened contract, would otherwise pass. |
| `report` reads only the evidence. | `report` also verifies the data file. | The card cannot say the data is verified without fingerprinting it. |
| Three files are moved into `publish_dir` "atomically". | One run-folder rename, then an atomic `CURRENT` swap. | Three moves are three steps; a reader could see files from two runs. |
| The policy has `require_valid_signature`. | The field is removed; the signature is always checked. | Setting it to `false` would accept unsigned evidence. |
| Contract SQL runs with DuckDB's defaults. | External access off and configuration locked before contract SQL runs. | `replay` runs the producer's SQL on the consumer's machine, and DuckDB SQL can read files and load extensions. |
| The card template sits at the repository root (`templates/`). | It sits inside the package (`src/verielt/templates/`). | A template outside the package is missing after `pip install`. |

--------------------------------------------------------------------------------

## Non-Functional Requirements

*   **Security.**
    *   `init-keys` writes the private key with file mode 0600 and never prints
        it. v1 keys are not encrypted, so anyone who can read the key file can
        sign as the producer. `.gitignore` excludes `keys/` and `*.key`.
    *   Contract SQL runs with DuckDB's external access off and its
        configuration locked (see "Rules every layer follows"). A contract can
        still make a run slow or fail, so review contracts as code.
    *   The verifier never uses the key inside the evidence, reports every
        failed check, and has no setting that turns the signature check off.
*   **Performance.** The fuzzer finds and shrinks the showcase fan-out bug in
    under 2 seconds on a developer laptop. The full test suite runs in under 15
    seconds. Every query runs on one thread. There is no target for data larger
    than the example set.
*   **Compatibility and rollout.** v1 is new, so nothing needs migrating.
    Contracts and policies carry `apiVersion: verielt/v1`, and evidence carries
    `schema_version: verielt-evidence/v1`. v1 rejects any other value, so a
    later version can change a format without old tools misreading new files.
    The evidence records the verielt, DuckDB, sqlglot, Hypothesis and Python
    versions that produced it.

--------------------------------------------------------------------------------

### Additional Resources

*   `docs/first-draft.md`: the original build plan this design revises.
*   `docs/users.md`: personas, adoption order and expected friction.
*   `docs/sota.md`: the industry tools and research the alternatives come
    from.
*   Open Data Contract Standard v3 (Bitol project): the format that `odcs:`
    imports read.
*   Hypothesis documentation for `find` and `settings`.
*   DuckDB documentation for `enable_external_access`, `lock_configuration`
    and the list functions `flatten`, `list_distinct` and `list_sort`.

### Future Improvements

*   **Warehouse SQL and dbt.** Translate Snowflake and BigQuery SQL for the
    fuzzer and read dbt manifests. This is the CI path `docs/users.md` expects
    most teams to start with.
*   **Evidence other tools can read.** DSSE and in-toto envelopes, and keyless
    signing through Sigstore, so tools in other languages can verify and teams
    stop managing key files.
*   **Evidence across models.** Link each model's evidence to its inputs'
    evidence, so a consumer of the last model can check the whole chain.
*   **Approver signatures.** Record who approved a contract, once business
    owners have a way to sign that does not need a CLI.
*   **Clickable tracing in the card**, and contract scaffolding from Parquet or
    dbt.
*   **Currency conversion through joined FX tables** in SEM007.
*   **Formal and proof back ends** behind `FormalVerifier` and
    `ProofBackend`.
*   **Run history:** pruning old runs and locking concurrent publishes.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

All paths are relative to the repository root (currently `provable-sql/`).
Nothing exists yet; every file below is created.

### Build order

Each work package ends with its tests passing.

| Package | Files | Depends on | Done when |
| --- | --- | --- | --- |
| WP-0 Scaffold and contracts | `pyproject.toml`, `uv.lock`, `.gitignore`, `__init__.py`, `__main__.py`, `results.py`, `evidence.py`, `contracts/*`, `verification/protocols.py`, `runtime/engine.py` | none | `test_contracts.py` passes |
| WP-1 Static checks | `static_analysis/*` | WP-0 | `test_semantic_checker.py` passes |
| WP-2 Checks and fuzzer | `verification/input_checks.py`, `invariants.py`, `strategies.py`, `fuzzer.py` | WP-0 | `test_input_checks_invariants.py` and `test_fuzzer.py` pass; shrink cap set |
| WP-3 Fingerprints, keys, layout | `runtime/hashing.py`, `attestation.py`, `layout.py` | WP-0 | `test_hashing_attestation.py` passes |
| WP-4 Provenance | `runtime/provenance.py` | WP-0, WP-1 | `test_provenance.py` passes |
| WP-5 Runner | `runtime/wap_runner.py` | WP-1 to WP-4 | `test_wap_runner.py` passes |
| WP-6 Consumer tools | `consumer/*`, `templates/verification_card.html.j2` | WP-3, WP-5 | `test_consumer_verifier.py`, `test_replay.py`, `test_trace_report.py` pass |
| WP-7 CLI, example, docs | `cli.py`, `examples/ecommerce_revenue/*`, `README.md`, `tests/conftest.py`, `test_e2e_scenarios.py` | all | the whole Verification Plan passes |

WP-1, WP-2 and WP-3 can run in parallel after WP-0. In WP-2, write the fan-out
fuzzer test first. It measures whether the default shrink cap of 500 gets the
witness to 4 rows (Q14) and fixes the default before anything depends on it.
`conftest.py` and `make_data.py` are needed from WP-2 on; create them early
and extend them in WP-7.

### Target Files to Create/Modify

#### 1. `./pyproject.toml` (Create)

*   **Type / Scope**: Build configuration.
*   **Proposed Changes**: Package `verielt` 0.1.0, `requires-python >= 3.12`,
    built with hatchling from `src/`, with `src/verielt/templates/*.j2`
    included as package data. Runtime dependencies: `duckdb>=1.1`,
    `sqlglot>=25.0`, `pydantic>=2.8`, `pyyaml>=6.0`, `pyarrow>=17.0`,
    `cryptography>=43.0`, `hypothesis>=6.100`, `typer>=0.12`, `rich>=13.0`,
    `jinja2>=3.1`. Hypothesis is a runtime dependency, not a dev one, because
    `check` and `run` use it. Dev group: `pytest`, `ruff`, `mypy`,
    `types-PyYAML`. Console script `verielt = verielt.cli:app`. Tool settings:
    ruff (line length 100; rule sets E, F, I, B, UP); mypy `strict = true`
    with `ignore_missing_imports` only for `pyarrow.*`; pytest
    `testpaths = ["tests"]` and a `perf` marker.

#### 2. `./uv.lock` (Create, generated)

*   **Type / Scope**: Dependency lock file, produced by `uv lock`.
*   **Proposed Changes**: Pins exact versions. The evidence records library
    versions and replay compares them, so tests and runs must use pinned
    versions to stay repeatable across machines.

#### 3. `./.gitignore` (Create)

*   **Type / Scope**: Repository configuration.
*   **Proposed Changes**: Ignores `.venv/`, `__pycache__/`, `.pytest_cache/`,
    `.mypy_cache/`, `.ruff_cache/`, `.hypothesis/`, `keys/`, `*.key`,
    `published/`, `examples/*/data/` and `card.html`, so private keys and
    generated data stay out of version control.

#### 4. `./README.md` (Create)

*   **Type / Scope**: User documentation.
*   **Proposed Changes**: What verielt does; installing with `uv sync`; the
    example walkthrough (make data, check the buggy and fixed SQL, `init-keys`,
    `run`, `init-policy`, `verify`, `trace`, `report`, `replay`); the "what
    the evidence proves" table from this design; a field reference for
    contracts and policies; a link to this design.

#### 5. `./src/verielt/__init__.py` (Create)

*   **Type / Scope**: Python package root.
*   **Proposed Changes**: `__version__ = "0.1.0"` and the public API:
    `load_contract`, `load_policy`, `check_sql`, `fuzz`, `run_pipeline`,
    `verify_dataset`, `replay`, `trace_output_row`, `render_card`,
    `generate_keypair`.

#### 6. `./src/verielt/__main__.py` (Create)

*   **Type / Scope**: Module entry point.
*   **Proposed Changes**: Runs the Typer app so `python -m verielt` works.

#### 7. `./src/verielt/results.py` (Create)

*   **Type / Scope**: Shared result models.
*   **Proposed Changes**: Pydantic models used by several layers, kept apart so
    layers do not import each other: `Severity` (`ERROR`, `WARNING`);
    `SemanticViolation(rule_id, severity, message, sql_snippet)`;
    `StaticCheckResult(passed, violations)`;
    `CheckResult(id, kind, description, passed, lhs, rhs, delta, tolerance, observed, expected, error)`,
    where `kind` is one of `input_grain`, `input_not_null`, `relationship`,
    `row_check`, `assumption`, `output_grain`, `output_not_null`,
    `output_types`, `conservation`, `assertion`, `row_preservation`,
    `reference_equivalence`;
    `CounterexampleWitness(inputs: dict[str, list[dict]], output: list[dict], failures: list[CheckResult])`;
    `FuzzResult(passed, engine, engine_version, seed, examples_run, discarded, max_shrink_runs, shrink_runs, witness)`.

#### 8. `./src/verielt/evidence.py` (Create)

*   **Type / Scope**: Evidence file models.
*   **Proposed Changes**: `EvidenceBundle(schema_version, payload, signature)`;
    `EvidencePayload` with every field from `docs/first-draft.md` §2.2 plus
    the additions in Layer 3b;
    `SignatureBlock(algorithm, key_id, public_key_pem, signature_b64)`.
    `canonical_payload_bytes(payload) -> bytes` holds the one `json.dumps`
    call with fixed settings; the signer and the verifier both call it.
    `load_evidence(path) -> EvidenceBundle` raises `MalformedEvidence` on any
    parse or schema error, including an unknown `schema_version`.

#### 9. `./src/verielt/contracts/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `load_contract`, `load_policy` and the
    models.

#### 10. `./src/verielt/contracts/models.py` (Create)

*   **Type / Scope**: Contract and policy models.
*   **Proposed Changes**: `DataProductContract`, `TableSpec`, `ColumnSpec`,
    `ConvertsSpec`, `OdcsRef`, `RelationshipSpec`, `RowCheckSpec`,
    `AssumptionSpec`, `TransformationSpec`, the `InvariantSpec` union,
    `ConsumerTrustPolicy`, `TrustedKey`, `Requirements`. Every model forbids
    unknown fields, so typos and `require_valid_signature` fail at load.
    Field validators cover single-field rules: additivity values, `unit` versus
    `unit_column`, identifier names, `apiVersion` and `kind`. Rules that span
    tables run in `loader.py` after ODCS columns are merged.

#### 11. `./src/verielt/contracts/odcs.py` (Create)

*   **Type / Scope**: ODCS import.
*   **Proposed Changes**:
    `load_odcs_table(path, schema_name) -> ImportedTable(columns: dict[str, ColumnSpec], grain: list[str])`.
    Reads an ODCS v3 YAML file (`apiVersion` starting with `v3.`,
    `kind: DataContract`), selects the `schema[]` entry, and maps each property
    by the rules in Layer 1. Raises `ContractError` naming the file and
    property for an unknown logical type, a missing schema name when several
    exist, or a file that is not ODCS v3.

#### 12. `./src/verielt/contracts/loader.py` (Create)

*   **Type / Scope**: Contract and policy loading.
*   **Proposed Changes**:
    `load_contract(path, sql_override=None) -> LoadedContract(spec, base_dir, sql_path, sql_text, reference_sql: dict[str, str], fingerprint)`.
    Reads YAML, resolves paths, merges ODCS imports (conflicts are errors),
    runs the cross-table load rules from Layer 1, reads the SQL files and
    computes the fingerprint.
    `load_policy(path) -> LoadedPolicy(spec, keys: dict[str, Ed25519PublicKey])`
    loads each public key, recomputes its `key_id` and fails on a mismatch.
    Failures raise `ContractError` or `PolicyError` with the file path and the
    field path in the message.

#### 13. `./src/verielt/contracts/fingerprint.py` (Create)

*   **Type / Scope**: Contract fingerprint.
*   **Proposed Changes**: `contract_fingerprint(spec, base_dir) -> str` as
    defined in Layer 1: canonical JSON (the evidence's settings) of the
    resolved contract, with input data paths and the transformation SQL
    removed and each referenced file replaced by `{path, sha256}`.

#### 14. `./src/verielt/static_analysis/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `check_sql`.

#### 15. `./src/verielt/static_analysis/lineage.py` (Create)

*   **Type / Scope**: SQL parsing helpers.
*   **Proposed Changes**: `parse(sql) -> exp.Expression` (its parse error
    becomes SEM000 in the checker);
    `sql_fingerprints(sql_text) -> tuple[str, str]` (raw and canonical);
    `referenced_tables(tree) -> set[str]`, excluding CTE names; and scope
    helpers on top of `sqlglot.optimizer.scope` that list each scope's
    sources, projections, joins, `GROUP BY` and `WHERE` terms. The checker and
    the provenance rewriter both use them.

#### 16. `./src/verielt/static_analysis/units.py` (Create)

*   **Type / Scope**: Unit and additivity inference.
*   **Proposed Changes**: `Unit` is `Fixed(name)`, `Varies(alias, column)` or
    `Unknown`; `Additivity` is additive, semi-additive, non-additive or
    unknown; `ColumnMeta(unit, additivity, converts)`.
    `infer(expression, env) -> tuple[ColumnMeta, list[SemanticViolation]]`
    implements the Layer 2a table, including narrowing on
    `WHERE col = 'literal'` and multiplication by a `converts` column. It
    emits SEM002 where units clash.

#### 17. `./src/verielt/static_analysis/semantic_checker.py` (Create)

*   **Type / Scope**: Static rule engine.
*   **Proposed Changes**: `check_sql(contract, sql) -> StaticCheckResult`.
    Builds the environment from contract inputs, walks scopes from inner to
    outer, and runs SEM001–SEM007 as defined in Layer 2a, honouring
    `allow_fanout` and `allow_mixed_units`. Each rule runs inside a guard that
    turns an exception into a SEM000 finding with the exception text.

#### 18. `./src/verielt/verification/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `fuzz`, `evaluate_invariants`,
    `check_inputs`.

#### 19. `./src/verielt/verification/input_checks.py` (Create)

*   **Type / Scope**: Checks on input data.
*   **Proposed Changes**: `check_inputs(conn, contract) -> list[CheckResult]`
    runs the grain, non-null, relationship, per-row and assumption checks from
    Layer 2b. For the fuzzer:
    `drop_rows_failing_row_checks(conn, contract) -> None` (per-row deletions,
    then child cascade in relationship order) and
    `assumptions_hold(conn, contract) -> bool`. Every query error becomes a
    failed `CheckResult` with the error text.

#### 20. `./src/verielt/verification/invariants.py` (Create)

*   **Type / Scope**: Invariant evaluation.
*   **Proposed Changes**: `evaluate_invariants(conn, contract) -> list[CheckResult]`
    with the four declared types and the three always-run output checks.
    Output types are compared after normalising contract type names through
    DuckDB (`typeof(CAST(NULL AS <type>))`), so `FLOAT8` and `DOUBLE` match.
    NULL and non-finite values fail, as Layer 2b states.

#### 21. `./src/verielt/verification/strategies.py` (Create)

*   **Type / Scope**: Hypothesis strategies.
*   **Proposed Changes**:
    `database_strategy(contract) -> SearchStrategy[dict[str, list[dict]]]` per
    step 1 of the fuzzer: inputs in relationship order, grain-unique rows,
    child keys drawn from parent keys, small pools for DATE and `unit_column`
    columns, boundary floats, NULL only where allowed, 0–15 rows per input.
    Value strategies exist for VARCHAR, INTEGER, BIGINT, DOUBLE, DECIMAL,
    BOOLEAN, DATE and TIMESTAMP. Any other column type raises `ContractError`
    when fuzzing starts, so the fuzzer never generates wrong data.

#### 22. `./src/verielt/verification/fuzzer.py` (Create)

*   **Type / Scope**: Fuzzer.
*   **Proposed Changes**:
    `fuzz(contract, sql, num_cases=50, seed=42, max_shrink_runs=500) -> FuzzResult`.
    Opens one connection, creates typed empty tables, locks it down, tries the
    forced cases, then calls `hypothesis.find` with the Layer 2b settings and
    `random=random.Random(seed)`. The condition function replaces table
    contents with parameter-bound inserts (allowed after lock-down), applies
    per-row deletions, discards on broken assumptions, runs the SQL and the
    checks, and enforces the shrink cap. The witness comes from re-running the
    returned example once.

#### 23. `./src/verielt/verification/protocols.py` (Create)

*   **Type / Scope**: Extension interfaces.
*   **Proposed Changes**: `FormalVerifier` and `ProofBackend` as
    `typing.Protocol`, plus `FormalResult` and `ProofArtifact`, as in
    "Interfaces for later versions". No implementations.

#### 24. `./src/verielt/runtime/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `run_pipeline`, `compute_table_digest`,
    `generate_keypair`.

#### 25. `./src/verielt/runtime/engine.py` (Create)

*   **Type / Scope**: The only module that opens DuckDB.
*   **Proposed Changes**: `connect() -> DuckDBPyConnection` (in-memory,
    `threads = 1`, extension auto-install and auto-load off).
    `load_tables(conn, tables: Mapping[str, pa.Table])` copies each Arrow table
    into a DuckDB table named after its input. `create_tables(conn, contract)`
    and `insert_rows(conn, name, rows)` build typed tables and fill them with
    parameter-bound inserts, for the fuzzer. `lock_down(conn)` turns external
    access off and locks the configuration; every caller runs it after loading
    inputs and before any contract SQL. `run_into(conn, sql, table)` creates a
    table from a query. `fetch_arrow(conn, table) -> pa.Table`.

#### 26. `./src/verielt/runtime/hashing.py` (Create)

*   **Type / Scope**: Table fingerprints.
*   **Proposed Changes**: `read_parquet(path) -> pa.Table` is the one Parquet
    reader, with fixed pyarrow options.
    `table_digest(table) -> tuple[int, str]` implements Layer 3b's type
    folding, cell encoding and sorted row hashes.
    `compute_table_digest(path)` reads then hashes. The runner hashes inputs
    with `table_digest(read_parquet(path))` and loads that same Arrow table
    into DuckDB.

#### 27. `./src/verielt/runtime/provenance.py` (Create)

*   **Type / Scope**: Row-level provenance.
*   **Proposed Changes**:
    `rewrite_for_provenance(sql, contract) -> Rewritten | Fallback` applies the
    Layer 3a rules using the lineage scope helpers.
    `source_row_id(alias, grain) -> exp.Expression` builds `_src_rid`.
    `capture_provenance(conn, sql, contract) -> ProvenanceResult(mode, fallback_reason, table, inputs)`
    runs the rewritten query into `__prov__`, keeps the grain and `_prov_*`
    columns, and checks the grain-key sets match `__output__`. An exception
    while rewriting becomes a fallback whose reason is the exception text. A
    grain-set mismatch is a failure, not a fallback.

#### 28. `./src/verielt/runtime/attestation.py` (Create)

*   **Type / Scope**: Keys and signatures.
*   **Proposed Changes**:
    `generate_keypair(out_dir) -> KeyInfo(key_id, private_path, public_path)`
    refuses to overwrite and writes the private key with mode 0600.
    `load_private_key`, `load_public_key`,
    `key_id_for(public_key) -> str` (SHA-256 of the raw bytes).
    `sign_payload(payload, private_key) -> EvidenceBundle`.
    `verify_bundle_signature(bundle, public_key) -> bool` returns false on any
    exception.

#### 29. `./src/verielt/runtime/layout.py` (Create)

*   **Type / Scope**: Publish layout.
*   **Proposed Changes**: The Layer 3c layout: `product_dir`,
    `new_staging_dir(product_dir) -> tuple[str, Path]`,
    `promote(product_dir, run_id)` (directory rename, then the `CURRENT` swap
    with flush and `os.replace`), `resolve_current(product_dir) -> Path`,
    `resolve_target(target, evidence_path) -> ArtifactPaths(data, provenance, evidence)`.
    Run IDs are UUIDv4 strings.

#### 30. `./src/verielt/runtime/wap_runner.py` (Create)

*   **Type / Scope**: Write-audit-publish orchestration.
*   **Proposed Changes**:
    `run_pipeline(contract_path, publish_dir, private_key_path, *, sql_path=None, run_fuzzer=True, fuzz_cases=50, seed=42, now=None) -> RunResult(status, run_id, run_dir, staging_dir, static, fuzz, input_checks, invariants, provenance_mode, evidence_path)`,
    where `status` is `published`, `blocked_static`, `blocked_fuzz` or
    `audit_failed`. `audit(loaded_contract, input_tables) -> AuditOutcome`
    performs steps 4 and 5 of Layer 3c. `replay` calls the same function, so
    the two cannot drift apart. Any unexpected exception after staging starts
    is recorded in `failed_evidence.json` and returned as `audit_failed`.
    Before signing, it records `git_commit` (`git rev-parse HEAD` in the SQL
    file's folder) and `git_dirty` (true if `git status --porcelain` lists the
    SQL file, the contract or any file the contract references). Each git call
    has a 5-second timeout. If git is missing, the folder is outside a work
    tree, or a call fails, both fields are left out. They never fail a run.

#### 31. `./src/verielt/consumer/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports the four consumer functions.

#### 32. `./src/verielt/consumer/verifier.py` (Create)

*   **Type / Scope**: Consumer verification.
*   **Proposed Changes**:
    `verify_dataset(target, policy_path, evidence_path=None, now=None) -> VerificationReport(verified, product, run_id, items: list[CheckItem(name, reason_code, passed, detail)])`
    runs every check in the Layer 4 table and collects every failure. A
    malformed evidence file or unreadable data file produces a report with
    that failure, never an exception.

#### 33. `./src/verielt/consumer/replay.py` (Create)

*   **Type / Scope**: Consumer re-run.
*   **Proposed Changes**:
    `replay(...) -> ReplayReport(outcome, exit_code, differences, max_float_rel_diff, versions)`
    per Layer 4. It reuses the signature, product and contract checks from
    `verifier.py` and the `audit` function from `wap_runner.py`, and writes
    nothing outside a temporary directory.

#### 34. `./src/verielt/consumer/tracer.py` (Create)

*   **Type / Scope**: Provenance drill-down.
*   **Proposed Changes**:
    `trace_output_row(...) -> TraceResult(output_row, source_ids: dict[str, list[str]], raw_rows: dict[str, list[dict]], raw_totals: dict[str, int], changed_inputs: list[str])`
    per Layer 4. Values in `grain_filter` are cast to the grain columns' types
    before matching, so `"2026-10-01"` matches a DATE. Raw rows are found by
    computing the same `_src_rid` expression over the raw file.

#### 35. `./src/verielt/consumer/reporter.py` (Create)

*   **Type / Scope**: HTML card.
*   **Proposed Changes**:
    `render_card(target, policy_path, out_path, evidence_path=None, now=None) -> VerificationReport`
    runs `verify_dataset`, renders the template with autoescaping on (contract
    descriptions are author text), and writes one file.

#### 36. `./src/verielt/templates/verification_card.html.j2` (Create)

*   **Type / Scope**: Jinja2 template.
*   **Proposed Changes**: One HTML page with inline CSS, no scripts and no
    external URLs. Sections: the verified or unverified badge with any failed
    reason codes; the "summary, not proof" line and the `verielt verify`
    command; the invariants table (description, left side, right side,
    difference, tolerance, result); the inputs table (name, rows, fingerprint,
    input checks); static and fuzz summaries, including discarded cases and
    shrink runs; the key ID; the evidence SHA-256; the git commit and dirty
    flag, when recorded; the verification time.

#### 37. `./src/verielt/cli.py` (Create)

*   **Type / Scope**: Command-line interface.
*   **Proposed Changes**: A Typer app with the commands in the CLI table. Each
    command calls the library function, prints with `rich` (a violations
    table; one table per witness input; failing checks with both sides;
    verification items with reason codes), and exits with the code in the
    table. It holds no logic beyond parsing arguments, printing and exit codes.

#### 38. `./examples/ecommerce_revenue/README.md` (Create)

*   **Type / Scope**: Example documentation.
*   **Proposed Changes**: Step-by-step commands for each scenario in
    `test_e2e_scenarios.py`, with the expected exit codes and output.

#### 39. `./examples/ecommerce_revenue/make_data.py` (Create)

*   **Type / Scope**: Example data generator.
*   **Proposed Changes**: `make_data(out_dir, seed=7, break_assumption=False)`
    and a `__main__` entry. Writes `data/raw/orders.parquet` (1,000 orders
    from 2026-10-01 to 2026-10-30; currencies USD, EUR and BRL at fixed rates;
    amounts 5.00–500.00) and `data/raw/refunds.parquet` (50 refunds over 49
    orders; one order has two partial refunds that total less than its
    amount). The data meets every check and assumption in the contract unless
    `break_assumption` is set, which adds one refund larger than its order.
    The data is generated, not committed, so the repository holds no binary
    files.

#### 40. `./examples/ecommerce_revenue/contract.yaml` (Create)

*   **Type / Scope**: Example contract.
*   **Proposed Changes**: The Layer 1 contract in full: `orders` declared
    inline and `refunds` imported from ODCS; the relationship; the per-row
    checks; the `refunds_within_order` assumption; output columns in USD; and
    `first-draft.md`'s three invariants with tolerance 0.01. A tolerance of
    one cent matches the business rule `docs/users.md` quotes; 0.0001 is too
    tight for float sums near 200,000. Conservation compares net plus refunds
    with the sum of `gross_amount * fx_rate` from orders, since amounts are
    now converted to USD.

#### 41. `./examples/ecommerce_revenue/odcs/refunds.yaml` (Create)

*   **Type / Scope**: Example ODCS file.
*   **Proposed Changes**: A minimal ODCS v3 contract for refunds (`refund_id`
    as primary key, `order_id`, `refund_amount`) that the example contract
    imports.

#### 42. `./examples/ecommerce_revenue/models/mart_daily_revenue.sql` (Create)

*   **Type / Scope**: Example SQL (fixed).
*   **Proposed Changes**: A CTE sums `refund_amount` per `order_id`. The outer
    query left-joins orders to it, groups by `order_date`, and outputs
    `gross_revenue` (sum of `gross_amount * fx_rate`), `total_refunds` (the
    sum of refund totals, coalesced to 0) and `net_revenue` (their
    difference). Expected: passes `check`, publishes with `run`.

#### 43. `./examples/ecommerce_revenue/models/ref_daily_revenue.sql` (Create)

*   **Type / Scope**: Example SQL (reference).
*   **Proposed Changes**: Daily gross from orders alone and daily refunds from
    refunds joined to orders, computed separately and joined on `order_date`.

#### 44. `./examples/ecommerce_revenue/models/buggy_fanout.sql` (Create)

*   **Type / Scope**: Example SQL (bug).
*   **Proposed Changes**: Joins orders straight to refunds before summing, so
    an order with two refunds counts twice. Expected: SEM003, and a fuzz
    witness breaking `inv_money_conservation`.

#### 45. `./examples/ecommerce_revenue/models/buggy_sum_fx_rate.sql` (Create)

*   **Type / Scope**: Example SQL (bug).
*   **Proposed Changes**: Multiplies the day's summed amount by the day's
    summed `fx_rate` instead of converting each row. Expected: SEM001 (and
    SEM007).

#### 46. `./examples/ecommerce_revenue/models/buggy_unit_mix.sql` (Create)

*   **Type / Scope**: Example SQL (bug).
*   **Proposed Changes**: Subtracts `refund_amount` (USD) from unconverted
    `gross_amount` on each row. Expected: SEM002.

#### 47. `./examples/ecommerce_revenue/models/buggy_unconverted_currency.sql` (Create)

*   **Type / Scope**: Example SQL (bug).
*   **Proposed Changes**: Sums `gross_amount` per day without converting it.
    Expected: SEM007.

#### 48. `./tests/conftest.py` (Create)

*   **Type / Scope**: Test fixtures.
*   **Proposed Changes**: `example_dir` (copies the example into `tmp_path` and
    runs `make_data`), `keys` (a fresh key pair), `other_keys` (an untrusted
    pair), `contract_path`, `published` (one successful run), `policy_path`
    (written with the `init-policy` logic) and `fixed_now`. It imports
    `make_data.py` by file path, since `examples/` is not a package.

#### 49. `./tests/test_contracts.py` (Create)

*   **Type / Scope**: Unit tests, WP-0.
*   **Proposed Changes**: The example loads with paths resolved. One failing
    test per Layer 1 load error: missing grain column, unknown invariant type,
    bad additivity, `unit` with `unit_column`, `unit_column` outside its
    table, relationship to non-grain columns, relationship type mismatch,
    relationship cycle, an ID used twice across invariants, checks and
    assumptions, non-identifier input name, missing SQL or ODCS file, unknown
    field. ODCS import: types, nullability and grain are taken; a type
    conflict, an unknown column, an unknown logical type and an ambiguous
    schema each fail. Contract fingerprint: unchanged by YAML reformatting,
    comments, input data paths or transformation SQL edits; changed by an
    invariant tolerance, a reference SQL file or an imported ODCS file.
    Policy: a `key_id` mismatch, an empty `approved_contract_sha256` and
    `require_valid_signature` each fail to load.

#### 50. `./tests/test_semantic_checker.py` (Create)

*   **Type / Scope**: Unit tests, WP-1.
*   **Proposed Changes**: For each rule, a buggy query that triggers it and a
    corrected one that passes. SEM001: `SUM(fx_rate)`, `AVG(fx_rate)`, SUM
    over a semi-additive column. SEM002: USD + EUR, a mixed `COALESCE`, an
    output unit that differs from the contract. SEM003: a direct join summing
    order amounts fails; the same join summing only refund amounts passes; the
    pre-aggregated refunds CTE passes; `COUNT(*)` after fan-out fails; `MIN`
    and `MAX` after fan-out pass; `allow_fanout` passes. SEM004: cross join
    and comma join without equality fail; comma join with equality passes.
    SEM005: extra and missing columns. SEM006: an unknown table fails; CTE
    names pass. SEM007: an unconverted sum fails; grouping by currency,
    filtering to `'USD'`, converting with `fx_rate` and `allow_mixed_units`
    each pass. SEM000: unparsable SQL, and a rule patched to raise.

#### 51. `./tests/test_input_checks_invariants.py` (Create)

*   **Type / Scope**: Unit tests, WP-2.
*   **Proposed Changes**: Each input check catches its violation on hand-built
    tables: duplicate grain, NULL in a non-null column, orphan child, duplicate
    `one_to_one` key, failing per-row check, per-row check that evaluates to
    NULL, broken assumption. Each invariant type passes and fails once;
    conservation fails on NULL and on infinity; `reference_equivalence` passes
    on reordered rows and on float noise within tolerance and fails on a
    missing grain key; each always-run output check fails once. A query error
    gives a failed result carrying the error text. After `lock_down`, contract
    SQL that calls `read_csv` on a local file fails.

#### 52. `./tests/test_fuzzer.py` (Create)

*   **Type / Scope**: Unit tests, WP-2.
*   **Proposed Changes**: Fan-out SQL fails with a witness of at most 4 rows,
    one order and at least two refunds, with `inv_money_conservation` among
    the failures. A separate test marked `perf` asserts this takes under 2
    seconds; it runs only when `VERIELT_PERF=1`, so slow CI runners don't
    flake while the witness-size test runs everywhere (Q14). Fixed SQL passes
    50 cases. The same seed twice gives an identical `FuzzResult`. The
    witness obeys grain, relationships, per-row checks and assumptions. A
    query that fails only on empty input is caught by the forced cases. A
    contract whose assumption rejects some cases reports `discarded > 0`.
    `max_shrink_runs=1` still returns a failing witness and records
    `shrink_runs <= 1`.

#### 53. `./tests/test_hashing_attestation.py` (Create)

*   **Type / Scope**: Unit tests, WP-3.
*   **Proposed Changes**: Same digest for shuffled rows, reordered columns,
    `-0.0` versus `0.0`, different NaN bit patterns, `string` versus
    `large_string`, and the same data written by DuckDB and by pyarrow.
    Different digest for a change of 0.0001, a flipped NULL, `("ab","c")`
    versus `("a","bc")`, a string equal to the old NULL marker versus NULL,
    and a removed duplicate row. Keys: files are created, the private key has
    mode 0600, overwriting is refused, and `key_id` is stable when the PEM has
    CRLF line endings. Signing: a valid bundle verifies; changing any payload
    field, the signature or the key makes verification false; a NaN in the
    payload raises before signing.

#### 54. `./tests/test_provenance.py` (Create)

*   **Type / Scope**: Unit tests, WP-4.
*   **Proposed Changes**: A flat join with `GROUP BY` gives `tuple_level`, and
    summing the traced `gross_amount * fx_rate` reproduces `gross_revenue`. In
    the pre-aggregated refunds CTE, refund IDs reach the outer row and summing
    them reproduces `total_refunds`. Unmatched left-join rows get empty lists.
    A self-join merges lists. `SELECT DISTINCT` groups. Lists are sorted and
    identical across two runs. Multi-column grain IDs don't collide. A forced
    grain-set mismatch fails. A recursive CTE, `UNION`, a window function and
    `IN (SELECT ...)` each give `table_level_fallback` with a reason and raise
    nothing. The published output equals the output of the unmodified SQL.

#### 55. `./tests/test_wap_runner.py` (Create)

*   **Type / Scope**: Integration tests, WP-5.
*   **Proposed Changes**: A static failure and a fuzz failure each leave no
    `runs/`, no `CURRENT` and no staging folder. A failing input check or
    invariant leaves `failed_evidence.json` in staging, with `CURRENT` and
    earlier runs unchanged. A check patched to raise gives `audit_failed`, not
    a publish. A success creates the run folder with three files, points
    `CURRENT` at it, and produces evidence that verifies with digests matching
    the files. A second success moves `CURRENT` and leaves the first run
    intact. Two runs on the same inputs give identical output and provenance
    digests. Inside a temporary git repository the evidence records the
    commit, and `git_dirty` turns true after the SQL is edited without
    committing. Outside a repository both fields are absent and the run still
    publishes.

#### 56. `./tests/test_consumer_verifier.py` (Create)

*   **Type / Scope**: Integration tests, WP-6.
*   **Proposed Changes**: An untouched publish verifies, through both a product
    folder and explicit file paths. One test per reason code in the Layer 4
    table, each producing exactly the expected code: edited data row, key not
    in the policy, edited payload, wrong product, unapproved contract, edited
    sidecar, evidence signed by the trusted key but recording failed static,
    fuzz, input or invariant checks, missing required invariant, fallback
    provenance when tuple-level is required, too old, from the future,
    malformed file. Swapping the embedded public key for an attacker's and
    re-signing with the attacker's key gives `UNTRUSTED_KEY`. A file with
    several problems reports all of them.

#### 57. `./tests/test_replay.py` (Create)

*   **Type / Scope**: Integration tests, WP-6.
*   **Proposed Changes**: An untouched run replays as `reproduced` with exit 0.
    A changed input, SQL file or contract gives `not_reproduced` naming that
    fingerprint. A recorded DuckDB version that differs gives `inconclusive`
    and exit 1. Float drift, simulated by patching the re-run output to move
    one cell by 1e-12 relative, gives `not_reproduced` with
    `max_float_rel_diff` reported, and `reproduced_within_tolerance` with exit
    0 when `accept_tolerance=1e-9`. A bad signature or an unapproved contract
    stops replay before any SQL runs. Nothing is written to the publish
    folder.

#### 58. `./tests/test_trace_report.py` (Create)

*   **Type / Scope**: Integration tests, WP-6.
*   **Proposed Changes**: Trace for 2026-10-01 returns the exact order and
    refund IDs, and the raw rows sum to the published values. A string grain
    value matches a DATE column. Raw rows are capped at 100 with the true
    total reported. A raw file changed after the run is flagged. `run_id`
    selects an earlier run. Report: the HTML contains every invariant
    description and its values, the "summary, not proof" line and the verify
    command; it contains no `<script` and no `http://` or `https://`; a
    tampered dataset renders the unverified badge with its reason codes; a
    description containing HTML is escaped.

#### 59. `./tests/test_e2e_scenarios.py` (Create)

*   **Type / Scope**: End-to-end tests, WP-7.
*   **Proposed Changes**: Drives the CLI through Typer's `CliRunner` on the
    example copied into `tmp_path`:
    1.  Fan-out: `check --sql buggy_fanout.sql` exits 1 and prints SEM003 and a
        witness table; `run --sql buggy_fanout.sql` exits 1 and publishes
        nothing.
    2.  Semantic bugs: `check` exits 1 with SEM001, SEM002 and SEM007 on their
        buggy files.
    3.  Valid pipeline: `check`, `init-keys`, `run`, `init-policy` and
        `verify` each exit 0; `trace` prints the order and refund IDs for
        2026-10-01; `report` writes the card.
    4.  Tampering: editing one row of the published Parquet makes `verify`
        exit 1 with `OUTPUT_DIGEST_MISMATCH`.
    5.  Replay: `replay` exits 0 with "reproduced".
    6.  Broken assumption: data from `make_data(break_assumption=True)` makes
        `run` exit 1, naming `refunds_within_order`.

    One subprocess test runs `python -m verielt --help` to prove the module
    entry point works.

### Verification Plan

*   **Compilation/Build**: `uv sync` installs the package and the dev group from
    `uv.lock`.
*   **Unit Tests**: `uv run pytest -v`. All 11 test modules pass in under 15
    seconds.
*   **Static Analysis & Linting**: `uv run ruff check` and
    `uv run mypy src/verielt` (strict) are both clean.
*   **Test Coverage Requirement**: No percentage gate. Every SEM rule, reason
    code, replay outcome, run status and fallback construct has a test,
    listed above, that fails if that behaviour breaks.
*   **Performance**: `VERIELT_PERF=1 uv run pytest -m perf` on a developer
    laptop: the fan-out witness appears in under 2 seconds.
*   **E2E/Integration**: `test_e2e_scenarios.py`, plus one manual run of the
    example README: `verielt check` on `buggy_fanout.sql` prints a readable
    witness table showing the double-counted rows, and `card.html` opens
    offline in a browser.

--------------------------------------------------------------------------------

<!-- Provenance: Indicates initial structural drafting via EGM. -->

*Drafted with EGM*
