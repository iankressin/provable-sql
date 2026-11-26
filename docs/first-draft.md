# Implementation Plan: `verielt` v1 (Proof-Carrying ELT Framework)

This document is an executable engineering specification designed to be handed directly to AI coding agents to build **v1** of **`verielt`**—a generalized, local-first framework for **Proof-Carrying Data Products (PCDPs)**.

---

## 1. Architecture, Scope & Tech Stack

### v1 Objective
Implement all four layers of the Verifiable ELT architecture with **zero external infrastructure dependencies** (everything runs locally, deterministically, and is testable via `pytest`):
1. **Layer 1 (Contract Spec):** Extended ODCS YAML defining schemas, semantic types (units, additivity, grain), and executable invariants (conservation laws, row preservation, reference specs).
2. **Layer 2 (Static & Property Verification Gate):** SQLGlot AST semantic/grain checker + property-based synthetic fuzzing in DuckDB that finds **minimal counterexample witnesses** before production execution.
3. **Layer 3 (Verifiable Execution Runtime):** Write-Audit-Publish (WAP) over Parquet + DuckDB, runtime invariant evaluation, fine-grained row provenance capture, and Ed25519-signed **Data Evidence Bundles**.
4. **Layer 4 (Consumer Verification & Audit Interface):** Automated CLI/SDK verifier enforcing consumer trust policies + interactive provenance trace + static HTML **Verification Card** for business stakeholders.

### Fixed Tech Stack (Do Not Substitute)
* **Language:** Python `>=3.12` (managed with `uv` or `pyproject.toml` + `pytest`)
* **Query Engine:** `duckdb >=1.1`
* **SQL AST Parser / Rewriter:** `sqlglot >=25.0`
* **Schema & Config Models:** `pydantic >=2.8`, `pyyaml >=6.0`
* **Columnar Storage:** `pyarrow >=17.0`
* **Cryptography:** `cryptography >=43.0` (Ed25519 signatures + SHA-256)
* **Property-Based Fuzzing:** `hypothesis >=6.100` (or deterministic seeded generator backed by DuckDB)
* **CLI & Reporting:** `typer >=0.12`, `rich >=13.0`, `jinja2 >=3.1`

### Repository Layout
```text
verielt/
├── pyproject.toml
├── src/
│   └── verielt/
│       ├── __init__.py
│       ├── cli.py                   # CLI entrypoint (init-keys, check, run, verify, trace, report)
│       ├── contracts/
│       │   ├── models.py            # Pydantic models for Extended ODCS contracts & Trust Policies
│       │   └── loader.py            # YAML loader & contract validator
│       ├── static_analysis/
│       │   ├── semantic_checker.py  # SQLGlot AST checker (units, additivity, fan-out detection)
│       │   └── lineage.py           # Column-level lineage & AST canonicalization
│       ├── verification/
│       │   ├── fuzzer.py            # Synthetic adversarial DB generator + invariant falsifier
│       │   ├── invariants.py        # Shared evaluator for conservation, uniqueness, reference SQL
│       │   └── protocols.py         # Pluggable FormalVerifier protocol (v2 hook for VeriEQL/SMT)
│       ├── runtime/
│       │   ├── hashing.py           # Canonical logical table hashing (Merkle / row-hash root)
│       │   ├── provenance.py        # SPJA AST rewriter & provenance sidecar generator
│       │   ├── attestation.py       # Ed25519 keygen, signing, Evidence Bundle builder
│       │   └── wap_runner.py        # Write-Audit-Publish orchestrator
│       └── consumer/
│           ├── verifier.py          # Policy-driven Evidence Bundle & data integrity verifier
│           ├── tracer.py            # Row/aggregate provenance drill-down engine
│           └── reporter.py          # Jinja2 HTML Verification Card generator
├── templates/
│   └── verification_card.html.j2
├── examples/
│   └── ecommerce_revenue/           # Full E2E reference dataset, contracts & buggy/fixed SQLs
└── tests/
    ├── test_contracts.py
    ├── test_semantic_checker.py
    ├── test_fuzzer.py
    ├── test_hashing_attestation.py
    ├── test_provenance.py
    ├── test_wap_runner.py
    ├── test_consumer_verifier.py
    └── test_e2e_scenarios.py
```

