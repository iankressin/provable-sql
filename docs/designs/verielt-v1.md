# verielt v1: Checked, Signed and Traceable SQL Data Products

*   **Author:** iankressin
*   **Status:** Proposed
*   **Date:** 2026-11-26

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
| The listed checks ran and passed. | Only for a consumer who has the inputs and runs `verielt replay`. For everyone else, no: the producer says so and signs it. | Replay re-runs the SQL and checks on the same inputs, requires each check to pass, and compares fingerprints and results. Without the inputs, the consumer trusts the producer's machine. |
| The SQL is correct for every possible input. | No | The fuzzer searched a fixed number of small generated databases. A pass means it found no counterexample. |
| The numbers match business intent. | Only the intent written as invariants in the contract. | A rule nobody wrote is a rule nobody checks. |
| A business owner approved the invariants. | No | The policy records which contract the consumer accepted, not who reviewed it. |
| The inputs were complete and correct. | No | Input fingerprints show which inputs were used. Input checks show they met the contract's declared assumptions, not that they were right. |
| The output is the producer's latest run. | No | Anyone who can write the publish folder can point `CURRENT` at an older signed run. The policy's `max_age_hours` bounds how old it can be. |

"Proof-carrying" fits the first three rows, and the fourth for consumers who
replay. For the rest, the evidence is a signed claim: the producer cannot deny
making it and nobody can alter it after signing, but nobody else checked it.
The signature says nothing about the last row.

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
    match the evidence, every check passes again and re-running gives the
    signed output fingerprint, on the same DuckDB version. A match only within a float tolerance passes when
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

Whether v1 should promise that a published run survives power loss on macOS
is open; see Layer 3c, "Known limits". Q1 to Q15 were settled while drafting,
and Q16 after WP-4; see
"Decisions" at the end of
the Technical Plan. One fact had to be measured, not decided: the shrink cap
that gets the fan-out witness to 4 rows (Q14). WP-2 measured it, and
"Decisions" gives the numbers.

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
    `verielt trace ./published mart_daily_revenue --where "order_date=2026-10-01" --contract contract.yaml`.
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
*   **Then**: Exit 0 with `reproduced` when the input, SQL and contract
    fingerprints match, every check passes again and the re-run output
    fingerprint equals the signed one.
    Exit 1 with `not_reproduced` and each difference otherwise. If floats are
    all that separate the runs (say, a replay on Linux of a macOS run), the
    output includes the largest relative float difference, and the consumer can
    rerun with `--accept-tolerance 1e-9` and get exit 0 with
    `reproduced_within_tolerance`. A different DuckDB version is reported as
    `inconclusive` and exits 1.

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
    Every connection also sets `TimeZone = 'UTC'`, so zoned timestamps leave
    DuckDB the same way on every machine.
*   **Consumer keys only.** The verifier checks signatures with keys loaded from
    the consumer's policy. The key embedded in the evidence is for display.
*   **Contract SQL runs locked down.** Transformation, invariant, check and
    assumption SQL comes from the contract author, and `replay` runs it on the
    consumer's machine. DuckDB SQL can read and write local files and load
    extensions over the network. Every connection turns off DuckDB's Python
    replacement scans, which would let SQL read Python objects by name. Before
    any contract SQL runs, it sets `enable_external_access = false`, turns off
    extension auto-install and auto-load, and sets
    `lock_configuration = true`; registering Arrow inputs is still allowed
    after that. Results leave DuckDB as Arrow tables, and pyarrow writes the
    Parquet files. Locking down blocks file and network access but not writes
    inside the connection. So contract SQL must be exactly one `SELECT`
    statement, checked with DuckDB's own parser, and the connection that runs
    it holds no base tables: inputs and results are registered Arrow views,
    which DuckDB refuses to write to. The second rule is needed because DuckDB
    2.0 accepts `DELETE`, `INSERT` and `UPDATE` inside a CTE of a statement
    that parses as a `SELECT`. `engine.check_contract_sql` checks all three
    conditions (locked down, no base tables, exactly one `SELECT`) before
    every run of contract SQL.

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
`primaryKey` (as the grain, when the verielt file gives none). A
`primaryKey` property that leaves `required` out imports as
`nullable: false`. The verielt
entry for an imported column may add only `unit`, `unit_column`, `additivity`
and `converts`. Load fails if it sets a type, nullability or grain that
differs from the ODCS file, names a column the ODCS file lacks, or the ODCS
file uses a logical type outside that map. verielt does not read ODCS
`customProperties` or `quality` rules in v1, so the semantics live in one
place.

**Load-time validation.** Load fails on: a grain column missing from
`columns`; a grain column with `nullable: true`, written in the contract or
imported from ODCS `required: false`; a missing `sql_path`,
`reference_sql_path` or ODCS file; an unknown
invariant type or additivity value; an ID used twice across invariants,
checks and assumptions; an input
name that is not a plain SQL identifier (inputs become DuckDB table names);
a `metadata.name` that is not 1 to 128 letters, digits, `.`, `_` or `-`,
starting with a letter or digit (the name becomes a folder and file names);
`unit` and `unit_column` both set, or `unit_column` naming a column outside the
same table; a relationship whose referenced columns are not exactly the
referenced input's grain, or whose types differ; relationships that form a
cycle. A grain column that leaves `nullable` unset loads as
`nullable: false`, as a SQL primary key does. The not-null input and output
checks then cover it.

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
| `COALESCE`, `CASE`, `IF` | the shared unit of the branches; SEM002 if they differ | additive only if every branch is |
| `CAST(x AS ...)` | that of `x` | that of `x` |
| anything else | unknown | unknown |

Where not every part is additive, the result is non-additive if any part is,
else semi-additive if any part is, else unknown.

A column whose unit varies by `currency` becomes fixed inside a scope whose
`WHERE` has `currency = '<literal>'` as a top-level `AND` term. Two varying
units are equal only when they vary by the same column of the same table
alias. A unit that varies by row leaves a CTE or subquery varying by the name
the unit column is projected as, so an outer scope can group by that name.

**Rules.** Each finding is a
`SemanticViolation(rule_id, severity, message, sql_snippet)`.
`StaticCheckResult.passed` is false if any ERROR exists. Identical findings
are reported once.

| Rule | Severity | Fires when |
| --- | --- | --- |
| `SEM000_CHECKER_ERROR` | ERROR | SQLGlot cannot parse the SQL, the SQL is not exactly one query, or a rule raises an exception. |
| `SEM001_NON_ADDITIVE_AGG` | ERROR | `SUM` over a non-additive or semi-additive expression; `AVG` over a non-additive one. |
| `SEM002_UNIT_MISMATCH` | ERROR | Per the table above, or an output column's known unit differs from the contract's. |
| `SEM003_UNSAFE_JOIN_FANOUT` | ERROR | See below. Off when `allow_fanout: true`. |
| `SEM004_CROSS_JOIN` | ERROR | `CROSS JOIN`, a join without `ON`/`USING`, or a comma join whose `WHERE` has no equality between the two sides. So `NATURAL JOIN` and `FROM t, UNNEST(...)` fire too. |
| `SEM005_OUTPUT_SCHEMA_MISMATCH` | ERROR | The outer `SELECT`'s column names differ from `output.columns` (compared as sets, ignoring case). Types are checked at runtime, where DuckDB knows them. That check compares exact names. |
| `SEM006_UNKNOWN_INPUT` | ERROR | The query reads a table that is neither a contract input nor one of its own CTEs. |
| `SEM007_MIXED_UNIT_AGG` | ERROR | `SUM` or `AVG` over an expression whose unit varies by row, unless the same scope groups by that unit column. Off when `allow_mixed_units: true`. |

**SEM003, narrowed.** For each join the checker works out the grain of each
side: a contract input's declared grain; for a CTE or subquery with
`GROUP BY k`, the columns `k`, if it projects them all; for `SELECT DISTINCT`,
all its columns; for a CTE or subquery that reads one source and has no join,
`GROUP BY`, `DISTINCT`, `UNNEST`, `PIVOT` or aggregate outside a window, that
source's grain under its projected names, if every grain column is projected
as a plain column; otherwise unknown. An unknown grain is never covered. At
each join the checker tests both directions. The left side's rows repeat if
the right side's equality keys do not cover the right side's grain. The right
side's rows repeat if the left side's keys do not cover the left side's grain.
The left side's grain is its first source's grain until a join repeats the
left side, and unknown after that. Its keys are that first source's columns
in the equalities. SEM003 fires only if the query then applies something that
repetition inflates: `SUM`, `AVG` or non-distinct `COUNT` over a column of the
repeated side, or `COUNT(*)`. `MIN`, `MAX`, `COUNT(DISTINCT ...)`,
`SUM(DISTINCT ...)` and `AVG(DISTINCT ...)` are safe. A scope that does not
group, use `DISTINCT` or aggregate outside a window passes the repetition on
to every column it projects from the repeated side. So `SUM`, `AVG` or
non-distinct `COUNT` over such a column in any later scope, or `COUNT(*)` over
a source that has one, also fires SEM003 and points at the join. When no
aggregation follows, the runtime output-grain check catches the repeated rows.
Under `first-draft.md`'s wording, joining orders to refunds and summing only
`refund_amount` would fire; under this rule it does not, because each refund
still appears once.

**Known limits.** Each case below was run through `check_sql` against the
example contract, with its output cut to `order_date` and `amount` and a
`customers` input added for the lookup case. Each SEM003 case was also run in
DuckDB to confirm whether its answer is right. These wrong queries pass:

*   A join CTE read through `UNION ALL` loses its repeated-row marks, since a
    set operation passes on only its column names. A later `SUM` passes.
*   A `UNION ALL` of converted and unconverted amounts, then a `SUM`, gives
    no SEM002 or SEM007, for the same reason.
*   A CTE with `GROUP BY` and `UNNEST` in its projection keeps its
    `GROUP BY` grain, though `UNNEST` repeats its rows.
*   With three comma-joined sources, a `WHERE` equality with the third can
    count as a join key and hide a fan-out:
    `FROM orders o, refunds r, refunds r2 WHERE r.order_id = o.order_id AND r.refund_id = r2.refund_id`
    summing an `o` column passes.

These correct queries fail:

*   A CTE that drops repeats with
    `ROW_NUMBER() OVER (PARTITION BY o.order_id) AS rn`, then
    `WHERE rn = 1` and a `SUM` outside it, fires SEM003.
*   `refunds r JOIN orders o ... GROUP BY r.refund_id` summing an `o` column
    fires SEM003, in either join order, though each group holds one refund.
*   `orders o JOIN orders o2 ON o2.order_id = o.order_id JOIN refunds r ON r.order_id = o2.order_id`
    summing `r.refund_amount` fires SEM003, because the left side takes keys
    only from its first source.
*   A staging CTE with any join has an unknown grain, even a `LEFT JOIN` to a
    lookup table on its full grain. So does one that casts a grain column,
    even to its own type. A `SUM` over the other side of a later join to it
    fires SEM003.
*   Narrowing reads only top-level `WHERE` terms, so
    `CASE WHEN currency = 'USD' THEN gross_amount ELSE gross_amount * fx_rate END`
    fires SEM002.

`allow_fanout: true` turns SEM003 off for a query hit by one of the SEM003
cases. Nothing turns SEM002 off for the `CASE` case.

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
    full-outer-join it with `__output__` on the output grain. Pass if both
    have the same row count, every grain key appears on both sides and every
    other cell matches: floats within `tolerance`, everything else exactly.
    Joining on grain instead of sorting rows stops float noise from
    misaligning rows.
*   Always run, on any output: the output grain is unique; `nullable: false`
    output columns hold no NULL; the output has exactly the declared columns,
    each with its declared type.

Each result records `id`, `description`, `passed`, the left side, right side,
difference and tolerance where they apply, and the error text if a query
failed.

**Input checks (`input_checks.py`, used by `run` and `replay`).** On the real
inputs, before the transformation runs:

*   Each input has every declared column, with the declared type after
    normalising both through DuckDB. Extra columns are allowed; nothing is
    cast. If this fails, the other input checks do not run.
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
    inputs in relationship order (referenced inputs first). Each input has 15
    slots, and one slot in four holds a row. The rest are empty. A row that
    repeats an earlier row's grain or `one_to_one` key leaves its slot empty.
    Columns draw from their declared type, with NULL allowed only where
    `nullable: true`. Child key columns copy a parent row's grain, which can
    never be NULL (Layer 1), so a child key is never NULL either. For each
    relationship, either
    every child row points at the first parent row, or each points at any
    parent slot. A child that points at an empty slot is empty too. To make
    rows collide on purpose, DATE columns draw from three dates,
    `unit_column` columns from three currency codes, numeric columns from the
    whole numbers −10 to 10 within their bounds, and DOUBLE columns often from
    0.0, −0.01, 1e-9 and 1e6 (rates from 1e-6, 1.0 and 100). A per-row check
    of the form `column > n` (or `>=`, `<`, `<=`) narrows a numeric column to
    the values that pass it (Q7). Every value is finite and bounded, so float
    rounding cannot break an absolute tolerance (the plan's #21 gives the
    bounds).
2.  **Condition.** Register the example's tables as Arrow views on one DuckDB
    connection reused for the whole fuzz run (re-registered each time). Drop
    rows that break a per-row check, then drop child rows whose parent was
    removed. If any multi-input assumption fails, discard the case: the
    condition returns false and the discard count goes up. A shrunk case that
    breaks an assumption is discarded the same way, so a witness always
    satisfies the contract's assumptions. Otherwise run the SQL and every
    invariant plus the always-run output checks. The condition is true if
    anything fails, including a SQL error on generated data, which fails
    every invariant and output check with the error text.
    **Shrink cap.** Once a failure has been found, each later call counts as a
    shrink run. After `max_shrink_runs` (default 500, measured under Q14) the
    condition returns false for any example it has not run before,
    without running it. Results are cached by example, so an example that
    already ran returns its stored result, and `find` keeps and returns the
    smallest failing case found so far. The cap counts runs, not
    seconds, so every machine returns the same witness.