---

## 2. Shared Data Schemas (Strict Interfaces Between Work Packages)

All agents **must** adhere to these canonical schemas so independent modules integrate cleanly.

### 2.1 Extended ODCS Pipeline Contract (`contract.yaml`)
```yaml
apiVersion: "verielt/v1"
kind: "DataProductContract"
metadata:
  name: "mart_daily_revenue"
  version: "1.0.0"
  owner: "finance-data-team"
  description: "Daily net revenue reconciled against raw orders and refunds."

inputs:
  orders:
    path: "./data/raw/orders.parquet"
    grain: ["order_id"]
    columns:
      order_id:    { type: "VARCHAR", nullable: false }
      order_date:  { type: "DATE",    nullable: false }
      currency:    { type: "VARCHAR", nullable: false }
      gross_amount:{ type: "DOUBLE",  nullable: false, unit: "USD", additivity: "additive" }
      fx_rate:     { type: "DOUBLE",  nullable: false, unit: "RATIO", additivity: "non_additive" }
  refunds:
    path: "./data/raw/refunds.parquet"
    grain: ["refund_id"]
    columns:
      refund_id:     { type: "VARCHAR", nullable: false }
      order_id:      { type: "VARCHAR", nullable: false }
      refund_amount: { type: "DOUBLE",  nullable: false, unit: "USD", additivity: "additive" }

transformation:
  dialect: "duckdb"
  sql_path: "./models/mart_daily_revenue.sql"
  allow_fanout: false

output:
  grain: ["order_date"]
  columns:
    order_date:    { type: "DATE",   nullable: false }
    gross_revenue: { type: "DOUBLE", nullable: false, unit: "USD", additivity: "additive" }
    total_refunds: { type: "DOUBLE", nullable: false, unit: "USD", additivity: "additive" }
    net_revenue:   { type: "DOUBLE", nullable: false, unit: "USD", additivity: "additive" }

invariants:
  - id: "inv_money_conservation"
    description: "Total net revenue plus total refunds must equal total raw order gross amount."
    type: "conservation"
    lhs: "SELECT COALESCE(SUM(net_revenue) + SUM(total_refunds), 0) FROM __output__"
    rhs: "SELECT COALESCE(SUM(gross_amount), 0) FROM orders"
    tolerance: 0.0001

  - id: "inv_non_negative_gross"
    description: "Daily gross revenue cannot be negative."
    type: "assertion"
    sql: "SELECT COUNT(*) FROM __output__ WHERE gross_revenue < 0"
    expected: 0

  - id: "inv_reference_equivalence"
    description: "Must match simple unoptimized reference query."
    type: "reference_equivalence"
    reference_sql_path: "./models/ref_daily_revenue.sql"
    tolerance: 0.0001
```

### 2.2 Evidence Bundle (`evidence.json`)
```json
{
  "schema_version": "verielt-evidence/v1",
  "payload": {
    "run_id": "uuid-v4",
    "timestamp_utc": "2026-11-25T18:00:00Z",
    "product": { "name": "mart_daily_revenue", "version": "1.0.0" },
    "artifacts": {
      "contract_sha256": "<hex>",
      "sql_raw_sha256": "<hex>",
      "sql_ast_canonical_sha256": "<hex>",
      "inputs": {
        "orders":  { "row_count": 1000, "logical_digest_sha256": "<hex>" },
        "refunds": { "row_count": 50,   "logical_digest_sha256": "<hex>" }
      },
      "output": {
        "path": "mart_daily_revenue.parquet",
        "row_count": 30,
        "logical_digest_sha256": "<hex>"
      },
      "provenance": {
        "mode": "tuple_level",
        "path": "mart_daily_revenue.provenance.parquet",
        "logical_digest_sha256": "<hex>"
      }
    },
    "static_checks": { "passed": true, "violations": [] },
    "fuzz_checks": { "passed": true, "cases_tested": 50, "counterexamples": [] },
    "runtime_invariants": [
      {
        "id": "inv_money_conservation",
        "description": "Total net revenue plus total refunds must equal total raw order gross amount.",
        "passed": true,
        "lhs_value": 152400.50,
        "rhs_value": 152400.50,
        "delta": 0.0,
        "tolerance": 0.0001
      }
    ],
    "execution_env": { "verielt_version": "0.1.0", "duckdb_version": "1.1.x" }
  },
  "signature": {
    "algorithm": "Ed25519",
    "key_id": "<sha256-of-public-key-hex>",
    "public_key_pem": "-----BEGIN PUBLIC KEY-----...",
    "signature_b64": "<base64-signature-over-canonical-json-of-payload>"
  }
}
```

### 2.3 Consumer Trust Policy (`policy.yaml`)
```yaml
apiVersion: "verielt/v1"
kind: "ConsumerTrustPolicy"
trusted_keys:
  - key_id: "<hex>"
    public_key_path: "./keys/producer.pub"
requirements:
  require_valid_signature: true
  require_static_checks_passed: true
  require_fuzz_checks_passed: false
  require_all_invariants_passed: true
  required_invariant_ids: ["inv_money_conservation"]
  require_tuple_provenance: true
  max_age_hours: 24
```

---

## 3. Agent Work Packages (Dependency-Ordered)

Execute **WP-0** first. After WP-0:
* **WP-1**, **WP-2**, and **WP-4** can run **in parallel**.
* **WP-3** depends on WP-1 & WP-2.
* **WP-5** depends on WP-1, WP-2, WP-3, WP-4.
* **WP-6** depends on WP-4 & WP-5.
* **WP-7** depends on all prior WPs.

```text
WP-0 (Scaffold & Contracts)
 ├──► WP-1 (Static Semantic & Grain Checker) ──┐
 ├──► WP-2 (Invariant Engine & Fuzzer) ────────┼──► WP-3 (Provenance Engine) ──┐
 └──► WP-4 (Canonical Hashing & Ed25519) ──────┴───────────────────────────────┼──► WP-5 (WAP Runner) ──► WP-6 (Consumer Verifier & Reporter) ──► WP-7 (CLI & E2E Demo)
```

---

### WP-0: Project Scaffolding & Contract Models (Layer 1)
* **Goal:** Initialize repository, packaging, Pydantic schemas, YAML loaders, and shared protocol interfaces.
* **Files:** `pyproject.toml`, `src/verielt/contracts/models.py`, `src/verielt/contracts/loader.py`, `src/verielt/verification/protocols.py`, `tests/test_contracts.py`.
* **Requirements:**
  1. Define Pydantic v2 models for `DataProductContract`, `TableSpec`, `ColumnSpec` (`type`, `nullable`, `unit: str | None`, `additivity: Literal["additive", "semi_additive", "non_additive"] | None`), `InvariantSpec` (discriminated union on `type`: `conservation`, `assertion`, `row_preservation`, `reference_equivalence`), and `ConsumerTrustPolicy`.
  2. Resolve relative paths (`sql_path`, `reference_sql_path`, input parquet paths) relative to the contract YAML's parent directory.
  3. Validate contract integrity at load time: `grain` columns must exist in `columns`; `sql_path` must exist.
  4. Define pluggable abstract `Protocol` interfaces in `protocols.py` for `FormalVerifier` and `ProofBackend` (so v2 can plug in VeriEQL or ZK-SQL without breaking APIs).
* **Acceptance Criteria & Verification:**
  * Invalid contracts (missing grain column, unknown invariant type, invalid additivity value) raise descriptive `ValidationError`.
  * Run: `pytest tests/test_contracts.py` (100% pass).