3.  **Forced cases.** Before calling `find`, evaluate the condition, without
    its stop, on these fixed databases: every input empty, and each input
    empty in turn, with the inputs that reference it also empty and the
    others holding one row (the plan's #22 gives the values). These are tried
    first, since Hypothesis may not produce them within 50 examples.
4.  **Settings.** `max_examples = 10 × fuzz_cases` (default 50 cases, so
    500), `database = None`, `deadline = None`, `phases = [generate, shrink]`,
    and the `too_slow`, `data_too_large` and `large_base_example` health
    checks suppressed. `find` itself suppresses every health check.
    Hypothesis counts discarded and repeated cases toward `max_examples`, so
    the condition counts the distinct databases that reach the SQL, forced
    cases included, and stops `find` once `fuzz_cases` of them have passed
    (#22). `max_examples` only bounds the search. Marking repeats invalid
    with `assume(False)` instead would change a database's answer once it
    had run, and `find` raises `FlakyFailure` when shrinking re-runs a case
    and gets a new answer.
5.  **Result.** `NoSuchExample`, or the stop at `fuzz_cases`, means no
    database failed. The fuzz check then passes if at least one database
    reached the SQL. When a database fails, the `CounterexampleWitness`
    holds the rows per input after per-row deletions, the output those rows
    produce (none after a SQL error), and every failing check with its
    values. The evidence
    records the Hypothesis version, seed, examples run, cases discarded,
    databases checked, the shrink cap and the shrink runs used.
    `examples_run` counts each database the condition ran, forced cases and
    shrink runs included. Cache answers and the final witness run do not
    count. `discarded` counts the cases an assumption rejected. `checked`
    counts the rest, the distinct databases that reached the SQL, so
    `examples_run` is `checked` plus `discarded`. A pass checks `fuzz_cases`
    databases, unless the forced cases alone exceed that or the search gives
    up first. A run that gives up after it checked at least one database
    still passes (see Known limits). When the assumptions discard every
    database, the run checked none, and `fuzz` raises `ContractError`. A
    pass would rest on no database, and a failure needs a witness that
    reached the SQL. The error names each assumption and the number of
    databases it discarded, largest first. A database that breaks several
    assumptions counts toward the first one the contract lists.

Hypothesis shrinks by emptying slots and simplifying values, so a witness
reads in small whole numbers, not random amounts: at seed 42, one order of
1.0 at a rate of 2.0 with two refunds of 1.0. If shrinking is slow, the step
cap above decides what gives way (Q14).

**Known limits.** A pass rests on `checked` databases. That is `num_cases`
unless the search gives up first. `find` tries at most 10 × `num_cases`
cases, so it falls short when more than nine cases in ten repeat a database
or break an assumption. A table whose only column is a BOOLEAN key, for
example, can hold just five distinct contents, so its run checks 5. Such a
run still passes, since every database it reached passed, and `checked`
records the count. A run that reaches none does not pass. When every
database breaks an assumption, `fuzz` raises `ContractError`, which names
each assumption and its discard count (step 5). Each input holds at most
15 rows, so `fuzz` raises on every run of a contract that assumes more,
such as a minimum of 100 orders. `run_pipeline` accepts such a contract
only with `run_fuzzer=False`, and the evidence then records
`fuzz_checks: null`. With the example SQL and 50 cases, no seed from 0 to
199 gives up: reaching 50 databases takes 69 to 237 cases (median 136.5), and
`refunds_within_order` discards 2 to 143 of them. At 50 cases the fuzzer
finds the example fan-out bug in 199 of 200 seeds (0 to 199). Seed 120
checks 50 databases and passes. A run of the corrected SQL takes a median
of 0.87 seconds and at most 1.26, measured with other work running on the
same machine.

### Layer 3a: Row-level provenance (`runtime/provenance.py`)

**Source row IDs.** Each input gets `_src_rid`: the grain value cast to
VARCHAR for a one-column grain, or `to_json([...])` of the grain values, each
cast to VARCHAR, for a multi-column grain (a DuckDB list needs one element
type). The JSON is cast to VARCHAR too, since every list is `VARCHAR[]`.
Plain concatenation would let `("a|b","c")` and
`("a","b|c")` collide. The input grain check makes the IDs unique.

**A second, instrumented query.** The published output comes from the user's
SQL unchanged. Provenance comes from a rewritten copy, run separately, so
instrumentation cannot alter published numbers. The copy is sqlglot's
regenerated SQL run a second time, so the `provenance` check compares whole
rows, not only grain keys. Columns pair by position and must have the same
types. Rows pair on the grain key and their number within that key, so a key
repeated on one side leaves a row unmatched, as `EXCEPT ALL` would. DOUBLE
and FLOAT cells may differ by at most the smallest `tolerance` the
contract's `conservation` and `reference_equivalence` invariants declare,
since the copy can sum in another order. With none declared, and for every
other type, cells must be equal. `observed` counts unmatched rows; a pair
whose cells differ counts once. The check passes at 0. Before the copy runs,
the check fails if an input the query reads has a NULL in any grain column.
A one-column NULL grain gives a NULL ID, which a merged list drops. Grain
columns cannot be nullable (Layer 1, Q16), so the input checks stop such a
row first, and this is a second layer. If the
check fails, the run fails.

**Rewrite rules.** The rewriter walks the query scope by scope and appends, for
each input `t` the scope can see, a column `_prov_t` of type `VARCHAR[]`:

*   Scan of input `t`: `t` becomes `(SELECT *, [_src_rid] AS _prov_t FROM t)`.
*   Join: keep both sides' `_prov_*` columns. The missing side of an unmatched
    outer-join row gives NULL, read as an empty list.
*   `WHERE`, `HAVING`, projection, `ORDER BY`, `LIMIT`: carry `_prov_*`
    through.
*   `GROUP BY`, or an aggregate or `HAVING` without one (a single group):
    `_prov_t = list_sort(list_distinct(flatten(list(_prov_t))))`.
*   `SELECT DISTINCT` in a scope with no aggregate becomes `GROUP BY ALL`,
    which keeps the same rows and merges the lists of the rows it collapses
    by the rule above.
*   The same input read twice (self-join): the two lists merge into one
    `_prov_t`.
*   `*` and `t.*`: the rewriter expands them itself, to each input's columns
    in DuckDB's order and to each CTE's or subquery's column names, so no
    projection the user wrote can see a `_prov_*` column.

**Per-run names.** Each `_prov_t` above is really `_prov_t_<suffix>`, where
the suffix is 16 random hex digits drawn once per run. DuckDB binds a
repeated column name to its first column without an error. Without the
suffix, a column the SQL names or builds as `_prov_t` would be read in place
of the list, and the SQL cannot know the suffix. The check also fails unless
the copy's last columns are the list columns the rewrite made, once each.
So the rewritten SQL differs between runs, but the sidecar does not.

In the fixed showcase SQL, the refunds CTE groups refunds by `order_id` and
carries each order's refund IDs as a list. The outer query joins that to orders
and groups by `order_date`, merging the lists. The sidecar row for a date then
holds every order ID and refund ID behind it.

**Fallback.** The rewriter traces only SQL it understands. A scope may hold
only node types on an allow-list: `SELECT` clauses, joins, CTEs, `FROM`
subqueries, `VALUES`, grouping sets, column references, literals, casts,
`CASE`, operators, list and struct literals, and function calls other than
table functions. A call sqlglot does not know must name a DuckDB scalar,
aggregate or macro. Every node of the parsed tree must also belong to a
scope the rewriter checked, so a body sqlglot cannot scope, such as
`SUMMARIZE` in a CTE, falls back. A new DuckDB feature therefore falls back
until someone adds it to the list. These fall back too:

*   recursive CTEs, set operations (`UNION`, `INTERSECT`, `EXCEPT`), `PIVOT`,
    `UNPIVOT`, `SUMMARIZE` and `DESCRIBE`;
*   window functions, `LATERAL`, `SEMI JOIN`, `ANTI JOIN` and `UNNEST`;
*   `IN (SELECT ...)`, scalar subqueries, `EXISTS` and any other subquery
    outside `FROM`;
*   `COLUMNS(...)`; star modifiers (`EXCLUDE`, `REPLACE`, `RENAME`, or a
    `LIKE`, `ILIKE`, `GLOB` or `SIMILAR TO` pattern; a star with any argument
    falls back); `.*` on a struct; and `*` over a
    `USING` or `NATURAL` join or over a column with no name;
*   a table or CTE alias used as a value, which DuckDB reads as the whole row,
    list column included;
*   `DISTINCT` with `GROUP BY`, and a `NATURAL JOIN` of two sources that both
    read one input;
*   a source that is not a contract input, such as `read_parquet(...)` or
    `information_schema.tables`;
*   a call sqlglot does not know that DuckDB lists as no scalar, aggregate or
    macro, such as `query_table(...)`, and a lambda;
*   a function whose value can change between runs (below).

Each gives `mode = "table_level_fallback"` with a `fallback_reason` naming the
construct. Any other error while rewriting also falls back, with the error's
type and text as the reason. The sidecar then has one `input` column with one
row per contract input. The run continues; a policy with
`require_tuple_provenance: true` will reject the output.

**Functions whose value can change.** The output and the copy each draw their
own value from a function such as `random()`, `uuid()` or `now()`. The copy
could then keep other source rows, give the same output rows and pass the
check with wrong IDs. So a function falls back when no overload of its name
has the stability `CONSISTENT` in `duckdb_functions()`. A rule that rejected
every name with any other overload would send `date_trunc`, `year` and 43
other names to fallback. DuckDB marks their TIMESTAMPTZ overloads
`CONSISTENT_WITHIN_QUERY` only because they read the time zone, which both
runs share. The rule also covers the keywords `CURRENT_TIMESTAMP`,
`CURRENT_TIME`, `LOCALTIMESTAMP` and `LOCALTIME`, which `duckdb_functions()`
does not list, and any macro whose body calls a covered name, such as `ago`.
`error()` is covered, but a macro that calls it, such as `assert_true`, is
not. DuckDB marks `error()` VOLATILE because it raises, and it still gives
one answer per input.

**Sidecar.** A Parquet file with the output grain columns plus one
`_prov_<input>` column per contract input, in contract order, fingerprinted
like any other table. Rows are sorted by grain. An input the query does not
read holds `[]` in every row.

**Known limits.** Each case below was run through `capture_provenance` on
the #54 rows, in which `o1` has two refunds, or on databases from the
fuzzer's strategy. These pass the check, though a sum over the IDs is
not the published value:

*   `FILTER` or `CASE` inside an aggregate. The list holds the whole group,
    as the group-level rule says. For 2026-10-01,
    `SUM(gross_amount) FILTER (WHERE currency = 'USD')` is 50, but the
    `gross_amount` of its IDs, `o1` and `o3`, sums to 150.
*   A join that fans out. Each ID appears once, so in `buggy_fanout.sql` the
    IDs for 2026-10-01 give 160 while `gross_revenue` is 210. #54's
    flat-join sum holds only without a fan-out.

These fail the check on valid SQL, so the run fails closed:

*   A scope whose only aggregates are DuckDB macros, such as
    `json_group_object` or `json_group_array`, with no `GROUP BY` or
    `HAVING`. `duckdb_functions()` lists them as macros, not aggregates, so
    the rewriter carries the list instead of merging it, and DuckDB rejects
    the copy. With a `GROUP BY` they trace.
*   DOUBLE cells in a contract that declares no tolerance. On 25 of 3,000
    generated databases, the copy of `ref_daily_revenue.sql` differed from
    the output by up to 4.66e-10, so the check failed. At the example's 0.01
    it passed on all 3,000.

### Layer 3b: Fingerprints and signing (`runtime/hashing.py`, `runtime/attestation.py`)

**Table fingerprint.** `compute_table_digest(path) -> (row_count, sha256_hex)`
reads the Parquet file with pyarrow and:

1.  Sorts columns by name and builds a schema header from `name:type` pairs.
    Types are folded where the reader, not the data, decides them: `string`,
    `large_string` and `string_view` become `string`; binary variants,
    fixed-size binary included, become `binary`; dictionary-encoded columns
    become their value type; lists, large and fixed-size ones included, become
    `list<inner>`; a decimal of precision 38 or less becomes `decimal128` of
    the same precision and scale, since Parquet stores precision and scale,
    not the Arrow width. Integer width, decimal precision and scale, and
    timestamp unit and zone stay as they are.
2.  Encodes each cell as a tag byte (`0x00` NULL, `0x01` value), then for
    values an 8-byte big-endian length and the bytes: integers as decimal
    text; decimals as fixed-point text with exactly `scale` fraction digits
    (`0.0000001`, not `1E-7`); floats as IEEE-754 big-endian bytes, with
    `-0.0` written as `0.0` and every NaN as one fixed NaN; strings as UTF-8;
    binary values as their bytes; dates and timestamps as ISO-8601 text, with
    zoned timestamps converted to UTC; booleans as `true` or `false`; lists as
    an element count followed by each element encoded the same way. The tag
    byte already keeps `("ab","c")` and `("a","bc")` apart. The length prefix
    keeps values that hold a tag byte apart, such as `("a\x01","b")` and
    `("a","\x01b")`. The tag and length replace `first-draft.md`'s
    `\x00NULL\x00` marker, which a string value could contain.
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
    `examples_run`, `discarded`, `checked`, `max_shrink_runs`, `shrink_runs`.
*   `provenance.fallback_reason` when the mode is `table_level_fallback`.
*   `execution_env`: `verielt_version`, `duckdb_version`, `sqlglot_version`,
    `python_version`, `threads: 1`, `git_commit` and `git_dirty`.
    `verielt_version` comes from the package metadata, since no module inside
    the package imports the root `verielt` namespace ("Import rules"). The
    git fields are both `null` when the SQL file is outside a git work tree
    or git cannot answer (#30). `git_dirty` is true if the SQL file, the
    contract, or a reference SQL or ODCS file the contract names is missing
    from `HEAD` or holds other bytes there. Input data does not count. Both
    are information only, since `sql_raw_sha256` already fixes the SQL:
    they help a reader find the SQL in history, and `verify` does not check
    them.
*   `proofs: []`, reserved for a later `ProofBackend`.

`verify_bundle_signature(bundle, public_key, raw_payload) -> bool` takes the
key as an argument; it never reads `signature.public_key_pem` from the bundle.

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

**`run_pipeline(contract_path, publish_dir, private_key_path, *, sql_path=None,
run_fuzzer=True, fuzz_cases=50, seed=42, now=None) -> RunResult`.**

1.  Load the contract, the SQL and the key, and take the run's timestamp
    from `now` or the clock. A `now` without a time zone raises
    `VerieltError`. Run the static checks. Stop on failure
    (`blocked_static`); nothing is written.
2.  If `run_fuzzer`, run the fuzzer. Stop on a counterexample
    (`blocked_fuzz`); nothing is written.
    If every generated database breaks an assumption, the fuzzer raises
    `ContractError` (Layer 2b), and the run writes nothing.
3.  Check the product name again, and check that the product folder
    resolves directly under `publish_dir`. Either failure raises
    `VerieltError` before anything is written. Create `.staging/<run_id>/`.
    Read each input once with pyarrow, fingerprint it, and register the same
    Arrow table in DuckDB, so the data hashed is the data queried.
4.  Run every input check. If any fails, stop without running the SQL.
    Run the SQL into `__output__`. If the SQL errors, every invariant
    and output check fails with the SQL's error (stage `transformation`).
    Write `<product>.parquet` to staging, read it back, and register the
    table read back as `__output__`, so the output checks, the provenance
    comparison and the fingerprint all see the file.
5.  Run every invariant on the real data. Run the provenance query, write the
    sidecar, and fingerprint it.
6.  If anything failed, write an unsigned `failed_evidence.json` to staging
    and return a `RunResult` with status `audit_failed` and the failed
    `stage`. `CURRENT` and `runs/` are not touched.
7.  Otherwise sign `<product>.evidence.json` into staging. Flush each staged
    file and then the staging folder to disk with `os.fsync`. Rename
    `.staging/<run_id>/` to `runs/<run_id>/` (one atomic directory rename on
    the same filesystem), and flush `runs/` and the product folder. Write the
    run ID to `CURRENT.<run_id>.tmp`, flush it, `os.replace` it onto
    `CURRENT`, and flush the product folder again.

A reader resolves `CURRENT` once and then reads only inside that run folder,
and published run folders never change, so a reader never sees a mix of runs.
Rolling back means pointing `CURRENT` at an earlier run ID. Step 7 flushes
each change to disk before the next starts, so after a crash `CURRENT`
never names a run whose files are missing (but see Known limits for
macOS). Each run writes its own pointer file, so two runs that publish at
once never write the same pointer file, and the last `os.replace` onto
`CURRENT` wins. If the pointer write or the swap fails, `promote` deletes
the pointer file and raises, and `CURRENT` keeps naming the previous run.

**Known limits.** The first two cases were run through `run_pipeline` on
main.

*   An output column declared `TIMESTAMP_S` always fails `output_types`.
    Parquet has no seconds unit, so pyarrow writes the column in
    milliseconds, and the check on the file read back reports
    `<column> is TIMESTAMP_MS, declared TIMESTAMP_S`. Do not declare
    `TIMESTAMP_S`. SQL that gives a `TIMESTAMP_S` column also fails the
    `provenance` check in a tuple-level run, since the instrumented copy's
    column stays `TIMESTAMP_S`. Cast such a column to `TIMESTAMP_MS` or
    `TIMESTAMP` in the SQL and declare that type; both publish.
*   A failed `CURRENT` swap leaves a signed run in `runs/` that `CURRENT`
    does not name, since the rename came first. With `os.replace` made to
    fail on a second run, `run_pipeline` raised `OSError`, `runs/` held both
    runs, `CURRENT` named the first, and the unnamed run's evidence verified
    with the producer key. Readers go through `CURRENT`, so they never see
    that run, but it stays on disk.
*   On macOS, `os.fsync` passes the data to the drive but does not flush the
    drive's own cache (`man 2 fsync`). `fcntl.F_FULLFSYNC` does, and
    `promote` does not call it. So on macOS the flush order does not
    promise that a published run survives power loss. Whether v1 should
    promise it is open (see Open Questions).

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
| `CURRENT` names an existing run (product-folder targets) | `NO_CURRENT_RUN` |
| Evidence parses and has the expected structure | `MALFORMED_EVIDENCE` |
| `signature.key_id` matches a key loaded from the policy | `UNTRUSTED_KEY` |
| Signature is valid under that policy key | `SIGNATURE_INVALID` |
| `payload.product.name` equals `product_name` | `WRONG_PRODUCT` |
| `artifacts.contract_sha256` is in `approved_contract_sha256` | `CONTRACT_NOT_APPROVED` |
| The data file and the sidecar can each be read and fingerprinted | `DATA_UNREADABLE` |
| Recomputed output fingerprint equals the signed one | `OUTPUT_DIGEST_MISMATCH` |
| Recomputed sidecar fingerprint equals the signed one | `PROVENANCE_DIGEST_MISMATCH` |
| Static checks passed (if required) | `STATIC_CHECKS_FAILED` |
| Fuzz checks passed (if required) | `FUZZ_CHECKS_FAILED` |
| All input checks passed | `INPUT_CHECK_FAILED` |
| All invariants passed (if required) | `INVARIANT_FAILED` |
| Each required invariant ID is present and passed | `MISSING_REQUIRED_INVARIANT` or `INVARIANT_FAILED` |
| Provenance mode is `tuple_level` (if required) | `PROVENANCE_NOT_TUPLE_LEVEL` |
| Evidence is at most `max_age_hours` old and no more than 5 minutes in the future | `EVIDENCE_TOO_OLD` or `EVIDENCE_FROM_FUTURE` |

A check marked "(if required)" that the policy does not require is left out of
the report, not listed as passed. Every evidence file names a sidecar, so the
verifier always reads it. It looks for the sidecar beside the data file, as
`<stem>.provenance.parquet`, and does not use `artifacts.provenance.path` or
compare the data file's name with `artifacts.output.path`. It compares
fingerprints, not row counts. Both freshness bounds include their limit:
evidence exactly `max_age_hours` old passes.

**`replay(contract_path, evidence_path, policy_path, input_overrides=None, sql_path=None, run_fuzzer=False, accept_tolerance=None) -> ReplayReport`.**

1.  Verify the evidence signature, product and contract approval exactly as
    `verify` does.
2.  Load the contract. Its fingerprint and the SQL's raw fingerprint must equal
    the evidence's.
3.  Read the inputs (paths from the contract, or `--input name=path`
    overrides). Each input fingerprint must equal the evidence's.
4.  Re-run the static checks, the input checks, the SQL, the invariants and the
    provenance query exactly as `run` does, but write nothing to any publish
    folder. With `--fuzz`, re-run the fuzzer with the recorded seed, case count
    and shrink cap.
5.  Compare the output and provenance fingerprints, the static result and each
    check result with the evidence. A check that fails in the replay is a
    difference, whatever the evidence records.
6.  Fingerprint the published output and sidecar in the evidence file's
    folder, at `artifacts.output.path` and `artifacts.provenance.path`, through
    the same code as `verify`, and compare each with the signed fingerprint.

A published file that is missing, cannot be read or does not match the signed
fingerprint is a difference that no tolerance accepts. When the replay's output
fingerprint differs from the signed one and the published output matches it,
replay joins the two outputs on grain, checks that every non-float cell is
equal and computes the relative differences of the float cells. Differing
columns, a missing row or a grain shared by two rows is a difference that no
tolerance accepts. Replay thus checks the producer's claim and the published
files beside the evidence, but not the policy's `requirements` or the
evidence's age; a consumer runs `verify` for those. The outcome is one of:

*   `rejected`: the signature, product or contract-approval check failed;
    nothing ran.
*   `reproduced`: the replay's own checks all passed, and its fingerprints
    and check results match the evidence exactly, as do the fingerprints of
    the published files.
*   `reproduced_within_tolerance`: only when `accept_tolerance` is set, every
    difference is between two finite floats and the largest relative difference
    is at most `accept_tolerance`.
*   `not_reproduced`: anything else. The report lists every difference and,
    when all of them are between finite floats, the largest relative
    difference, so the consumer can see whether opting in would help.
*   `inconclusive`: the DuckDB version differs from the evidence, or the
    Hypothesis version differs when replay re-runs the fuzzer. The comparison
    still runs and is shown.

Exit 0 for `reproduced` and `reproduced_within_tolerance`, 1 otherwise. Without
`--accept-tolerance`, only an exact match passes. The report also shows both
versions and the recorded git commit and dirty flag, if any, so the consumer
can find the SQL in history. A `rejected` report has neither. Evidence that
cannot be read or parsed raises `MalformedEvidence`; it is not `rejected`.

**`trace_output_row(published_dir, product_name, grain_filter, raw_input_paths=None, run_id=None, max_raw_rows=100, contract_path=None) -> TraceResult`.**
Resolves `CURRENT` unless `run_id` is given. Before tracing, it fingerprints
the run's output and sidecar and compares them with the evidence; on a mismatch
it raises `TraceError`, which points to `verielt verify`. It checks no
signature, so a consumer who does not trust the data runs `verify` first. It
then finds the output row matching `grain_filter` and reads its `_prov_*` lists
from the sidecar. Without `contract_path`, the result holds only that row and
the source IDs. With it, the contract's fingerprint must equal the evidence's
`contract_sha256`, each input's grain comes from the contract, and each raw
file is the contract's input path unless `raw_input_paths` names another. The
result then holds the matching raw rows, ordered by source ID (at most
`max_raw_rows` per input, 100 by default), and the total count.
`raw_input_paths` without a contract raises `TraceError`. Each raw file is
fingerprinted and compared with the evidence. On a mismatch the rows are still
returned, and the input is listed as changed since the run.

**`render_card(target, policy_path, out_path, evidence_path=None, now=None)`.**
Runs `verify_dataset` on the same target and writes one HTML file with inline
CSS and no scripts. It shows: the product name, version and verification
result, with any failed checks; the time it ran and the run ID; each runtime
invariant's description, left side, right side, difference, tolerance and
result; input row counts and fingerprints; the input checks, in their own
table; static and fuzz summaries; the signing key ID; the SHA-256 of the
evidence file; the git commit and dirty flag, when recorded; and the
`verielt verify` command that re-checks the data. A fixed line states that the
page is a summary of signed evidence and is not proof on its own, since anyone
can edit an HTML file. When the `key` or `signature` check failed, that line
says instead that nobody the policy trusts signed the evidence, so each result
is only a claim; the key ID is marked "not trusted", and each result reads
"claimed to pass" or "claimed to fail" in place of "passed" or "failed". A check that records `observed` and `expected` instead
of two sides shows them in the side columns, and a missing value shows as a
dash. When the evidence cannot be read, the page shows only the unverified
badge and the failed checks. `report` therefore takes the data as well as the
evidence; `first-draft.md`'s `report` took only the evidence and could not
check the data's fingerprint.

### CLI (`cli.py`)

| Command | Does | Exit |
| --- | --- | --- |
| `verielt init-keys --out DIR` | Writes a key pair; prints the key ID. | 0, or 1 if the files exist or cannot be written |
| `verielt init-policy --product NAME --contract CONTRACT --key PUB --out FILE` | Writes a policy that trusts the key and pins the contract's current fingerprint, with `first-draft.md`'s default requirements, except that every invariant in the contract is required. | 0 written, 1 error |
| `verielt check CONTRACT [--sql FILE] [--fuzz-cases N] [--seed S]` | Static checks, then the fuzzer; prints violations and the witness tables with `rich`. | 0 pass, 1 fail |
| `verielt run CONTRACT --publish-dir DIR --key KEY [--sql FILE] [--no-fuzz]` | Full write-audit-publish; prints the run folder or the failure. | 0 published, 1 blocked |
| `verielt verify TARGET [--evidence FILE] --policy POLICY` | Consumer check; prints each check and reason code. | 0 verified, 1 rejected |
| `verielt replay CONTRACT --evidence FILE --policy POLICY [--sql FILE] [--input NAME=PATH ...] [--fuzz] [--accept-tolerance REL]` | Re-runs the pipeline, compares with the evidence and checks the published files beside it. | 0 reproduced, 1 otherwise |
| `verielt trace DIR PRODUCT --where COL=VALUE [--where ...] [--contract CONTRACT] [--raw NAME=PATH ...] [--run ID]` | Source row IDs for one output row, plus raw rows with `--contract`; the `--where` values must cover the output grain. | 0 found, 1 not found or error |
| `verielt report TARGET [--evidence FILE] --policy POLICY --out FILE` | Writes the HTML card and prints whether the data verified. | 0 written, verified or not; 1 error |

Typer's own exit code 2 marks command-line usage errors in every command.
Among them are a `NAME=PATH` or `COL=VALUE` without `=`, a name given twice in
`--where`, `--raw` or `--input`, and `--fuzz-cases` below 1.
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
    The default of 500 stays. On `buggy_fanout.sql` at 50 cases over seeds 0
    to 199, the fuzzer finds the bug in 199 of 200 seeds. Shrinking takes 39
    to 84 runs (58 at seed 42), so the cap never binds. Every witness has 3
    rows, one order and two refunds. A run takes a median of 1.12 seconds and
    at most 1.82.
*   **Q15 – Replay tolerance:** exact match only, unless the consumer passes
    `--accept-tolerance`.
*   **Q16 – Nullable grain columns:** the loader refuses them, as SQL refuses
    a NULL primary key. A grain column that leaves `nullable` unset loads as
    `nullable: false`. Without this rule, a NULL key passed the input checks
    and dropped its row from a provenance list.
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
No package, test or example files exist yet; every file below is new. In the
build order, `#N` means entry N under Target Files, which gives the full path;
`#5a` and `#7a` are entries added between existing numbers.

### Build order

Each work package ends with its tests passing. A package that adds to a file
an earlier package created says so in brackets.

| Package | Files | Depends on | Done when |
| --- | --- | --- | --- |
| WP-0 Scaffold, contracts, keys, example | #1–#3; #5 (WP-0 exports); #5a; #7; #7a; #8; #9–#13; #18 (empty); #23; #24 (`generate_keypair` only); #25; #28; #39–#47 (example generator, contract, ODCS file, six SQL files); #48 (WP-0 fixtures); #49 | none | `test_contracts.py` passes |
| WP-1 Static checks | #14–#17; #5 (adds `check_sql`); #50 | WP-0 | `test_semantic_checker.py` passes |
| WP-2 Checks and fuzzer | #19–#22; #18 (adds its exports); #5 (adds `fuzz`); #51; #52 | WP-0 | `test_input_checks_invariants.py` and `test_fuzzer.py` pass; shrink cap set |
| WP-3 Fingerprints and layout | #26; #29; #24 (adds `compute_table_digest`); #53 | WP-0 | `test_hashing_attestation.py` passes |
| WP-4 Provenance | #27; #54 | WP-0, WP-1 | `test_provenance.py` passes |
| WP-5 Runner | #30; #5 (adds `run_pipeline`); #10 (adds the product-name check); #29 (adds the name rule, the flushes and a pointer file per run); #48 (adds `published` and `BAD_PRODUCT_NAMES`); #49 and #53 (add their tests); #55 | WP-1 to WP-4 | `test_wap_runner.py` passes |
| WP-6 Consumer tools | #31–#36; #5 (adds the four consumer functions); #48 (adds `resign_evidence`); #56–#58 | WP-3, WP-5 | `test_consumer_verifier.py`, `test_replay.py`, `test_trace_report.py` pass |
| WP-7 CLI, docs, end-to-end | #4; #6; #37; #38; #59 | all | the whole Verification Plan passes |

WP-1, WP-2 and WP-3 can run in parallel after WP-0. In WP-2, write the fan-out
fuzzer test first. It measures whether the default shrink cap of 500 gets the
witness to 4 rows (Q14) and sets the default before anything depends on it.
If 500 is not enough, raise the cap in steps of 500, up to 2,000, and keep the
smallest cap that reaches 4 rows. If that cap makes the `perf` test take more
than 2 seconds, keep the largest cap that stays under 2 seconds, change the
witness-size test to the size that cap reaches, and record both numbers under
Q14. WP-2 found 500 enough, and Q14 gives the numbers.

**Import rules.** A module imports only from its own layer or a lower one:
(1) `errors`, `results`, `evidence`; (2) `contracts`, `runtime.engine`,
`runtime.attestation`, `runtime.hashing`, `runtime.layout`; (3)
`static_analysis`, `verification`, `runtime.provenance`; (4)
`runtime.wap_runner`; (5) `consumer`; (6) `cli` and the package root. A
subpackage `__init__.py` re-exports only from layers 1–3, except
`consumer/__init__.py`, which re-exports the four functions of its own modules
(#31); no module inside
the package imports from the root `verielt` namespace, so no import cycle can
form. The root `__init__.py` imports the whole public API, so importing any
submodule also loads the rest of the package; that costs load time, not
correctness.

**Where this plan departs from the Technical Plan.** The plan wins in these
places: every evidence field is always present, with `null` where a value
does not apply, so `fallback_reason` is `null` for a tuple-level run instead
of left out; an error while running the provenance query fails the audit, as
the "Fail closed" rule requires.

### Target Files to Create/Modify

#### 1. `./pyproject.toml` (Create)

*   **Type / Scope**: Build configuration.
*   **Proposed Changes**: Package `verielt` 0.1.0, `requires-python >= 3.12`,
    built with hatchling from `src/`, with `src/verielt/templates/*.j2`
    included as package data. Runtime dependencies: `duckdb>=1.1`,
    `sqlglot>=30`, `pydantic>=2.8`, `pyyaml>=6.0`, `pyarrow>=17.0`,
    `cryptography>=43.0`, `hypothesis>=6.100`, `typer>=0.12`, `rich>=13.0`,
    `jinja2>=3.1`. Hypothesis is a runtime dependency, not a dev one, because
    `check` and `run` use it. Dev group: `pytest`, `ruff`, `mypy`,
    `types-PyYAML`. Console script `verielt = verielt.cli:app`. Tool settings:
    ruff (line length 100; rule sets E, F, I, B, UP); mypy `strict = true`
    with `ignore_missing_imports` only for `pyarrow.*`; pytest
    `testpaths = ["tests"]` and a `perf` marker.

#### 2. `./uv.lock` (Create, generated)

*   **Type / Scope**: Dependency lock file, produced by `uv lock`.
*   **Proposed Changes**: Pins exact versions for every install made with
    `uv sync`, so tests and producer runs use the same libraries on every
    machine. Replay compares only the DuckDB version, and the Hypothesis
    version when it re-runs the fuzzer; a consumer's own install need not
    match the lock file.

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
*   **Proposed Changes**: `__version__ = "0.1.0"` and the public API, each name
    added by the work package that builds it: `load_contract`, `load_policy`,
    `write_policy`, `generate_keypair` (WP-0); `check_sql` (WP-1); `fuzz`
    (WP-2); `run_pipeline` (WP-5); `verify_dataset`, `replay`,
    `trace_output_row`, `render_card` (WP-6).

#### 5a. `./src/verielt/py.typed` (Create)

*   **Type / Scope**: Typing marker.
*   **Proposed Changes**: An empty file (PEP 561), so `mypy` in projects that
    use verielt reads its type hints. Hatchling ships it with the package.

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
    where `kind` is one of `input_schema`, `input_grain`, `input_not_null`,
    `relationship`, `row_check`, `assumption`, `output_grain`,
    `output_not_null`, `output_types`, `conservation`, `assertion`,
    `row_preservation`, `reference_equivalence`, `provenance`. `lhs`, `rhs`,
    `delta` and `tolerance` are `float | None`; `observed` and `expected` are
    `int | float | str | bool | None`; `error` is `str | None`. A field that
    does not apply is `None`. Built-in checks have fixed IDs:
    `input_schema:<input>`, `input_grain:<input>`, `input_not_null:<input>`,
    `relationship:<input>:<n>` (n counts that input's relationships from 0),
    `output_grain`, `output_not_null`, `output_types` and `provenance`.
    Per-row checks, assumptions and invariants use their contract IDs.
    `CounterexampleWitness(inputs: dict[str, list[dict]], output: list[dict], failures: list[CheckResult])`;
    `FuzzResult(passed, engine, engine_version, seed, num_cases, examples_run, discarded, checked, max_shrink_runs, shrink_runs, witness)`.

#### 7a. `./src/verielt/errors.py` (Create)

*   **Type / Scope**: Error types.
*   **Proposed Changes**: `VerieltError(Exception)` and its subclasses
    `ContractError`, `PolicyError`, `MalformedEvidence`, `KeyFileError` (a key
    file that is missing, unreadable, not Ed25519, would be overwritten or
    cannot be written) and `TraceError` (see #34). Library functions raise only
    these for problems in the user's files or arguments; any other exception is
    a bug.

#### 8. `./src/verielt/evidence.py` (Create)

*   **Type / Scope**: Evidence file models.
*   **Proposed Changes**: Pydantic models that forbid unknown fields. Every
    field is required; a value that does not apply is `null`, never left out.
    *   `EvidenceBundle(schema_version: Literal["verielt-evidence/v1"], payload: EvidencePayload, signature: SignatureBlock)`.
    *   `SignatureBlock(algorithm: Literal["Ed25519"], key_id, public_key_pem, signature_b64)`.
    *   `EvidencePayload` keeps `docs/first-draft.md` §2.2's fields, except
        that `fuzz_checks` takes the shape below (dropping `cases_tested` and
        `counterexamples`) and `runtime_invariants` items are `CheckResult`s
        (`lhs` and `rhs` replace `lhs_value` and `rhs_value`). Fields:
        *   `run_id` (UUIDv4); `timestamp_utc` (ISO-8601, UTC, whole
            seconds, `Z` suffix); `product: {name, version}` from the
            contract's metadata.
        *   `artifacts`: `contract_sha256`, `sql_raw_sha256`,
            `sql_ast_canonical_sha256`;
            `inputs: dict[str, {row_count, logical_digest_sha256}]`;
            `output: {path, row_count, logical_digest_sha256}`;
            `provenance: {mode, path, logical_digest_sha256, fallback_reason}`.
            Paths are file names in the evidence file's folder.
        *   `static_checks: StaticCheckResult`.
        *   `fuzz_checks`:
            `{passed, engine, engine_version, seed, num_cases, examples_run, discarded, checked, max_shrink_runs, shrink_runs}`,
            or `null` when the run used `--no-fuzz`. A published run never
            has a witness, so none is stored.
        *   `input_checks: list[CheckResult]`.
        *   `runtime_invariants: list[CheckResult]`: the contract's
            invariants, then the three always-run output checks, then
            `provenance`.
        *   `execution_env`:
            `{verielt_version, duckdb_version, sqlglot_version, python_version, threads, git_commit, git_dirty}`.
        *   `proofs` (always an empty list in v1).
    *   `FailedRun(schema_version: Literal["verielt-failed-run/v1"], run_id, timestamp_utc, product, stage, input_checks, runtime_invariants, error)`
        is the unsigned `failed_evidence.json`. `stage` is `input_checks`,
        `transformation`, `invariants`, `provenance` or `exception`; `error`
        holds the exception type and message when `stage` is `exception`.
    *   `canonical_payload_bytes(data: Mapping[str, Any]) -> bytes` holds the
        one `json.dumps` call from Layer 3b and takes plain JSON data. The
        signer passes `payload.model_dump(mode="json")`; the verifier passes
        the raw `payload` object from `json.loads` of the file, so model
        defaults and type coercion cannot change the bytes; `fingerprint.py`
        passes the resolved contract.
    *   `load_evidence(path) -> tuple[EvidenceBundle, dict]` returns the
        validated bundle and the raw `payload` dict. It raises
        `MalformedEvidence` on a missing file or any parse or schema error,
        including an unknown `schema_version` and JSON nested too deeply to
        parse.

#### 9. `./src/verielt/contracts/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `load_contract`, `load_policy` and the
    models.

#### 10. `./src/verielt/contracts/models.py` (Create)

*   **Type / Scope**: Contract and policy models.
*   **Proposed Changes**: Pydantic models; every one forbids unknown fields, so
    typos and the removed `require_valid_signature` field fail at load.
    *   `DataProductContract(apiVersion: Literal["verielt/v1"], kind: Literal["DataProductContract"], metadata: MetadataSpec, inputs: dict[str, TableSpec], assumptions: list[AssumptionSpec] = [], transformation: TransformationSpec, output: OutputSpec, invariants: list[InvariantSpec])`.
    *   `MetadataSpec(name, version, owner, description: str | None = None)`.
        `name` must pass `is_product_name` from `runtime/layout.py` (#29),
        so `layout.py` holds the only copy of the product-name rule.
    *   `TableSpec(path, grain: list[str] | None = None, columns: dict[str, ColumnSpec], odcs: OdcsRef | None = None, relationships: list[RelationshipSpec] = [], checks: list[RowCheckSpec] = [])`;
        `OutputSpec` is the same without `path`, `relationships` and `checks`.
    *   `ColumnSpec(type: str | None, nullable: bool | None, unit: str | None, unit_column: str | None, additivity: Literal["additive", "semi_additive", "non_additive"] | None, converts: ConvertsSpec | None)`;
        `type` may be omitted only for a column imported from ODCS, and
        `nullable` only for such a column or a grain column (#12).
        `ConvertsSpec(unit_column, to)`.
    *   `OdcsRef(path, schema_name: str | None = Field(None, alias="schema"))`,
        so the field does not shadow `BaseModel.schema`.
    *   `RelationshipSpec(columns: list[str], references: ReferencesSpec, cardinality: Literal["many_to_one", "one_to_one"])`;
        `ReferencesSpec(input, columns: list[str])`.
    *   `RowCheckSpec(id, sql, description: str | None = None)`;
        `AssumptionSpec(id, description, sql)`.
    *   `TransformationSpec(dialect: Literal["duckdb"], sql_path, allow_fanout: bool = False, allow_mixed_units: bool = False)`.
    *   `InvariantSpec`, a union on `type`:
        `ConservationSpec(id, description, lhs, rhs, tolerance: float)`,
        `AssertionSpec(id, description, sql, expected: int | float | str | bool)`,
        `RowPreservationSpec(id, description, input, relation: Literal["eq", "le", "ge"])`,
        `ReferenceEquivalenceSpec(id, description, reference_sql_path, tolerance: float)`.
        Tolerances are absolute.
    *   `ConsumerTrustPolicy(apiVersion: Literal["verielt/v1"], kind: Literal["ConsumerTrustPolicy"], product_name, approved_contract_sha256: list[str], trusted_keys: list[TrustedKey], requirements: Requirements)`;
        `TrustedKey(key_id, public_key_path)`.
    *   `Requirements(require_static_checks_passed: bool = True, require_fuzz_checks_passed: bool = False, require_all_invariants_passed: bool = True, required_invariant_ids: list[str] = [], require_tuple_provenance: bool = True, max_age_hours: float = 24)`:
        `first-draft.md` §2.3's defaults, minus `require_valid_signature`.

    Field validators cover single-field rules: additivity values, `unit` versus
    `unit_column`, identifier names, the product name, `apiVersion` and
    `kind`. Rules that span tables run in `loader.py` after ODCS columns are
    merged.

#### 11. `./src/verielt/contracts/odcs.py` (Create)

*   **Type / Scope**: ODCS import.
*   **Proposed Changes**:
    `load_odcs_table(path, schema_name) -> ImportedTable(columns: dict[str, ColumnSpec], grain: list[str])`.
    Reads an ODCS v3 YAML file (`apiVersion` starting with `v3.`,
    `kind: DataContract`), selects the `schema[]` entry, and maps each property
    by the rules in Layer 1. Raises `ContractError` naming the file and
    property for an unknown logical type, a missing schema name when several
    exist, or a file that is not ODCS v3. The grain is the
    `primaryKey: true` properties, ordered by `primaryKeyPosition` (file
    order where it is missing).

#### 12. `./src/verielt/contracts/loader.py` (Create)

*   **Type / Scope**: Contract and policy loading.
*   **Proposed Changes**:
    `load_contract(path, sql_override=None) -> LoadedContract(spec, base_dir, sql_path, sql_bytes, sql_text, reference_sql: dict[str, str], fingerprint)`.
    Reads YAML, resolves paths, merges ODCS imports (conflicts are errors),
    runs the cross-table load rules from Layer 1, reads the SQL files and
    computes the fingerprint. Type names are compared after
    `engine.normalize_type` (#25), for ODCS conflicts and relationship types
    alike. Load also fails on an ID that is not a plain identifier, or that
    equals a built-in check ID (`output_grain`, `output_not_null`,
    `output_types`, `provenance`). After ODCS columns are merged, every input
    and the output must have a non-empty grain, and each grain column that
    leaves `nullable` unset gets `nullable: false`. Load fails on a grain
    column with `nullable: true`, and names the ODCS file when the value came
    from there. Input names must differ
    ignoring case, since DuckDB identifiers are case-insensitive, and must not
    start with `__`, which verielt's own tables use.
    `load_policy(path) -> LoadedPolicy(spec, keys: dict[str, Ed25519PublicKey])`
    resolves each `public_key_path` against the policy file's folder, loads
    the key, recomputes its `key_id` with `attestation.key_id_for` and fails
    on a mismatch.
    `write_policy(product, contract_path, public_key_path, out_path) -> Path`
    is the `init-policy` logic. It writes a policy with `product_name`, the
    contract's fingerprint as the only approved one, the key, and the
    `Requirements()` defaults, except that `required_invariant_ids` lists
    every invariant ID in the contract. It writes `public_key_path` relative
    to the policy file's folder and refuses to overwrite an existing file. It
    raises `PolicyError` when `product` differs from the contract's
    `metadata.name`, since that policy would reject every run. An `OSError`
    from creating the folder or writing the file becomes `PolicyError`.
    Failures raise `ContractError`, `PolicyError` or `KeyFileError` with the
    file path and the field path in the message.

#### 13. `./src/verielt/contracts/fingerprint.py` (Create)

*   **Type / Scope**: Contract fingerprint.
*   **Proposed Changes**: `contract_fingerprint(spec, base_dir) -> str` as
    defined in Layer 1: canonical JSON (`canonical_payload_bytes`, #8) of the
    resolved contract, with input data paths and the transformation SQL
    removed and each referenced file replaced by `{path, sha256}`.

#### 14. `./src/verielt/static_analysis/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `check_sql`.

#### 15. `./src/verielt/static_analysis/lineage.py` (Create)

*   **Type / Scope**: SQL parsing helpers.
*   **Proposed Changes**: `parse(sql) -> exp.Query`, which raises unless the
    text is exactly one query (the checker turns the error into SEM000);
    `sql_fingerprints(sql_bytes) -> tuple[str, str]` (raw: SHA-256 of the
    bytes as read; canonical: from the UTF-8 text);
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
    emits SEM002 where units clash. Where SEM002 or SEM007 fires, the
    result's unit becomes unknown, so one mistake gives one finding; #45–#47
    rely on this.

#### 17. `./src/verielt/static_analysis/semantic_checker.py` (Create)

*   **Type / Scope**: Static rule engine.
*   **Proposed Changes**:
    `check_sql(contract: DataProductContract, sql) -> StaticCheckResult`.
    Builds the environment from contract inputs, walks scopes from inner to
    outer, and runs SEM001–SEM007 as defined in Layer 2a, honouring
    `allow_fanout` and `allow_mixed_units`. Each rule runs inside a guard that
    turns an exception into a SEM000 finding with the exception text. It
    lowercases identifiers and contract names, since DuckDB ignores case. In a
    chain of joins, each join is checked in both directions for SEM003, with
    the sources joined before it as the left side. A comma join takes its keys
    from equalities in `WHERE`. `GROUP BY` keys match projections by expression
    or position, and `GROUP BY ALL` takes every projection without an
    aggregate. `ROLLUP`, `CUBE` and `GROUPING SETS` give an unknown grain.

#### 18. `./src/verielt/verification/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `fuzz`, `evaluate_invariants`,
    `check_inputs`.

#### 19. `./src/verielt/verification/input_checks.py` (Create)

*   **Type / Scope**: Checks on input data.
*   **Proposed Changes**: Every `contract` argument in `verification` is a
    `LoadedContract` (#12).
    `check_inputs(conn, contract) -> list[CheckResult]`
    runs, per input in relationship order, the schema check, then the grain,
    non-null, relationship and per-row checks, then the multi-input
    assumptions (Layer 2b). The schema check (`input_schema:<input>`) passes
    when every declared column exists and its DuckDB type (`DESCRIBE`)
    equals the declared type after `engine.normalize_type`. Extra columns are
    allowed; nothing is cast. If any schema check fails, the other checks do
    not run and are recorded as failed with the error "input schema check
    failed". A relationship check ignores child rows whose key holds a NULL,
    as SQL foreign keys do. For the fuzzer:
    `drop_rows_failing_row_checks(conn, contract) -> None` (re-registers each
    input as the rows that pass every per-row check, then drops child rows whose
    parent is gone, in relationship order, all through `run_into`, since the
    connection has no base tables to delete from) and
    `broken_assumption(conn, contract) -> str | None` (the ID of the first
    assumption that fails, in contract order, or `None` when all hold). In
    `check_inputs`, every query error becomes a failed `CheckResult` with the
    error text. The two fuzzer
    helpers raise `ContractError` instead, since a discard on error would let
    a broken assumption pass every run. A count query must return an integer.
    The shared `Check` type, which `invariants.py` also uses, lives here.

#### 20. `./src/verielt/verification/invariants.py` (Create)

*   **Type / Scope**: Invariant evaluation.
*   **Proposed Changes**: `evaluate_invariants(conn, contract) -> list[CheckResult]`
    with the four declared types and the three always-run output checks.
    Output types are compared after normalising contract type names through
    DuckDB (`engine.normalize_type`), so `FLOAT8` and `DOUBLE` match.
    `__output__` is a view over the Arrow result, so its types are the ones
    Arrow carries; `normalize_type` puts declared types through the same round
    trip, so the two compare like for like. NULL and non-finite values fail,
    as Layer 2b states. `assertion` needs one row with one column, and passes
    when that value equals `expected`: numbers compare as numbers (`0` equals
    `0.0`, but `FALSE` does not equal `0`); strings and booleans compare
    exactly; other types compare by their text.

#### 21. `./src/verielt/verification/strategies.py` (Create)

*   **Type / Scope**: Hypothesis strategies.
*   **Proposed Changes**:
    `database_strategy(contract) -> SearchStrategy[dict[str, list[dict]]]`
    per Layer 2b, fuzzer step 1: inputs in relationship order, 15 slots per
    input, grain-unique rows, child keys copied from a parent row, NULL only
    where the column is nullable. Load makes every grain column non-null
    (#12), so neither a grain column nor a child key ever holds NULL. Slots
    depart from a list of 0 to 15 rows.
    Hypothesis 6.170 removes at most five neighbouring choices in one shrink
    step, too few to delete a row of several columns, and deleting a parent
    row would shift the index each child row holds. One changed choice
    empties a slot and moves nothing. Each numeric type also draws the whole
    numbers −10 to 10 within its bounds, listed first so a witness shrinks to
    them. A per-row check `column > n`, `>=`, `<` or `<=`, with the number on
    either side, narrows that column's bounds. A check that leaves no value
    raises `ContractError` before fuzzing starts. Every value is finite:
    *   DOUBLE: `floats(-1e6, 1e6, allow_nan=False, allow_infinity=False)`,
        mixed with the pool 0.0, −0.01, 1e-9 and 1e6. A `converts` column (a
        rate) draws instead from `floats(1e-6, 100)` and the pool 1e-6, 1.0
        and 100.
    *   DECIMAL(p, s): `decimals(places=s, allow_nan=False, allow_infinity=False)`
        within ±min(1e6, 10^(p−s) − 10^−s). Plain `DECIMAL` means DuckDB's
        default, DECIMAL(18, 3).
    *   INTEGER and BIGINT: `integers(-1_000_000, 1_000_000)`.
    *   VARCHAR: `text(alphabet="abcdefghij0123456789", min_size=1, max_size=6)`;
        a `unit_column` column draws from `USD`, `EUR` and `BRL`.
    *   DATE: 2026-10-01, 2026-10-02 and 2026-10-03. TIMESTAMP: midnight and
        noon on those dates.
    *   BOOLEAN: `booleans()`.

    These bounds keep the product of an amount and a rate below 1e8, so float
    rounding in sums of up to 15 rows stays below 1e-5, and an absolute
    tolerance of 0.01 cannot fail correct SQL on generated data. Any other
    column type raises `ContractError` when fuzzing starts, so the fuzzer
    never starts with a column type that has no value strategy.

#### 22. `./src/verielt/verification/fuzzer.py` (Create)

*   **Type / Scope**: Fuzzer.
*   **Proposed Changes**:
    `fuzz(contract, sql, num_cases=50, seed=42, max_shrink_runs=500) -> FuzzResult`.
    Opens one connection and locks it down. SQL that is not one `SELECT`
    raises `ContractError`. `fuzz` calls `build_tables` once, with no rows, to
    read each input's Arrow schema. `_run_case` then runs one example: it
    builds typed tables with `pa.Table.from_pylist` against those schemas,
    registers them with `load_tables`, applies per-row deletions, discards on
    broken assumptions, and runs the SQL and the checks. This departs from
    calling `build_tables` per case, which opens a DuckDB connection each time,
    about 10 ms and half the cost of a case. A test checks that both paths
    type a case the same way.
    *   **Forced cases** run first, through the cache below: every input empty;
        then, for each input in relationship order, that input empty, every
        input that references it (directly or through others) empty, and
        every other input holding one row. That row holds VARCHAR `"a"`,
        INTEGER and BIGINT `1`, DOUBLE `1.0`, DECIMAL `1.0` or its largest
        value if smaller, BOOLEAN `true`, DATE `2026-10-01`, TIMESTAMP
        `2026-10-01 00:00:00` and, in a `unit_column`, `"USD"`; child key
        columns copy the parent's row. Forced values ignore the narrowing in
        #21. Identical databases run once. A forced case that fails becomes the
        witness at once: `find` is not called and `shrink_runs` is 0. Forced
        cases count toward `examples_run`, toward `discarded` when an
        assumption rejects them, and toward `checked` otherwise. Unless one
        fails, they all run, so `checked` can exceed a smaller `num_cases`.
    *   **Search.** `hypothesis.find` gets the Layer 2b settings,
        `random=random.Random(seed)`, and a condition that wraps `_run_case`
        with a cache, the shrink cap and a stop. The cache keys each example
        by `json.dumps(example, sort_keys=True, default=str)`. A key seen before
        returns its stored result without running anything and is not a
        shrink run. After the first failure each new key counts as one shrink
        run; once `max_shrink_runs` new keys have run, a new key returns false
        without running anything and is not stored. Before `find` returns,
        Hypothesis replays the example it chose; that example always ran
        before, so the cache answers true and `find` returns instead of
        raising `FlakyFailure`. Until a case fails or raises an error, each
        call first checks whether `checked` has reached `num_cases`, and if
        so raises `_Enough`, a `BaseException`, without running anything.
        Hypothesis lets it through, as it does `KeyboardInterrupt`, and `fuzz`
        reads it as a pass. After an error, such as an assumption that cannot
        run, the stop is off, so `find` shrinks the error and raises it. No
        database ever gets two different answers, which Hypothesis needs when
        it re-runs a case.
    *   **No database checked.** `_run_case` names the assumption that
        discarded a case, and the search counts the discards for each
        assumption. After the forced cases and `find`, if `checked` is 0,
        `fuzz` raises `ContractError` with the message
        `assumptions discarded all <n> generated databases, so the fuzzer checked none (<id> discarded <count>, ...)`,
        largest count first. A failing example always reached the SQL, so
        such a run has no witness. `blocked_fuzz` does not fit. It blames
        the SQL, and a failed `FuzzResult` needs a witness.
    *   **Witness.** `_run_case` runs once more, without the cap, on the
        returned example, to collect the rows and the failing checks. This
        run does not count toward `examples_run`.

#### 23. `./src/verielt/verification/protocols.py` (Create)

*   **Type / Scope**: Extension interfaces.
*   **Proposed Changes**: `FormalVerifier` and `ProofBackend` as
    `typing.Protocol`, plus `FormalResult` and `ProofArtifact`, as in
    "Interfaces for later versions". No implementations.

#### 24. `./src/verielt/runtime/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `generate_keypair` (WP-0) and
    `compute_table_digest` (WP-3). It does not re-export `run_pipeline`, so
    importing any runtime module never loads the runner (see Import rules).

#### 25. `./src/verielt/runtime/engine.py` (Create)

*   **Type / Scope**: The only module that opens DuckDB.
*   **Proposed Changes**: `connect() -> DuckDBPyConnection` (in-memory,
    `threads = 1`, `TimeZone = 'UTC'`, Python replacement scans, extension
    auto-install and auto-load off).
    `load_tables(conn, tables: Mapping[str, pa.Table])` registers each Arrow
    table as a view named after its input.
    `build_tables(contract, rows) -> dict[str, pa.Table]` builds typed Arrow
    tables for the fuzzer on its own connection, where `create_tables` and
    `insert_rows` create typed tables and fill them with parameter-bound
    inserts. `lock_down(conn)` turns external access off and locks the
    configuration; every caller runs it after loading inputs and before any
    contract SQL. `run_into(conn, sql, table)` runs a query and registers its
    Arrow result as a view named `table`. `check_contract_sql(conn, sql)`
    raises unless the connection is locked down, holds no base tables, and
    DuckDB's parser (`conn.extract_statements`) finds exactly one `SELECT`
    statement. `run_into` calls it. So does `query(conn, sql) -> list[tuple]`,
    which then returns every row, for checks that need values rather than a
    view. Every later function that runs contract SQL (checks, assumptions,
    invariants, reference SQL) goes through one of the two.
    `fetch_arrow(conn, table) -> pa.Table`. `normalize_type(name) -> str`
    returns the type as DuckDB reports it after an Arrow round trip, the form
    inputs, outputs and published files carry (`FLOAT8` gives `DOUBLE`,
    `HUGEINT` gives `DECIMAL(38,0)`), on its own locked-down in-memory
    connection, and raises `ContractError` for an unknown type. It first
    checks `name` against `^[A-Za-z][A-Za-z0-9_ ]*(\([0-9, ]+\))?(\[\])?$`, so
    a contract's type string never reaches SQL unchecked, and `create_tables`
    writes only normalized types.
    `column_types(conn, table) -> dict[str, str]` reads `DESCRIBE <table>`.

#### 26. `./src/verielt/runtime/hashing.py` (Create)

*   **Type / Scope**: Table fingerprints.
*   **Proposed Changes**: `read_parquet(path) -> pa.Table` is the one Parquet
    reader: `pyarrow.parquet.read_table(path, use_threads=False, use_pandas_metadata=False)`.
    It turns `OSError` and `ArrowException` into `VerieltError`.
    `table_digest(table) -> tuple[int, str]` implements Layer 3b's type
    folding, cell encoding and sorted row hashes, with these byte-level
    choices. Every length and count is 8-byte big-endian. The schema header
    is the column count, then, for each column sorted by name, its name and
    its folded type string, each as a length followed by UTF-8 bytes. The
    type string is pyarrow's `str()` of the folded type, except that lists
    are written `list<inner>`. A pyarrow release that changed that text would
    change every fingerprint. `test_fingerprint_format_is_stable` pins one.
    Floats keep their width (4 or 8 bytes); NaN is written as `0x7FC00000` or
    `0x7FF8000000000000`. Timestamps carry as many fraction digits as their
    unit (0, 3, 6 or 9); zoned ones are converted to UTC and end in `Z`.
    DuckDB writes `TIMESTAMP_S` to Parquet in microseconds, so timestamps in
    seconds written by DuckDB and by pyarrow get different headers. Any other type,
    such as time, duration, half float, struct or map, and any date or
    timestamp outside years 1 to 9999, raises `VerieltError`, so the
    fingerprint fails closed. The result is SHA-256 of the header followed by
    the sorted 32-byte raw row hashes.
    `compute_table_digest(path)` reads then hashes. The runner hashes inputs
    with `table_digest(read_parquet(path))` and loads that same Arrow table
    into DuckDB.

#### 27. `./src/verielt/runtime/provenance.py` (Create)

*   **Type / Scope**: Row-level provenance.
*   **Proposed Changes**:
    `rewrite_for_provenance(sql, contract, input_columns=None) -> Rewritten(sql, columns) | Fallback(reason)`
    applies the Layer 3a rules using the lineage scope helpers. A query with
    aggregates and no `GROUP BY` counts as one group, so each `_prov_t`
    merges every row's list. `input_columns` maps each input to its column
    names in DuckDB's order, for star expansion. It defaults to the
    contract's columns, whose order can differ from DuckDB's and which can
    miss columns, since the schema check allows undeclared ones.
    `Rewritten.columns` maps each input the query reads to the result column
    that holds its list. `Rewritten.sql` changes on every call, since those
    names carry the per-run suffix. A construct the rewriter refuses gives
    the reason `row-level provenance does not support <construct>`; any
    other exception gives its type and text.
    `source_row_id(alias, grain) -> exp.Expr` builds `_src_rid`:
    `CAST(c AS VARCHAR)` for a one-column grain, and
    `CAST(to_json([CAST(c1 AS VARCHAR), CAST(c2 AS VARCHAR), ...]) AS VARCHAR)`
    for more, since a DuckDB list needs one element type and every list is
    `VARCHAR[]`. The tracer calls the same function.
    `capture_provenance(conn, sql, contract) -> ProvenanceResult(fallback_reason, table, inputs, check)`
    reads each input's columns with `DESCRIBE`, so every contract input must
    be registered on `conn`; a missing one raises a DuckDB error. It fails
    the check on a NULL grain value in an input the query reads. It then
    runs the rewritten query into `__prov__` and requires the last columns
    to be the list columns the rewrite made, as `VARCHAR[]`, once each. A
    view renames a repeated column (`p`, `p_1`) while `SELECT p` still reads
    the first copy, so a copy of a list column would show there. It runs
    the Layer 3a row check against `__output__`, then replaces `__prov__`
    with the sidecar, which holds the grain columns and, for each contract
    input, `coalesce(_prov_t, [])` so an unmatched outer-join row holds an
    empty list, or `[]` when the query does not read that input. `check` is
    the `provenance` `CheckResult`, with `tolerance` set and `observed` the
    count of unmatched rows. It fails, with the error text or that count,
    when a traced grain value is NULL, the rewritten query errors, the list
    columns are wrong or the rows differ, and the audit then fails. The row
    check replaces the planned grain-key check, which a copy that kept the
    keys but changed other cells would pass. `mode` is a property,
    `tuple_level` when `fallback_reason` is `None` and
    `table_level_fallback` otherwise, so the two cannot disagree. `inputs`
    is the contract's input names in order, in both modes. `table` is the
    sidecar. It is `None` when the check fails before the sidecar is built,
    and present when only the row check fails. On a fallback, `table` has one
    column, `input` (VARCHAR), with one row per contract input, and `check`
    passes.

#### 28. `./src/verielt/runtime/attestation.py` (Create)

*   **Type / Scope**: Keys and signatures.
*   **Proposed Changes**:
    `generate_keypair(out_dir) -> KeyInfo(key_id, private_path, public_path)`
    refuses to overwrite (`KeyFileError`) and writes the private key with
    mode 0600. An `OSError` from creating the folder or writing a key becomes
    `KeyFileError`.
    `load_private_key`, `load_public_key`,
    `key_id_for(public_key) -> str` (SHA-256 of the raw bytes).
    `sign_payload(payload, private_key) -> EvidenceBundle`.
    `verify_bundle_signature(bundle, public_key, raw_payload) -> bool` checks
    the signature over `canonical_payload_bytes(raw_payload)`, the payload as
    read from the file (#8), and returns false on any exception.

#### 29. `./src/verielt/runtime/layout.py` (Create)

*   **Type / Scope**: Publish layout.
*   **Proposed Changes**: The Layer 3c layout:
    `product_dir(publish_dir, product) -> Path` raises `VerieltError` when
    `product` breaks the product-name rule, or when the product folder
    resolves anywhere but directly under `publish_dir`, as a symlink can
    make it. `is_product_name` and `PRODUCT_NAME_RULE` hold the rule, 1 to
    128 letters, digits, `.`, `_` or `-`, starting with a letter or digit,
    matched in full. `models.py` checks it at load (#10), and `product_dir`
    checks it again where it builds the folder;
    `new_staging_dir(product_dir) -> tuple[str, Path]`;
    `promote(product_dir, run_id) -> Path` flushes each staged file, in
    sorted order, and then the staging folder with `os.fsync`. It renames
    the folder to `runs/<run_id>/` and flushes `runs/`, which gained the
    entry, and the product folder. It then writes the run ID and a newline
    to `CURRENT.<run_id>.tmp`, flushes it, moves it onto `CURRENT` with
    `os.replace`, and flushes the product folder again. If writing the
    pointer file or the swap raises `OSError`, it deletes the pointer file
    and raises. It returns the run folder.
    `resolve_current(product_dir) -> Path` raises `VerieltError`
    when `CURRENT` is missing or empty, names something other than a UUIDv4,
    or names a missing run folder. Without the UUIDv4 check,
    `../.staging/<run_id>` would resolve to an unpublished run.
    `run_artifacts(run_dir, product) -> ArtifactPaths` gives the three file
    paths in a run folder, for `resolve_target` and the runner (#30).
    `resolve_target(target, evidence_path) -> ArtifactPaths(data, provenance, evidence)`.
    A folder target is a product folder named after the product. An explicit
    `evidence_path` replaces the run's evidence file.
    Any other target is a data file and needs `evidence_path`. For a data file
    `X.parquet`, the sidecar is `X.provenance.parquet` in the same folder. Run
    IDs are UUIDv4 strings.

#### 30. `./src/verielt/runtime/wap_runner.py` (Create)

*   **Type / Scope**: Write-audit-publish orchestration.
*   **Proposed Changes**:
    `run_pipeline(contract_path, publish_dir, private_key_path, *, sql_path=None, run_fuzzer=True, fuzz_cases=50, seed=42, now=None) -> RunResult(status, static, fuzz, run_id, run_dir, staging_dir, input_checks, invariants, provenance_mode, evidence_path, stage, error)`,
    where `status` is `published`, `blocked_static`, `blocked_fuzz` or
    `audit_failed`. For a failed audit, `stage` and `error` repeat
    `failed_evidence.json`, so a caller can say why without reading the
    file. It sets `run_dir` only for a published run and `staging_dir` only
    for a failed audit, since a published run's staging folder has moved.
    `evidence_path` names the signed evidence or `failed_evidence.json`.
    Step 1 loads the contract, the SQL and the private key and takes the
    timestamp before any check runs; a problem there, such as a `now`
    without a time zone, raises `VerieltError`, and nothing is written.
    An `OSError` from building the product folder or the staging folder
    becomes a `VerieltError` that names the product folder.
    `read_inputs(loaded, paths=None) -> tuple[dict[str, pa.Table], dict[str, InputArtifact]]`
    performs step 3's reads and fingerprints. `paths` names a file to read in
    place of the contract's path, by input name; an unknown name raises
    `VerieltError`.
    `audit(loaded, input_tables: Mapping[str, pa.Table], out_dir: Path) -> AuditOutcome(stage, input_checks, invariants, output: OutputArtifact | None, provenance: ProvenanceResult | None, sidecar: ProvenanceArtifact | None)`
    performs steps 4 and 5 of Layer 3c on its own connection (`connect`,
    `load_tables`, `lock_down`) and writes `<product>.parquet` and
    `<product>.provenance.parquet` into `out_dir`. It stops after a failed
    input check without running the SQL; `stage` names the step that failed,
    or is `None` when the audit passed, so there is no `passed` field.
    `output` and `sidecar` are the evidence's own models (#8), built from the
    files read back, so replay compares `output.logical_digest_sha256` and
    `sidecar.logical_digest_sha256`. `run` passes the staging folder and
    `replay` a temporary folder, so both share the audit code. A SQL error
    gives stage `transformation` and leaves `error` as `null`. Each failed
    check holds `transformation SQL failed: <message>`. Any other unexpected
    exception after staging starts is recorded in `failed_evidence.json`
    (`FailedRun`, #8) with stage `exception` and the exception's type and
    message in `error`, and returned as `audit_failed`. An error inside
    `promote` raises instead, since the audit has passed by then and nothing
    that failed can reach `CURRENT`.
    Before signing, `git_state(loaded, contract_path)` records `git_commit`
    (`git rev-parse --verify HEAD` in the SQL file's folder) and `git_dirty`
    for the SQL file, the contract and every file the contract references
    (reference SQL and ODCS files, not input data). A file is dirty when the
    object ID from `git ls-tree --format=%(objectname) HEAD -- <file>`
    differs from `git hash-object --no-filters -- <file>`, so an untracked or
    ignored file, which `HEAD` lacks, is dirty. The SQL's folder may hold a
    `.git` that someone else made, and its config can name commands that
    `git status` runs. So `git_state` never runs `git status`, only commands
    that read objects. Every call passes
    `--no-lazy-fetch -c core.fsmonitor=false`, adds `GIT_NO_LAZY_FETCH=1`,
    `GIT_ALLOW_PROTOCOL=none`, `GIT_TERMINAL_PROMPT=0` and
    `GIT_OPTIONAL_LOCKS=0` to the environment, runs without a shell, and has
    a 5-second timeout. Hashing without filters errs toward dirty. A file
    that only line-ending conversion changes, such as one checked out with
    `core.autocrlf=true`, is dirty even when `git status` shows it clean.
    Both fields are `null` if git is missing or older than 2.45 (the first
    release with `--no-lazy-fetch`), if the folder is outside a work tree or
    has no commit, if one of those files is outside that work tree, or if any
    call fails or times out. They never fail a run.

#### 31. `./src/verielt/consumer/__init__.py` (Create)

*   **Type / Scope**: Subpackage marker.
*   **Proposed Changes**: Re-exports `verify_dataset`, `replay`,
    `trace_output_row` and `render_card`. The attribute
    `verielt.consumer.replay` is therefore the function; code that needs the
    module uses `importlib.import_module("verielt.consumer.replay")`.

#### 32. `./src/verielt/consumer/verifier.py` (Create)

*   **Type / Scope**: Consumer verification.
*   **Proposed Changes**:
    `verify_dataset(target, policy_path, evidence_path=None, now=None) -> VerificationReport(product, run_id, evidence: EvidenceBundle | None, items: list[CheckItem(name, reason_code, detail)])`
    runs the checks in the Layer 4 table, in that order, and never raises for
    a problem in the target's files. It does raise `VerieltError`, or its
    subclasses, for a bad policy, a data file without `evidence_path` or a
    `now` without a time zone. `CheckItem.passed` is a property, true when
    `reason_code` is `None`; a passed item has no code, since
    `required_invariants` has two. `VerificationReport.verified` is a property:
    the list is not empty and every item passed. `product` and `run_id` come
    from the evidence's payload and are `None` when it does not load. Names
    repeat: `data` gives one item for the data file and one for the sidecar,
    and `required_invariants` one per required ID, so none when no ID is
    required. `CheckItem.name` is one of
    `current_run`, `evidence`, `key`, `signature`, `product`, `contract`,
    `data`, `output_digest`, `provenance_digest`, `static_checks`,
    `fuzz_checks`, `input_checks`, `invariants`, `required_invariants`,
    `provenance_mode`, `freshness`. Some failures skip later checks:
    `NO_CURRENT_RUN` and `MALFORMED_EVIDENCE` skip all others;
    `UNTRUSTED_KEY` skips `SIGNATURE_INVALID`; `DATA_UNREADABLE` for the data
    file skips `OUTPUT_DIGEST_MISMATCH`, and for the sidecar skips
    `PROVENANCE_DIGEST_MISMATCH`. A skipped check is not listed. Every other
    check runs even after a signature failure, so the report lists every
    problem, and `verified` is false if any item fails. `fuzz_checks: null`
    fails `FUZZ_CHECKS_FAILED` only when the policy requires fuzz checks.
    `check_signature(bundle, raw_payload, policy: LoadedPolicy) -> list[CheckItem]`
    and
    `check_product_and_contract(payload: EvidencePayload, policy: LoadedPolicy) -> list[CheckItem]`
    are public, so `replay` reuses them.

#### 33. `./src/verielt/consumer/replay.py` (Create)

*   **Type / Scope**: Consumer re-run.
*   **Proposed Changes**:
    `replay(contract_path, evidence_path, policy_path, input_overrides=None, sql_path=None, run_fuzzer=False, accept_tolerance=None) -> ReplayReport(outcome, differences, max_float_rel_diff, versions, notes, git_commit, git_dirty)`
    per Layer 4. `differences` is a list of
    `Difference(name, detail, float_rel_diff)`; `versions` is a
    `dict[str, VersionPair(recorded, local)]` with `duckdb`, plus `hypothesis`
    when the fuzzer ran; `notes` holds the skipped-fuzz message and the reason
    for `inconclusive`; `exit_code` is a property of `outcome`. `name` is the
    evidence field, such as `artifacts.inputs.<name>`, `artifacts.output`,
    `static_checks`, `fuzz_checks.<field>` or
    `runtime_invariants.<id>.<field>`; `audit` when the replay's audit
    stopped at a stage; for `rejected` it is the verifier's check name. No step reads the clock, so there is no `now`. It reuses
    `check_signature` and `check_product_and_contract` from `verifier.py` and
    `audit` from `wap_runner.py`, and writes nothing outside a temporary
    folder. It raises `MalformedEvidence` for malformed evidence, and
    `VerieltError` or a subclass for a bad policy or contract, an unreadable
    input, an unknown `input_overrides` name or an `accept_tolerance` that is
    not finite and at least 0. Rules the Layer 4 text leaves open:
    *   **Order.** A failed signature, product or contract-approval check
        gives `rejected` (exit 1) before any SQL runs. Then the contract and
        raw SQL fingerprints are compared, and both are listed if both differ.
        Only if they match are the inputs read, and every input whose
        fingerprint differs is listed. Either gives `not_reproduced`, before
        any SQL runs and whatever the versions. Otherwise the audit runs. If
        the DuckDB version differs from the evidence, or the Hypothesis
        version differs when the fuzzer ran, the outcome is `inconclusive`,
        with the comparison still shown. Otherwise the comparison decides
        between `reproduced`, `reproduced_within_tolerance` and
        `not_reproduced`.
    *   **Own checks.** The replay fails closed on its own results: static
        checks that fail, a re-run fuzzer that fails, or an audit that stops at
        a stage (named in the detail) each give a difference with no float
        value, so the outcome is `not_reproduced` even when the evidence
        records the same failure.
    *   **Comparison.** In this order: output fingerprint, provenance
        fingerprint, static checks (`passed` and the set of violated rule
        IDs, so new message wording is no difference), fuzz counts, then
        input checks and invariants by ID. A check present in only one run is
        a difference. `passed` must match exactly. `lhs`, `rhs` and `observed`
        must match exactly or, for floats when `accept_tolerance` is set,
        within it. `delta` is not compared, since it follows from `lhs` and
        `rhs`. The relative difference of two floats is 0 when they are equal,
        else `|a − b| / max(|a|, |b|)`. `max_float_rel_diff` is the largest
        over output cells and check values, set only when every difference is
        between two finite floats. Output cells are read with `python_rows`
        (#34a), so a nanosecond timestamp is compared as text; a value that
        Python cannot hold gives the difference "cannot compare cells".
    *   **Published files.** Replay reads the published output and sidecar
        from the evidence file's folder, at `artifacts.output.path` and
        `artifacts.provenance.path`, fingerprints each with `read_parquet` and
        `table_digest`, and compares it with the signed fingerprint. A missing,
        unreadable or changed file is a difference with no float value, named
        `artifacts.output` or `artifacts.provenance`. Replay joins the two
        outputs on grain only when the published output matches, so a swapped
        file cannot pass within tolerance.
    *   **Fuzz.** With `run_fuzzer`, the fuzzer runs with the recorded `seed`,
        `num_cases` and `max_shrink_runs`, and `passed`, `examples_run`,
        `discarded` and `shrink_runs` are compared. If the evidence has
        `fuzz_checks: null`, the report says so and skips the fuzz comparison.

#### 34. `./src/verielt/consumer/tracer.py` (Create)

*   **Type / Scope**: Provenance drill-down.
*   **Proposed Changes**:
    `trace_output_row(published_dir, product_name, grain_filter: Mapping[str, str], raw_input_paths: Mapping[str, Path] | None = None, run_id: str | None = None, max_raw_rows: int = 100, contract_path: Path | None = None) -> TraceResult(output_row, source_ids: dict[str, list[str]], raw_rows: dict[str, list[dict]], raw_totals: dict[str, int], changed_inputs: list[str])`
    per Layer 4. The last three are empty without `contract_path`.
    `grain_filter` must name every output grain column and no other. Each value
    is cast to its column's type and must cast exactly:
    `CAST(CAST(value AS T) AS VARCHAR)` equals the value. So `"2026-10-01"`
    matches a DATE, while `"1.5"` for a whole number or a time for a DATE
    raises. It raises `TraceError` when the filter or a value breaks these
    rules; when no output row, or no sidecar row, matches; when the run's
    provenance is `table_level_fallback` (the message gives the reason); when
    the contract is not the run's; when `raw_input_paths` comes without a
    contract or names an unknown input; when the output or sidecar differs from
    the evidence; when the evidence, output, sidecar or a raw file cannot be
    read; when a raw file lacks a grain column; when `run_id` names no run; and,
    pointing to `verielt verify`, when the evidence names an input whose
    `_prov_<input>` column the sidecar lacks, the output lacks a grain column
    of the sidecar, or the contract declares an input the evidence lacks.
    A bad product name or `CURRENT` raises `VerieltError` from `layout` (#29),
    and a bad contract file `ContractError`. Raw rows are found by computing
    `source_row_id` (#27) over the raw file, on a DuckDB connection locked
    down by `lock_down` (#25), as is the one that finds the output row,
    although no contract SQL runs on either. A nanosecond timestamp column
    comes back as text in `output_row` and `raw_rows`; any other value that
    Python cannot hold raises `TraceError`.

#### 34a. `./src/verielt/consumer/rows.py` (Create)

*   **Type / Scope**: Arrow rows as Python values, for `tracer.py` and
    `replay.py`.
*   **Proposed Changes**: `python_rows(table) -> list[dict]` casts each
    nanosecond timestamp column to text, since pyarrow cannot turn one into a
    `datetime` without pandas, then returns `table.to_pylist()`. Any other
    value that Python cannot hold raises `VerieltError`.

#### 35. `./src/verielt/consumer/reporter.py` (Create)

*   **Type / Scope**: HTML card.
*   **Proposed Changes**:
    `render_card(target, policy_path, out_path, evidence_path=None, now=None) -> VerificationReport`
    runs `verify_dataset` and renders the template from `report.evidence`;
    when that is `None`, the card shows only the unverified badge and the
    failures. It replaces `out_path`, creating its folder, and raises
    `VerieltError` when it cannot write it or `now` has no time zone. A lone
    surrogate in evidence text is written as `?`. The Jinja environment is
    `Environment(loader=PackageLoader("verielt", "templates"), autoescape=True)`:
    `select_autoescape()` would not escape a `.html.j2` file, and contract
    descriptions are untrusted free text. It writes one file. It passes the
    template `trusted`, false when the `key` or `signature` item failed.

#### 36. `./src/verielt/templates/verification_card.html.j2` (Create)

*   **Type / Scope**: Jinja2 template.
*   **Proposed Changes**: One HTML page with inline CSS, no scripts and no
    external URLs. In order: the product name and version; the verified or
    unverified badge; a table of failed checks with their reason codes; the
    verification time and run ID; the "summary, not proof" line and the
    `verielt verify` command; the invariants table, one row for each of
    `runtime_invariants`, output checks and `provenance` included
    (description, left side, right side, difference, tolerance, result); the
    inputs table (name, rows, fingerprint); the input checks table (check,
    result), apart from the inputs, since a `CheckResult` names no input;
    static and fuzz summaries, including violations, discarded cases and shrink
    runs; the key ID; the evidence SHA-256; the git commit and dirty flag, when
    recorded. Without `trusted`, the page uses the wording in Layer 4 for
    evidence nobody the policy trusts signed. A print style gives the badge
    black text, no background and a solid black border, since browsers drop
    background colours when printing.

#### 37. `./src/verielt/cli.py` (Create)

*   **Type / Scope**: Command-line interface.
*   **Proposed Changes**: A Typer app with the commands in the CLI table. Each
    command calls the library function, prints with `rich` (a violations
    table; one table per witness input; failing checks with both sides;
    verification items with reason codes), and exits with the code in the
    table. A `VerieltError` prints its message to stderr and exits 1; any
    other exception is a bug and keeps its traceback. `check` runs the fuzzer
    even when the static checks fail, so both results print. `replay` prints
    the outcome as #33 names it, such as `not_reproduced`, then each
    difference, note, version pair and the git commit. `trace` prints the
    output row, the source IDs, any raw rows and a warning for each changed
    input; without `--contract` it says to pass it for raw rows.
    Evidence and data come from other people, so all output shows control
    characters, newlines included, as escapes and reads no `rich` markup; a
    value cannot print a line of its own. The failed-checks table escapes each
    value, then puts each on its own line. Typer's traceback
    printer is off. `init-policy`
    calls `write_policy` (#12). Parameters use the
    `Annotated[..., typer.Option(...)]` form, so Ruff's B008 rule does not
    fire. The CLI holds no logic beyond parsing arguments, printing and exit
    codes.

#### 38. `./examples/ecommerce_revenue/README.md` (Create)

*   **Type / Scope**: Example documentation.
*   **Proposed Changes**: Step-by-step commands for each scenario in
    `test_e2e_scenarios.py`, with the expected exit codes and output.

#### 39. `./examples/ecommerce_revenue/make_data.py` (Create)

*   **Type / Scope**: Example data generator.
*   **Proposed Changes**: `make_data(out_dir, seed=7, break_assumption=False)`
    and a `__main__` entry. Writes `data/raw/orders.parquet`: 1,000 orders
    with IDs `o0001` to `o1000`, dates spread over 2026-10-01 to 2026-10-30,
    currencies USD, EUR and BRL at fixed rates 1.0, 1.08 and 0.18, and amounts
    drawn from 5.00 to 500.00, rounded to cents. Writes
    `data/raw/refunds.parquet`: 50 refunds with IDs `r001` to `r050` over 49
    orders. Order `o0001` is dated 2026-10-01 and has the two partial refunds
    `r001` and `r002`, which total half its USD amount; every other refund is
    at most its order's USD amount. The data meets every check and assumption
    in the contract unless `break_assumption` is set, which adds refund `r051`,
    larger than its order. The data is generated, so the repository commits
    no Parquet files.

#### 40. `./examples/ecommerce_revenue/contract.yaml` (Create)

*   **Type / Scope**: Example contract.
*   **Proposed Changes**: This file, word for word. Both money invariants use
    a tolerance of 0.01 (one cent), the figure in `docs/users.md`'s example
    invariant. Float rounding on the example data is about 1e-8, so
    `first-draft.md`'s 0.0001 would also pass; one cent is the figure a
    finance reader checks. Unlike `first-draft.md`, conservation compares
    with `gross_amount * fx_rate`, because the output is in USD.

    ```yaml
    apiVersion: "verielt/v1"
    kind: "DataProductContract"
    metadata:
      name: mart_daily_revenue
      version: "1.1.0"
      owner: finance-data-team
      description: "Daily net revenue in USD, reconciled against raw orders and refunds."

    inputs:
      orders:
        path: ./data/raw/orders.parquet
        grain: [order_id]
        columns:
          order_id:     { type: VARCHAR, nullable: false }
          order_date:   { type: DATE,    nullable: false }
          currency:     { type: VARCHAR, nullable: false }
          gross_amount: { type: DOUBLE,  nullable: false, additivity: additive,
                          unit_column: currency }
          fx_rate:      { type: DOUBLE,  nullable: false, additivity: non_additive,
                          converts: { unit_column: currency, to: USD } }
        checks:
          - { id: gross_non_negative, sql: "gross_amount >= 0" }
          - { id: fx_positive,        sql: "fx_rate > 0" }

      refunds:
        path: ./data/raw/refunds.parquet
        odcs: { path: ./odcs/refunds.yaml, schema: refunds }
        columns:
          refund_amount: { unit: USD, additivity: additive }
        relationships:
          - columns: [order_id]
            references: { input: orders, columns: [order_id] }
            cardinality: many_to_one
        checks:
          - { id: refund_positive, sql: "refund_amount > 0" }

    assumptions:
      - id: refunds_within_order
        description: "An order's refunds never exceed its amount in USD."
        sql: >
          SELECT COUNT(*) FROM (
            SELECT o.order_id
            FROM orders o JOIN refunds r ON r.order_id = o.order_id
            GROUP BY o.order_id, o.gross_amount, o.fx_rate
            HAVING SUM(r.refund_amount) > o.gross_amount * o.fx_rate
          )

    transformation:
      dialect: duckdb
      sql_path: ./models/mart_daily_revenue.sql
      allow_fanout: false
      allow_mixed_units: false

    output:
      grain: [order_date]
      columns:
        order_date:    { type: DATE,   nullable: false }
        gross_revenue: { type: DOUBLE, nullable: false, unit: USD, additivity: additive }
        total_refunds: { type: DOUBLE, nullable: false, unit: USD, additivity: additive }
        net_revenue:   { type: DOUBLE, nullable: false, unit: USD, additivity: additive }

    invariants:
      - id: inv_money_conservation
        description: "Net revenue plus refunds equals raw gross order amounts in USD, within one cent."
        type: conservation
        lhs: "SELECT COALESCE(SUM(net_revenue), 0) + COALESCE(SUM(total_refunds), 0) FROM __output__"
        rhs: "SELECT COALESCE(SUM(gross_amount * fx_rate), 0) FROM orders"
        tolerance: 0.01
      - id: inv_non_negative_gross
        description: "Daily gross revenue is never negative."
        type: assertion
        sql: "SELECT COUNT(*) FROM __output__ WHERE gross_revenue < 0"
        expected: 0
      - id: inv_reference_equivalence
        description: "Matches a simple reference query, day by day."
        type: reference_equivalence
        reference_sql_path: ./models/ref_daily_revenue.sql
        tolerance: 0.01
    ```

#### 41. `./examples/ecommerce_revenue/odcs/refunds.yaml` (Create)

*   **Type / Scope**: Example ODCS file.
*   **Proposed Changes**: This file, word for word. `required: true` makes
    each column non-null, and `primaryKey` gives the grain.

    ```yaml
    apiVersion: v3.0.2
    kind: DataContract
    id: refunds
    version: 1.0.0
    status: active
    schema:
      - name: refunds
        physicalName: refunds
        logicalType: object
        properties:
          - { name: refund_id,     logicalType: string, physicalType: VARCHAR,
              required: true, primaryKey: true, primaryKeyPosition: 1 }
          - { name: order_id,      logicalType: string, physicalType: VARCHAR,
              required: true }
          - { name: refund_amount, logicalType: number, physicalType: DOUBLE,
              required: true }
    ```

#### 42. `./examples/ecommerce_revenue/models/mart_daily_revenue.sql` (Create)

*   **Type / Scope**: Example SQL (corrected).
*   **Proposed Changes**: This file, word for word. A CTE sums
    `refund_amount` per `order_id`; the outer query left-joins orders to it
    and groups by `order_date`. Expected: passes `check`, publishes with
    `run`.

    ```sql
    WITH refund_totals AS (
      SELECT order_id, SUM(refund_amount) AS refund_total
      FROM refunds
      GROUP BY order_id
    )
    SELECT
      o.order_date,
      SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
      SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
      SUM(o.gross_amount * o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
    FROM orders o
    LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
    GROUP BY o.order_date
    ```

#### 43. `./examples/ecommerce_revenue/models/ref_daily_revenue.sql` (Create)

*   **Type / Scope**: Example SQL (reference).
*   **Proposed Changes**: This file, word for word. Daily gross from orders
    alone and daily refunds from refunds joined to orders, computed
    separately; the `LEFT JOIN` keeps days with no refunds.

    ```sql
    WITH daily_gross AS (
      SELECT order_date, SUM(gross_amount * fx_rate) AS gross_revenue
      FROM orders
      GROUP BY order_date
    ),
    daily_refunds AS (
      SELECT o.order_date, SUM(r.refund_amount) AS total_refunds
      FROM refunds r
      JOIN orders o ON o.order_id = r.order_id
      GROUP BY o.order_date
    )
    SELECT
      g.order_date,
      g.gross_revenue,
      COALESCE(d.total_refunds, 0) AS total_refunds,
      g.gross_revenue - COALESCE(d.total_refunds, 0) AS net_revenue
    FROM daily_gross g
    LEFT JOIN daily_refunds d ON d.order_date = g.order_date
    ```

#### 44. `./examples/ecommerce_revenue/models/buggy_fanout.sql` (Create)

*   **Type / Scope**: Example SQL (bug).
*   **Proposed Changes**: This file, word for word. It joins orders straight
    to refunds before summing, so an order with two refunds counts twice.
    Expected: SEM003 only, and a fuzz witness breaking
    `inv_money_conservation`.

    ```sql
    SELECT
      o.order_date,
      SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
      COALESCE(SUM(r.refund_amount), 0) AS total_refunds,
      SUM(o.gross_amount * o.fx_rate) - COALESCE(SUM(r.refund_amount), 0) AS net_revenue
    FROM orders o
    LEFT JOIN refunds r ON r.order_id = o.order_id
    GROUP BY o.order_date
    ```

#### 45. `./examples/ecommerce_revenue/models/buggy_sum_fx_rate.sql` (Create)

*   **Type / Scope**: Example SQL (bug).
*   **Proposed Changes**: This file, word for word. It multiplies the day's
    summed amount by the day's summed `fx_rate` instead of converting each
    row. Expected: SEM001 and SEM007, nothing else.

    ```sql
    WITH refund_totals AS (
      SELECT order_id, SUM(refund_amount) AS refund_total
      FROM refunds
      GROUP BY order_id
    )
    SELECT
      o.order_date,
      SUM(o.gross_amount) * SUM(o.fx_rate) AS gross_revenue,
      SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
      SUM(o.gross_amount) * SUM(o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
    FROM orders o
    LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
    GROUP BY o.order_date
    ```

#### 46. `./examples/ecommerce_revenue/models/buggy_unit_mix.sql` (Create)

*   **Type / Scope**: Example SQL (bug).
*   **Proposed Changes**: This file, word for word. It subtracts refunds
    (USD) from unconverted `gross_amount` on each row. Expected: SEM002 only.

    ```sql
    WITH refund_totals AS (
      SELECT order_id, SUM(refund_amount) AS refund_total
      FROM refunds
      GROUP BY order_id
    )
    SELECT
      o.order_date,
      SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
      SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
      SUM(o.gross_amount - COALESCE(rt.refund_total, 0)) AS net_revenue
    FROM orders o
    LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
    GROUP BY o.order_date
    ```

#### 47. `./examples/ecommerce_revenue/models/buggy_unconverted_currency.sql` (Create)

*   **Type / Scope**: Example SQL (bug).
*   **Proposed Changes**: This file, word for word. It sums `gross_amount`
    per day without converting it. Expected: SEM007 only.

    ```sql
    WITH refund_totals AS (
      SELECT order_id, SUM(refund_amount) AS refund_total
      FROM refunds
      GROUP BY order_id
    )
    SELECT
      o.order_date,
      SUM(o.gross_amount) AS gross_revenue,
      SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
      SUM(o.gross_amount) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
    FROM orders o
    LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
    GROUP BY o.order_date
    ```

#### 48. `./tests/conftest.py` (Create)

*   **Type / Scope**: Test fixtures.
*   **Proposed Changes**: Fixtures, each added by the work package named.
    All paths they return are absolute, so `CliRunner` tests do not depend on
    the working folder.
    *   WP-0: `example_dir` (copies the example into `tmp_path` and runs
        `make_data`), `contract_path`, `keys` and `other_keys` (fresh pairs
        from `generate_keypair`; `other_keys` is in no policy), `policy_path`
        (written by `write_policy`, #12), and `fixed_now`, which returns the
        constant `FIXED_NOW` (2026-10-31 12:00 UTC). It imports
        `make_data.py` by file path, since `examples/` is not a package.
    *   WP-5: `published`, session-scoped: one successful `run_pipeline`
        with the fuzzer on and `now=FIXED_NOW`, into a folder from
        `tmp_path_factory`; and `published_copy`, a per-test
        `shutil.copytree` copy for tests that change files. Both return a
        `PublishedProduct`: the root, the `RunResult` and the key ID, with
        properties for the paths under the root. A copy's `RunResult`
        still names the session's folder. `BAD_PRODUCT_NAMES` lists the
        names #49 and #53 test, such as `../escape`, `..`, an absolute
        path, 129 characters, a NUL and a trailing newline.
    *   WP-6: `resign_evidence(evidence_path, mutate, private_key_path) -> None`
        loads the file as JSON, calls `mutate(payload)` on the payload dict,
        signs the result with `canonical_payload_bytes` and the given key,
        sets `key_id` and `public_key_pem` to that key's, and writes it back.

#### 49. `./tests/test_contracts.py` (Create)

*   **Type / Scope**: Unit tests, WP-0.
*   **Proposed Changes**: The example loads with paths resolved. One failing
    test per Layer 1 load error: missing grain column, unknown invariant type,
    bad additivity, `unit` with `unit_column`, `unit_column` outside its
    table, relationship to non-grain columns, relationship type mismatch,
    relationship cycle, an ID used twice across invariants, checks and
    assumptions, non-identifier input name, missing SQL or ODCS file, unknown
    field, and each product name in `BAD_PRODUCT_NAMES` (#48). A
    128-character product name loads. ODCS import: types, nullability and
    grain are taken; a type conflict, an unknown column, an unknown logical
    type and an ambiguous schema each fail. Contract fingerprint: unchanged by YAML reformatting,
    comments, input data paths or transformation SQL edits; changed by an
    invariant tolerance, a reference SQL file or an imported ODCS file.
    Policy: a `key_id` mismatch, an empty `approved_contract_sha256` and
    `require_valid_signature` each fail to load. An ID containing `:` or
    equal to `output_grain` fails to load. `write_policy` writes a policy
    that `load_policy` loads, with a relative key path and every invariant
    ID required, and refuses to overwrite. A policy folder that cannot be
    created raises `PolicyError`.

#### 50. `./tests/test_semantic_checker.py` (Create)

*   **Type / Scope**: Unit tests, WP-1.
*   **Proposed Changes**: For each rule, a buggy query that triggers it and a
    corrected one that passes. SEM001: `SUM(fx_rate)`, `AVG(fx_rate)`, SUM
    over a semi-additive column. SEM002: USD + EUR, a mixed `COALESCE`, an
    output unit that differs from the contract. SEM003: a direct join summing
    order amounts fails; the same join summing only refund amounts passes; the
    pre-aggregated refunds CTE passes; `COUNT(*)` after fan-out fails; `MIN`
    and `MAX` after fan-out pass; `allow_fanout` passes. SEM004: cross join,
    a `JOIN` without `ON` or `USING`, and a comma join without equality each
    fail; comma join with equality passes.
    SEM005: extra and missing columns. SEM006: an unknown table fails; CTE
    names pass. SEM007: an unconverted sum fails; grouping by currency,
    filtering to `'USD'`, converting with `fx_rate` and `allow_mixed_units`
    each pass. SEM000: unparsable SQL, and a rule patched to raise. Each
    example query #44–#47 gives exactly the findings its entry expects.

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
    SQL that calls `read_csv` on a local file fails. `input_schema` fails on
    a missing declared column, a DATE column stored as VARCHAR, and a
    TIMESTAMP column stored as `timestamp[ns]`, and passes with an extra
    column; after a schema failure the other input checks are recorded as
    failed without running. The relationship check ignores a NULL child key.
    `assertion` with `expected: 0` passes on a query that returns `0.0`.

#### 52. `./tests/test_fuzzer.py` (Create)

*   **Type / Scope**: Unit tests, WP-2.
*   **Proposed Changes**: Fan-out SQL fails with a witness of at most 4 rows,
    one order and at least two refunds, with `inv_money_conservation` among
    the failures. A separate test marked `perf` asserts this takes under 2
    seconds; it runs only when `VERIELT_PERF=1`, so runner speed cannot fail
    the default suite, while the witness-size test runs everywhere (Q14). The
    corrected SQL passes 50 cases with seeds 42, 1 and 2. The same seed twice
    gives an identical `FuzzResult`. The witness obeys grain, relationships,
    per-row checks and assumptions. Generated values are finite and within
    the #21 bounds. A query that fails only on empty input is caught by the
    forced cases, with `shrink_runs == 0`, and no forced case holds a child
    row without its parent. A contract whose assumption rejects some cases
    reports `discarded > 0`. A contract whose assumptions reject every case
    raises `ContractError` with each assumption's discard count.
    `max_shrink_runs=1` returns normally, without `FlakyFailure`, with a
    failing witness and `shrink_runs <= 1`; examples
    answered from the cache do not count toward `shrink_runs`.

#### 53. `./tests/test_hashing_attestation.py` (Create)

*   **Type / Scope**: Unit tests, WP-3.
*   **Proposed Changes**: Same fingerprint for shuffled rows, reordered columns,
    `-0.0` versus `0.0`, different NaN bit patterns, `string` versus
    `large_string`, and the same data written by DuckDB and by pyarrow.
    Different fingerprint for a change of 0.0001, a flipped NULL, `("ab","c")`
    versus `("a","bc")`, `("a\x01","b")` versus `("a","\x01b")`, a string
    equal to the old NULL marker versus NULL,
    and a removed duplicate row. Keys: files are created, the private key has
    mode 0600, overwriting is refused, and `key_id` is stable when the PEM has
    CRLF line endings. A key folder that cannot be created raises
    `KeyFileError`. Evidence nested too deeply to parse raises
    `MalformedEvidence`. Signing: a valid bundle verifies; changing any payload
    field, the signature or the key makes verification false; a NaN in the
    payload raises before signing. Round trip: a payload whose git fields and
    one check side are `null` is signed, written, read with `load_evidence`,
    and verifies over the raw payload. Layout: `new_staging_dir` creates
    `.staging/<run_id>/` with a UUIDv4 ID; `promote` moves it to
    `runs/<run_id>/` and `CURRENT` names it; `resolve_current` raises on a
    missing, empty or dangling `CURRENT`; `resolve_target` finds
    `X.provenance.parquet` next to an explicit `X.parquet`; `product_dir`
    raises on each name in `BAD_PRODUCT_NAMES` (#48) and on a symlinked
    product folder that points elsewhere. Two promotes held together at
    `os.replace` both succeed, and `CURRENT` names one of them. A failed swap
    removes its pointer file and leaves `CURRENT` as it was. `promote`'s
    `os.fsync`, `os.rename` and `os.replace` calls come in the order #29
    gives.

#### 54. `./tests/test_provenance.py` (Create)

*   **Type / Scope**: Unit tests, WP-4.
*   **Proposed Changes**: A flat join with `GROUP BY` gives `tuple_level`, and
    summing the traced `gross_amount * fx_rate` reproduces `gross_revenue`
    within 1e-9. That test gives each order at most one refund, since with a
    fan-out each order ID appears once and the sum cannot match. A second
    test pins that each ID appears once. In the
    pre-aggregated refunds CTE, refund IDs reach the outer
    row, and summing them reproduces `total_refunds` within 1e-9. Unmatched
    left-join rows hold `[]`, not NULL. A self-join merges lists, and so does
    an input read twice through a CTE.
    `SELECT DISTINCT` merges the lists of the rows it collapses, as
    `GROUP BY` does. An aggregate with no `GROUP BY` gives one row holding
    every source ID, for `SUM`, `fsum` and `HAVING true`. Lists are sorted and
    identical across two runs.
    Multi-column grain IDs over a VARCHAR and an INTEGER column bind without
    error and don't collide. A missing or repeated grain key, a DOUBLE cell
    0.02 off, a changed integer cell, an extra output column, a NULL in a
    traced input's grain, a list column the rewrite did not make and a
    rewritten query that errors each fail the `provenance` check. A DOUBLE gap
    of 1e-12 passes at the example's 0.01 and fails when the contract declares
    no tolerance. A NULL grain in an input the query does not read passes.
    Stars expand to the columns DuckDB sees and never copy a list column, and
    names the SQL or the inputs choose cannot change the IDs. A case for each
    construct in Layer 3a's fallback list, and `random`, `uuid`,
    `gen_random_uuid`, `now`, `current_date`, `CURRENT_TIMESTAMP`, `ago` and
    `current_query` in a filter, gives `table_level_fallback` with a reason
    naming the construct and a sidecar with one `input` column, and raises
    nothing. `nextval` and a `PIVOT` statement, which DuckDB never runs as
    contract SQL, fall back in the rewriter. `year`, `date_trunc` and
    `assert_true` stay `tuple_level`.

#### 55. `./tests/test_wap_runner.py` (Create)

*   **Type / Scope**: Integration tests, WP-5.
*   **Proposed Changes**: A static failure and a fuzz failure each leave no
    `runs/`, no `CURRENT` and no staging folder. A failing input check, a SQL
    error, a failing invariant or a failing provenance check leaves
    `failed_evidence.json` in staging, with `CURRENT` and earlier runs
    unchanged. A check patched to raise, or an unreadable input, gives
    `audit_failed`, not a publish. A success creates the run folder with
    three files and points `CURRENT` at it. Its evidence verifies with the
    producer's key through `verify_bundle_signature`, with fingerprints
    matching the files; WP-6 adds the assertion that `verify_dataset`
    accepts it. A second success moves `CURRENT` and leaves the first run
    intact. Two runs on the same inputs give identical output and provenance
    fingerprints. Inside a temporary git repository the evidence records the
    commit, and `git_dirty` turns true after an uncommitted edit to the SQL,
    the contract, the reference SQL or the ODCS file. A SQL edit stays dirty
    once staged and turns clean once committed. Untracked and ignored SQL
    is dirty. Outside a repository, in one without commits, and when git is
    missing, fails or hangs, both fields are `null` and the run still
    publishes. A planted fsmonitor command, filter driver or partial-clone
    remote never runs, though a plain git command runs it. The published
    output equals the output of the unmodified SQL. A missing private key
    (`KeyFileError`), the product name `../escape` (`ContractError`) and a
    `now` without a time zone (`VerieltError`) each raise before anything is
    written. So does a publish folder that cannot be created (`VerieltError`).
    So does an assumption that the example data meets and that no
    generated database can meet (`ContractError`). The evidence records a
    `now` in another zone in UTC. A `TIMESTAMP_S` output column fails
    `output_types` on the file read back.

#### 56. `./tests/test_consumer_verifier.py` (Create)

*   **Type / Scope**: Integration tests, WP-6.
*   **Proposed Changes**: An untouched publish verifies, through both a product
    folder and explicit file paths. One test per reason code in the Layer 4
    table, each producing exactly the expected code: edited data row
    (`OUTPUT_DIGEST_MISMATCH`); evidence signed by `other_keys`
    (`UNTRUSTED_KEY`); `runtime_invariants[0].description` edited without
    re-signing (`SIGNATURE_INVALID`); wrong product; unapproved contract;
    edited sidecar; evidence altered with `resign_evidence` to record failed
    static, fuzz, input or invariant checks; missing required invariant;
    fallback provenance when tuple-level is required; too old; from the
    future; malformed file; missing evidence file (`MALFORMED_EVIDENCE`);
    deleted data file (`DATA_UNREADABLE`); deleted `CURRENT`
    (`NO_CURRENT_RUN`). Replacing `public_key_pem` and `key_id` with an
    attacker's and re-signing with the attacker's key gives `UNTRUSTED_KEY`
    alone; doing the same but keeping the trusted `key_id`, put back after
    `resign_evidence`, gives `SIGNATURE_INVALID`. The missing required
    invariant is made by removing `runtime_invariants[0]` and signing again.
    A file with several problems reports all of them. Checks the policy does
    not require are not listed. Evidence nested too deeply to parse is
    malformed. A `now` without a time zone, a data file without an evidence
    file and an unreadable policy raise.

#### 57. `./tests/test_replay.py` (Create)

*   **Type / Scope**: Integration tests, WP-6.
*   **Proposed Changes**: An untouched run replays as `reproduced` with exit 0.
    A changed input, SQL file or contract gives `not_reproduced` naming that
    fingerprint, before any SQL runs. Evidence re-signed with a different
    `execution_env.duckdb_version` gives `inconclusive` and exit 1. Float
    drift gives `not_reproduced` with `max_float_rel_diff` reported, and
    `reproduced_within_tolerance` with exit 0 when `accept_tolerance=1e-9`.
    The test simulates the drift by patching `audit` on the module from
    `importlib.import_module("verielt.consumer.replay")`, so one output cell
    moves by 1e-12 relative. A bad signature or an unapproved contract gives
    `rejected` and exit 1, before any SQL runs. Nothing is written to the
    publish folder. Each check result is compared. A signed run whose audit
    failed, and static checks or a fuzzer that fail in the replay, are
    `not_reproduced` even when the evidence records the same failure. A
    missing row, a grain shared by two rows, and a published output or sidecar
    that is missing, unreadable or not the signed one are `not_reproduced`,
    even when the replay itself matches the evidence. The fuzzer re-run is reproduced, another Hypothesis
    version is `inconclusive`, and a bad tolerance or an unknown input name
    raises.

#### 58. `./tests/test_trace_report.py` (Create)

*   **Type / Scope**: Integration tests, WP-6.
*   **Proposed Changes**: Trace for 2026-10-01 returns the exact order and
    refund IDs, and the raw rows sum to the published values within 1e-9. A string grain
    value matches a DATE column. Raw rows are capped at 100 with the true
    total reported. A raw file changed after the run is flagged. `run_id`
    selects an earlier run. A filter missing a grain column, a value that
    cannot be cast, no matching row, and a run with table-level provenance
    each raise `TraceError`. So do a value that its cast changes, another
    run's contract, raw paths without a contract, a published output or
    sidecar edited after the run, a missing file and an unknown `run_id`.
    Nanosecond timestamps come back as text. Report: the HTML contains every invariant
    description and its values, the "summary, not proof" line and the verify
    command; it contains no `<script` and no `http://` or `https://`; a
    tampered dataset renders the unverified badge with its reason codes; a
    description containing HTML is escaped; unreadable evidence shows only the
    failures; a path that cannot be written and a `now` without a time zone
    raise.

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
        `verify` each exit 0; `trace --where order_date=2026-10-01` prints
        the order and refund IDs; `report` writes the card.
    4.  Tampering: editing one row of the published Parquet makes `verify`
        exit 1 with `OUTPUT_DIGEST_MISMATCH`.
    5.  Replay: `replay` exits 0 and its first line is `reproduced`; with
        `--fuzz`, on a run that recorded no fuzz result, it also notes that
        it skipped the fuzz comparison.
    6.  Broken assumption: data from `make_data(break_assumption=True)` makes
        `run` exit 1, naming `refunds_within_order`.

    Further tests cover: replay of a changed input or SQL file, within a float
    tolerance and under an untrusted key; a fuzz failure that blocks `run`;
    `trace` with a changed raw file, without the contract, for a missing row
    and with raw paths but no contract; usage errors (exit 2); files and
    folders that cannot be written or read (exit 1, no traceback); control
    characters in evidence printed as escapes; and a newline in a check ID
    printed as an escape on one line.

    One subprocess test runs `python -m verielt --help` to check the module
    entry point.

### Verification Plan

*   **Compilation/Build**: `uv sync` installs the package and the dev group from
    `uv.lock`.
*   **Test suite**: `uv run pytest -v`; all 12 test modules pass. The suite
    should finish in under 15 seconds on a developer laptop. That is a target
    to watch, not a pass condition; only the `perf` test asserts a time.
*   **Static Analysis & Linting**: `uv run ruff check` and
    `uv run mypy src/verielt` (strict) are both clean.
*   **Test Coverage Requirement**: No percentage gate. Every SEM rule, reason
    code, replay outcome, run status and fallback construct has a test,
    listed above, that fails if that behaviour breaks.
*   **Performance**: `VERIELT_PERF=1 uv run pytest -m perf` on a developer
    laptop: the fan-out witness appears in under 2 seconds.
*   **E2E/Integration**: `test_e2e_scenarios.py`, plus one manual run of the
    example README: `verielt check` on `buggy_fanout.sql` prints a witness
    table with one order row and its two refund rows, and `card.html` opens
    offline in a browser.

--------------------------------------------------------------------------------

<!-- Provenance: Indicates initial structural drafting via EGM. -->

*Drafted with EGM*