---

### WP-1: Static Semantic Type & Grain Analyzer (Layer 2A)
* **Goal:** Parse transformation SQL with SQLGlot and catch logical/semantic bugs *before* any data execution.
* **Files:** `src/verielt/static_analysis/semantic_checker.py`, `src/verielt/static_analysis/lineage.py`, `tests/test_semantic_checker.py`.
* **Requirements:**
  1. **AST Canonicalization (`lineage.py`):** Parse SQL with `sqlglot.parse_one(sql, read=dialect)`, normalize whitespace/casing/aliases where safe, and expose `canonical_ast_hash(sql, dialect) -> str`. Also extract input tables referenced in the query and validate they exist in `contract.inputs`.
  2. **Semantic Type Rules (`semantic_checker.py`):** Build a column metadata environment from `contract.inputs` (tracking `unit` and `additivity` through CTEs and aliases). Detect and return structured `SemanticViolation(rule_id, severity, message, sql_snippet)`:
     * `SEM001_NON_ADDITIVE_AGG`: Calling `SUM()` on a `non_additive` or `semi_additive` column, or `AVG()` on a `non_additive` column (e.g., averaging a pre-computed ratio/FX rate).
     * `SEM002_UNIT_MISMATCH`: Binary `+` or `-` (or `COALESCE` / `CASE` branches) combining expressions with incompatible non-null `unit` values (e.g., `USD + EUR`).
     * `SEM003_UNSAFE_JOIN_FANOUT`: A `JOIN` between table A and table B where the join equality keys on B do **not** form a superset of B's declared `grain` (meaning B can match multiple rows per row of A, silently multiplying measures in A), unless `transformation.allow_fanout: true` or B is pre-aggregated in a CTE grouped by the join keys.
     * `SEM004_CROSS_JOIN`: Explicit or implicit Cartesian product (`CROSS JOIN` or `JOIN` without `ON`/`USING`).
     * `SEM005_OUTPUT_SCHEMA_MISMATCH`: Projected output columns do not match `contract.output.columns`.
  3. Return `StaticCheckResult(passed: bool, violations: list[SemanticViolation])` where `passed` is `False` if any `ERROR`-level violation exists.
* **Acceptance Criteria & Verification:**
  * Unit tests proving each rule (`SEM001`–`SEM005`) catches a real buggy SQL snippet AND passes on a corrected version (including CTE pre-aggregation resolving `SEM003`).
  * Run: `pytest tests/test_semantic_checker.py`.

---

### WP-2: Invariant Evaluator & Property-Based Fuzzer (Layer 2B)
* **Goal:** Implement shared SQL invariant evaluation and an adversarial synthetic database generator that discovers concrete counterexamples breaking declared invariants.
* **Files:** `src/verielt/verification/invariants.py`, `src/verielt/verification/fuzzer.py`, `tests/test_fuzzer.py`.
* **Requirements:**
  1. **Invariant Evaluator (`invariants.py`):** Given an active `duckdb.DuckDBPyConnection` with input tables registered and output table registered as `__output__`, evaluate:
     * `conservation`: Execute `lhs` and `rhs` scalar queries; pass iff `abs(lhs - rhs) <= tolerance`.
     * `assertion`: Execute `sql` scalar query; pass iff result `== expected`.
     * `row_preservation`: Verify `COUNT(*)` of `__output__` equals `COUNT(*)` of target input table (or satisfies declared relation).
     * `reference_equivalence`: Execute `reference_sql` into `__ref_output__`, compare sorted rows/aggregates against `__output__` within numeric `tolerance` for float columns.
     * Also automatically verify **output grain uniqueness** (`COUNT(*) == COUNT(DISTINCT grain_cols)`) and **non-nullability** for all `nullable: false` output columns.
  2. **Adversarial Synthetic Fuzzer (`fuzzer.py`):**
     * Accept `contract`, `sql`, `num_cases: int = 50`, `seed: int = 42`.
     * For each test case, synthesize small tables (0 to 15 rows) in an in-memory DuckDB instance conforming strictly to `contract.inputs` schemas, `nullable` flags, and `grain` uniqueness.
     * **Critical Edge-Case Biasing:** Deliberately include edge cases across runs:
       * Empty tables (0 rows on one or both inputs).
       * Shared join keys with 1-to-0, 1-to-1, and **1-to-many** multiplicities across tables (crucial to trigger silent join fan-outs!).
       * Boundary numbers (`0.0`, `-0.01`, very small decimals, large numbers) and `NULL` values wherever `nullable: true`.
     * Run the transformation SQL and evaluate all invariants.
     * On first failure, **shrink** the failing input dataset (try dropping rows greedily while the failure still reproduces) so the returned `CounterexampleWitness` is minimal (e.g., 1 order row + 2 refund rows that prove double-counting!).
* **Acceptance Criteria & Verification:**
  * Given a buggy SQL joining `orders` directly to `refunds` (1-to-many) before summing `orders.gross_amount`, the fuzzer **must** reliably fail within `< 2 seconds` and return a shrunk counterexample witness with `<= 4` rows clearly demonstrating the fan-out bug.
  * Given the fixed SQL (pre-aggregating `refunds` by `order_id`), the fuzzer passes all 50 cases.
  * Run: `pytest tests/test_fuzzer.py`.

---

### WP-3: Fine-Grained Provenance Engine (Layer 3A)
* **Goal:** Capture tuple-level provenance linking each output row/group back to the exact input table rows that produced it.
* **Files:** `src/verielt/runtime/provenance.py`, `tests/test_provenance.py`.
* **Requirements:**
  1. For each input table registered in DuckDB, attach a deterministic row identifier column `_src_rid` (using the table's declared `grain` columns concatenated as a stable key, e.g., `order_id`, or `row_number()` if needed).
  2. Implement `capture_provenance(conn, sql, contract) -> ProvenanceResult`:
     * Use SQLGlot to inspect the SQL. For supported SPJA queries (including single-level CTEs + `JOIN` + `WHERE` + `GROUP BY` on `contract.output.grain`):
       * Rewrite/instrument the query to preserve output grain columns and append `LIST(DISTINCT <alias>._src_rid) AS _prov_<input_name>` for each referenced input table.
       * Materialize the mapping into a PyArrow table / Parquet sidecar (`output_grain_cols`, `_prov_<input_1>`, `_prov_<input_2>`, ...).
       * Set `mode = "tuple_level"`.
     * **Graceful Fallback:** If the query uses unsupported constructs (e.g., `RECURSIVE` CTEs, `UNION` across heterogeneous schemas, `PIVOT`, complex window frames), do **not** crash. Record `mode = "table_level_fallback"` and emit table-level provenance metadata with a clear `fallback_reason`.
  3. Include a self-consistency check in tests: for a `SUM()` aggregation, filtering the raw input table to only the `_prov_<input>` IDs for a given output grain key must reproduce the exact output aggregate!
* **Acceptance Criteria & Verification:**
  * Provenance capture succeeds in `tuple_level` mode on multi-table joined aggregations (both flat and CTE-based).
  * Recomputing an aggregate from traced source row IDs matches the published output cell value.
  * Fallback mode triggers cleanly on a `WITH RECURSIVE` query without raising exceptions.
  * Run: `pytest tests/test_provenance.py`.

---

### WP-4: Canonical Content Hashing & Cryptographic Attestation (Layer 3B)
* **Goal:** Provide deterministic, order-independent dataset hashing and Ed25519-signed Evidence Bundles.
* **Files:** `src/verielt/runtime/hashing.py`, `src/verielt/runtime/attestation.py`, `tests/test_hashing_attestation.py`.
* **Requirements:**
  1. **Logical Table Digest (`hashing.py`):**
     * Do **not** hash raw `.parquet` bytes (Parquet file metadata/compression can vary across runs).
     * Compute `compute_table_digest(parquet_path_or_arrow_table) -> tuple[int, str]` (returns `(row_count, sha256_hex)`):
       * Sort columns alphabetically by column name.
       * Include schema header (`col_name:arrow_type`) in the hash.
       * For each row, encode values canonically (normalize `-0.0` to `0.0`, ISO-8601 dates/timestamps, explicit null marker `\x00NULL\x00`), compute `row_hash = sha256(canonical_row_bytes)`.
       * Sort all `row_hash` values lexicographically (making the digest **row-order independent**).
       * Compute `final_digest = sha256(schema_digest + b"".join(sorted_row_hashes))`.
  2. **Key Management & Signing (`attestation.py`):**
     * `generate_keypair(out_dir)` creates `producer.key` (Ed25519 private PEM) and `producer.pub` (public PEM), plus `key_id = sha256(public_key_pem_bytes)`.
     * Canonicalize the Evidence Bundle `payload` via `json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")`.
     * Sign with Ed25519 and base64-encode into the `signature` block matching Section 2.2.
     * Implement `verify_bundle_signature(bundle: dict) -> bool`.
* **Acceptance Criteria & Verification:**
  * Two Parquet files with identical rows in **shuffled order** produce the **exact same** `logical_digest_sha256`.
  * Changing a single numeric value by `0.0001` or flipping a single `NULL` changes the digest.
  * Tampering with any field in `evidence.json` invalidates `verify_bundle_signature`.
  * Run: `pytest tests/test_hashing_attestation.py`.

---

### WP-5: Write-Audit-Publish (WAP) Pipeline Runner (Layer 3 Orchestrator)
* **Goal:** Tie Layers 1, 2, and 3 together into an atomic WAP execution engine that never publishes unverified data.
* **Files:** `src/verielt/runtime/wap_runner.py`, `tests/test_wap_runner.py`.
* **Requirements:**
  1. Implement `run_pipeline(contract_path, publish_dir, private_key_path, run_fuzzer=True, fuzz_cases=50) -> RunResult`:
     * **Step 1 (Load & Static Gate):** Load contract & SQL. Run WP-1 `semantic_checker`. If failed, abort immediately (nothing written to `publish_dir`).
     * **Step 2 (Pre-Flight Fuzz Gate):** If `run_fuzzer=True`, run WP-2 `fuzzer`. If a counterexample witness is found, abort and return witness (nothing written to `publish_dir`).
     * **Step 3 (WAP Stage — Write):** Create an isolated temporary staging directory `<publish_dir>/.staging/<run_id>/`. Load inputs into DuckDB, hash inputs via WP-4, execute SQL into `__output__`, export to staging Parquet.
     * **Step 4 (WAP Audit):** Run WP-2 `invariants` against real staged data. Run WP-3 `capture_provenance` and write provenance sidecar Parquet to staging.
     * **Step 5 (Attest & Atomic Publish):**
       * If **any** runtime invariant fails: keep staging artifacts for debugging (or write `failed_evidence.json` in `.staging/`), raise/return `AuditFailedResult`, and **guarantee `publish_dir` target files are untouched**.
       * If **all** checks pass: compute output & provenance digests, sign `evidence.json` with Ed25519 private key, and atomically move `<name>.parquet`, `<name>.provenance.parquet`, and `<name>.evidence.json` into `publish_dir`.
* **Acceptance Criteria & Verification:**
  * Failing static check, failing fuzzer, or failing runtime invariant leaves `publish_dir` completely clean (or preserves the previous valid published version untouched).
  * Passing run atomically produces the 3 artifacts (`*.parquet`, `*.provenance.parquet`, `*.evidence.json`).
  * Run: `pytest tests/test_wap_runner.py`.

---

### WP-6: Consumer Verifier, Provenance Tracer & Stakeholder Report (Layer 4)
* **Goal:** Enable technical consumers (pipelines/AI agents) to verify datasets cryptographically and business stakeholders to inspect plain-language proofs and trace numbers to raw rows.
* **Files:** `src/verielt/consumer/verifier.py`, `src/verielt/consumer/tracer.py`, `src/verielt/consumer/reporter.py`, `templates/verification_card.html.j2`, `tests/test_consumer_verifier.py`.
* **Requirements:**
  1. **Policy Verifier (`verifier.py`):** Implement `verify_dataset(parquet_path, evidence_path, policy_path) -> VerificationReport`:
     * Validate Ed25519 signature AND verify `signature.key_id` is in `policy.trusted_keys` (matching the actual public key bytes loaded from `public_key_path`, never blindly trusting the PEM embedded in the bundle!).
     * Recompute `compute_table_digest(parquet_path)` and assert it strictly equals `payload.artifacts.output.logical_digest_sha256`.
     * Check `static_checks.passed`, `fuzz_checks.passed` (if required), `runtime_invariants` (all passed + every `required_invariant_ids` present and passed), `provenance.mode == "tuple_level"` (if required), and `timestamp_utc` freshness (`<= max_age_hours`).
     * Return a detailed list of `CheckItem(name, passed, detail)` and overall `verified: bool`.
  2. **Provenance Tracer (`tracer.py`):** Implement `trace_output_row(published_dir, product_name, grain_filter: dict, raw_input_paths: dict | None = None) -> TraceResult`:
     * Query the published Parquet row matching `grain_filter` (e.g., `{"order_date": "2026-10-01"}`).
     * Query the provenance sidecar to retrieve the contributing source row IDs per input table.
     * If `raw_input_paths` are accessible, fetch and return the actual raw input rows (capped/paginated cleanly) so the stakeholder sees the exact underlying records.
  3. **HTML Verification Card (`reporter.py` + `verification_card.html.j2`):**
     * Generate a clean, self-contained HTML file (no external CDN dependencies, inline CSS) displaying:
       * Big verified/unverified badge + cryptographic signature & key fingerprint.
       * Plain-language table of all proven business invariants with exact reconciled figures (`LHS`, `RHS`, `Delta`, `Tolerance`).
       * Input snapshot digests & row counts.
       * Static & fuzzing check summary.
* **Acceptance Criteria & Verification:**
  * Modifying 1 row in the published Parquet file causes `verify_dataset` to fail on `OUTPUT_DIGEST_MISMATCH`.
  * Signing with an untrusted key causes `verify_dataset` to fail on `UNTRUSTED_KEY`.
  * Removing a required invariant causes `verify_dataset` to fail on `MISSING_REQUIRED_INVARIANT`.
  * `trace_output_row` returns the exact source `order_id`s and `refund_id`s contributing to a selected date.
  * HTML report renders cleanly with all invariant descriptions and reconciliation values.
  * Run: `pytest tests/test_consumer_verifier.py`.

---

### WP-7: CLI Interface & End-to-End "Catastrophic Bug" Showcase
* **Goal:** Wrap all capabilities into an ergonomic Typer CLI and ship a reproducible E2E example demonstrating all failure modes and happy paths.
* **Files:** `src/verielt/cli.py`, `examples/ecommerce_revenue/*`, `tests/test_e2e_scenarios.py`.
* **Requirements:**
  1. **CLI Commands (`verielt`):**
     * `verielt init-keys --out ./keys`
     * `verielt check <contract.yaml> [--fuzz-cases 50]` — Runs Layer 2 (static + fuzzing) and pretty-prints any semantic violations or minimal counterexample witness tables using `rich`. Exits `0` on pass, `1` on failure.
     * `verielt run <contract.yaml> --publish-dir ./published --key ./keys/producer.key` — Runs Layer 3 WAP pipeline. Exits `0` on publish, `1` on block.
     * `verielt verify <data.parquet> --evidence <evidence.json> --policy <policy.yaml>` — Runs Layer 4 automated verifier. Exits `0` on verified, `1` on rejected.
     * `verielt trace <published_dir> <product_name> --where "order_date=2026-10-01"` — Runs provenance drill-down and renders contributing raw rows.
     * `verielt report <evidence.json> --policy <policy.yaml> --out ./card.html` — Generates the stakeholder HTML Verification Card.
  2. **E2E Reference Scenarios (`tests/test_e2e_scenarios.py` using `examples/ecommerce_revenue/`):**
     * **Scenario 1 (Join Fan-Out Bug):** Naive join of `orders` + `refunds` (where one order has 2 partial refunds) inflates `gross_revenue`. Assert `verielt check` catches it via `SEM003_UNSAFE_JOIN_FANOUT` AND the fuzzer finds a minimal counterexample violating `inv_money_conservation`. Assert `verielt run` refuses to publish.
     * **Scenario 2 (Semantic Type Bug):** Query computes `SUM(fx_rate)` or adds a `USD` column to an `EUR` column. Assert `verielt check` blocks it statically via `SEM001` / `SEM002`.
     * **Scenario 3 (Valid Pipeline + Consumer Verification + Provenance Trace):** Fixed SQL (pre-aggregated refunds) passes `verielt check`, publishes via `verielt run`, passes `verielt verify` (exit `0`), traces a specific day's revenue back to exact order/refund IDs via `verielt trace`, and generates a valid HTML report via `verielt report`.
     * **Scenario 4 (Post-Publish Tampering Attack):** Tamper with 1 row in the published Parquet file (simulating silent corruption or rogue edit). Assert `verielt verify` immediately rejects it with exit code `1`.
* **Acceptance Criteria & Verification:**
  * Full test suite passes cleanly: `pytest -v`.
  * All CLI commands run cleanly via `uv run verielt ...` (or `python -m verielt ...`).

---

## 4. Guardrails & Explicit Non-Goals for Agents

Agents implementing v1 must strictly obey these constraints to prevent scope creep and brittle code:

1. **No External Services:** Do not require Docker, Postgres, Iceberg REST catalogs, Spark, or cloud buckets. DuckDB + local Parquet is the v1 execution substrate.
2. **No Custom Cryptography or ZK Circuits:** Use `cryptography`'s Ed25519 and Python `hashlib.sha256` exclusively. Leave ZK-SQL behind the `ProofBackend` protocol in `protocols.py` for v2.
3. **No SMT Solver Dependencies (e.g., Z3) in v1:** Use the SQLGlot static analyzer + DuckDB property-based fuzzer for Layer 2. Leave SMT equivalence checking behind the `FormalVerifier` protocol in `protocols.py` for v2.
4. **Never Trust Self-Declared Public Keys:** In `consumer/verifier.py`, always verify signatures against the public key loaded from the **consumer's** `policy.yaml`, never solely against the `public_key_pem` embedded inside `evidence.json`.
5. **Determinism Everywhere:** Seed all fuzzing RNGs (`seed=42` default), sort dictionary keys before JSON signing, and use order-independent row hashing so tests never flake across machines or OSes.
6. **Fail Closed:** If a static rule crashes, an invariant query errors, or a hash cannot be verified, the framework must treat the check as **FAILED** and block publication/consumption.

---

## 5. Definition of Done (v1 Release Checklist)
- [ ] `pytest -v` passes 100% across all 8 test modules in `< 15 seconds`.
- [ ] All 4 E2E scenarios in `test_e2e_scenarios.py` pass end-to-end via both Python API and CLI.
- [ ] Running `verielt check` on the buggy fan-out SQL outputs a human-readable counterexample table showing exact double-counted rows.
- [ ] Running `verielt report` produces a self-contained HTML Verification Card viewable offline in any browser.
- [ ] Code passes `ruff check` and type checking (`mypy src/verielt`).
