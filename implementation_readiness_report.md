# Goldfish Review Report: Stage 9 (Implementation Readiness)

**Target:** `docs/designs/verielt-v1.md` (lines 1243-1912, "Detailed Implementation Plan" to end of file)
**Round:** 1
**Mode:** Implementation plan only
**Goldfish context:** none (the doc has no links; the user supplied no extra files)

## Verdict

**Not ready to build.** 2 Blockers, 19 Major, 15 Nit after merging findings that more than one reviewer raised.

The file list is complete and most signatures are concrete. The plan fails in four ways:

1. **Two defects make correct code fail.** The shrink cap makes `hypothesis.find` raise instead of return (C1). The fuzzer has no value bounds, so the corrected SQL can fail its own invariants (C2). Both were reproduced (see "Spot checks").
2. **The build order breaks.** WP-0 cannot pass its own test: it needs files scheduled for WP-7 and imports modules built in WP-1 to WP-6 (C3).
3. **Interfaces are named but not specified.** The plan leaves the evidence schema, the canonical bytes, `audit`, the verifier, replay, the tracer and the provenance failure rules to the implementer (C5-C17).
4. **The Verification Plan claims more than the tests cover.** All three reviewers found this independently (C18).

## Reviewer Status

| Reviewer | Status | Raw findings |
| --- | --- | --- |
| `egm-implementation-readiness` (IR) | completed | 1 Blocker, 15 Major, 11 Nit |
| `egm-codebase-details` (CD) | completed | 1 Blocker, 14 Major, 12 Nit |
| `egm-style` (ST) | completed | 0 Blocker, 5 Major, 13 Nit |

Raw finding IDs below use `<reviewer>-<round>-<id>`, for example `ir-1-M3` means implementation readiness, round 1, Major 3. When reviewers gave the same issue different severities, the report uses the highest.

## Spot checks (Elephant)

Three findings rest on library behaviour. I ran each claim against the real libraries (DuckDB 1.5.5, Hypothesis 6.170.17, Jinja2 3.1.6). Scripts are in the session scratchpad.

| Claim | Result |
| --- | --- |
| A capped `find` condition that returns false raises (C1) | **Confirmed.** `max_shrink_runs` of 1 and 5 both raise `FlakyFailure: ... Failed on the first call but did not on a subsequent one`. A cap of 500 that never binds returns normally. |
| `to_json([a, b])` fails for grain columns of mixed type (C14) | **Confirmed.** VARCHAR+INTEGER and DATE+VARCHAR both give `Binder Error: Cannot deduce template type 'T' in function: 'list_value(T, [T...]) -> T[]'`. |
| 1e12 × 1e12 loses far more than 0.01 (C2) | **Confirmed.** One unit of float precision at 1e24 is 134,217,728. |
| NaN passes `gross_amount >= 0` and `fx_rate > 0` (C2) | **Confirmed.** DuckDB returns true for both. |
| DuckDB raises on DOUBLE overflow (C2, from `ir-1-B1`) | **Wrong.** `1e200 * 1e200` returns `inf`. The finding still holds: per design lines 685-686, a non-finite check value fails the check. |
| `select_autoescape()` skips a `.html.j2` template (N10) | **Confirmed.** It returns `False` for `verification_card.html.j2`. |
| `docs/users.md` states $0.01 as a business rule (C11) | **Partly.** Line 19 gives it as an example (`e.g.`) of an invariant a finance lead would accept, not as a stated rule. |

## Prioritized Findings

### 🔴 Blockers

#### C1. The shrink cap makes `hypothesis.find` raise instead of returning a witness

* **Reviewer lens:** `egm-codebase-details` (`cd-1-B1`)
* **Affected scope:** lines 1474-1485 (#22 `fuzzer.py`), 1780-1783 (#52 `test_fuzzer.py`), 1263-1265 (WP-2 note)
* **Discrepancy:** After shrinking, `find` replays the minimal example once more and returns only if the condition is still true. Once the cap is spent, the plan's condition "returns false without running anything", so the replay fails and Hypothesis raises `FlakyFailure`. The plan's own test, "`max_shrink_runs=1` still returns a failing witness", fails every time. So does any real run where the cap binds, which is the case Q14 exists for. "The witness comes from re-running the returned example once" has the same problem if that re-run goes through the capped condition.
* **Recommendation:** Cache condition results by a canonical encoding of the example (for example `json.dumps(v, sort_keys=True, default=str)`). A cache hit returns the stored result and does not count as a shrink run; the cap applies only to new examples. Re-run the witness through an uncapped function. Add a test that `max_shrink_runs=1` returns normally and that `shrink_runs` excludes cache hits.

#### C2. Fuzzer values have no bounds, so the corrected SQL can fail its own invariants

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details`, `egm-style` (`ir-1-B1`, `cd-1-M4`, routing note in `st-1-M1`)
* **Affected scope:** lines 1462-1472 (#21 `strategies.py`), 1655-1665 (#40 `contract.yaml`), 1777-1779 (#52)
* **Discrepancy:**
  * No range is set for DOUBLE, DECIMAL or INTEGER values. Line 1469 says only "boundary floats", and the Layer 2b pool (line 577) adds 1e12 to every numeric column, including `fx_rate`.
  * `gross_amount * fx_rate` near 1e24 has a precision step of about 1.3e8. Conservation and `reference_equivalence` add in a different order, so they can differ by far more than the absolute 0.01 tolerance on correct SQL.
  * Hypothesis's defaults include NaN and ±inf. NaN passes both per-row checks in DuckDB, then fails conservation as non-finite. Overflow gives `inf` with the same result.
  * Integers outside the column's width, and NaN DECIMALs, fail on insert, which the plan counts as a failure.
  * "Corrected SQL passes 50 cases" (#52, Goal 2) then depends on what seed 42 happens to draw.
  * The three dates, three currency codes and DECIMAL(p,s) parsing are not named.
* **Recommendation:** Give exact strategy parameters per type: finite floats (`allow_nan=False, allow_infinity=False`) with a stated magnitude bound such as 1e6, integers clamped to the type's width, and named pools. Either drop 1e12 for columns that feed a product, or add bounding per-row checks to the example contract. State whether invariant tolerances are absolute or relative.

### 🟡 Major

#### C3. The build order breaks: WP-0 cannot pass, and work packages cannot be built in isolation

* **Reviewer lens:** all three (`ir-1-M1`, `ir-1-M2`, `cd-1-M1`, `st-1-M3`, `st-1-M4`)
* **Affected scope:** lines 1252-1267 (Build order); #5, #6, #12, #18, #24, #40-#48, #49
* **Discrepancy:**
  * **Example files arrive too late.** WP-0 is done when `test_contracts.py` passes, and its first case loads the example. The loader fails on a missing SQL or ODCS file (design line 444), but `contract.yaml`, `odcs/refunds.yaml` and `models/*.sql` sit in WP-7. The note at 1266 brings forward only `conftest.py` and `make_data.py`, and only to WP-2. WP-1 and WP-2 tests also use the fan-out and corrected SQL.
  * **WP-0 imports modules that don't exist yet.** `src/verielt/__init__.py` re-exports functions built in WP-1 to WP-6, and any `from verielt.x import y` runs it first. `__main__.py` imports `cli.py` (WP-7), so `mypy src/verielt` fails until WP-7.
  * **Two package files have no work package.** `verification/__init__.py` and `runtime/__init__.py` appear in no row, though WP-0 puts `protocols.py` and `engine.py` inside them.
  * **Key code is in the wrong phase.** `load_policy` (WP-0) recomputes `key_id`, but `key_id_for` and key generation arrive in WP-3.
  * **WP-6 needs WP-7.** WP-6 tests use the `policy_path` fixture, which needs the init-policy logic that only the WP-7 CLI has (see C7).
  * **The table breaks its own path rule.** Line 1245 says paths are relative to the repository root. The table mixes paths relative to `src/verielt/`, bare filenames (`invariants.py`, `attestation.py`, `layout.py`) and root paths. `__init__.py` in WP-0 could mean any of six files. The standard allows globs (`contracts/*`, `consumer/*`) only for generated output.
* **Recommendation:** Put each example, fixture and SQL file in the first work package whose tests use it. State each `__init__.py`'s exports per work package: empty or WP-0-only at first, with later packages adding theirs. Assign the two missing `__init__.py` files. Make `key_id_for` available in WP-0, or move policy loading to WP-3. Replace globs and bare names with full root paths or entry numbers.

#### C4. Package re-exports create import cycles that depend on statement order

* **Reviewer lens:** `egm-codebase-details` (`cd-1-M2`)
* **Affected scope:** #5, #12, #24 (1497-1498), #25 (1502), #30
* **Discrepancy:** `engine.py` is the only module that opens DuckDB, so `fuzzer`, `input_checks`, `provenance`, `replay` and `tracer` all import `verielt.runtime.engine`. That runs `runtime/__init__.py` first, which imports `wap_runner` to re-export `run_pipeline`, which imports `verification.fuzzer`, which is still half loaded. `contracts.loader` → `runtime.attestation` → `runtime/__init__` → `wap_runner` → `contracts.loader` is a second cycle. Whether Python raises `ImportError` depends on statement order, and Ruff's `I` rules (enabled in #1) sort those statements.
* **Recommendation:** State the allowed import direction (results/evidence → contracts → static_analysis/verification → low-level runtime → `wap_runner` → consumer → cli). Export `run_pipeline` only from `verielt/__init__.py`. Keep `contracts` free of `runtime` imports.

#### C5. The evidence, policy and model schemas are left to `first-draft.md`

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M3`, `cd-1-M3`, part of `cd-1-N1`)
* **Affected scope:** #7 (1329-1336), #8 (1341-1344), #10 (1359-1362), #40 (1658-1661), #30, #32
* **Discrepancy:** `EvidencePayload` is "every field from first-draft §2.2 plus the Layer 3b additions", and `Requirements`, the output spec, metadata and the invariants also come from `first-draft.md`. This design revises that file in 12 places (1167-1182). The models forbid unknown fields and the payload is signed, so exact names, types and nesting matter. Gaps visible from this document alone:
  * `run_id` has no field, yet `VerificationReport`, `trace --run` and the card need it.
  * `run --no-fuzz` has no stated representation in `fuzz_checks`.
  * `failed_evidence.json` has no shape, including where an unexpected exception's text goes.
  * Built-in checks (output grain, not-null, types; input grain, non-null, relationships) have no IDs. Replay compares results by ID, so these must be stable and must not collide with user IDs.
  * `CheckResult` fields do not map clearly onto first-draft's `lhs_value`/`rhs_value`, and it is unclear whether `cases_tested` and `counterexamples` stay.
  * `models.py` lacks a metadata model, a `references` sub-model and per-type invariant models.
* **Recommendation:** In #8 and #10, write out every field (name, type, required or optional) for `EvidencePayload`, `Requirements`, the output spec, metadata and each invariant type. Mark the `first-draft.md` fields that are dropped. Add one JSON example with every key, and fixed IDs for built-in checks such as `output_grain` and `input_grain:<input>`.

#### C6. The rules for the signed bytes are not decided

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M4`, part of `cd-1-M3`)
* **Affected scope:** #8 (1345-1346), #13, #28 (1545), #30 (1572-1573)
* **Discrepancy:** `canonical_payload_bytes` fixes the `json.dumps` call but not its input. Open questions:
  * whether it takes a model or a dict (`fingerprint.py` also calls it with a contract);
  * whether the dump uses `model_dump(mode="json")`, and with or without `exclude_none`. The design needs `git_commit`, `git_dirty` and `fallback_reason` left out, while a check with a non-finite side records NULL (685-686). One `exclude_none` setting breaks one of those rules;
  * whether the verifier hashes the raw JSON or re-dumps the parsed model. If signer and verifier serialize different sources, defaults and missing-versus-null fields give different bytes.
* **Recommendation:** Specify the exact dump call and an omit-or-null rule for each optional field. Say what the verifier hashes, for example `json.loads(file)["payload"]` re-encoded with the same settings. Add a round-trip test (sign, write, `load_evidence`, verify) with git fields absent and one NULL check side.

#### C7. Writing the policy (`init-policy`) has no library home, and its defaults are unclear

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M5`, `cd-1-M10`)
* **Affected scope:** #12, #37 (1630-1634), #48 (1720-1721)
* **Discrepancy:** The CLI holds no logic, yet `init-policy` must compute the contract fingerprint and `key_id`, choose requirements and write YAML. No library function does this, but conftest's `policy_path` depends on it from WP-6. Undecided:
  * the default `required_invariant_ids`: first-draft's `["inv_money_conservation"]` fits only the example;
  * defaults for omitted `Requirements` fields such as `max_age_hours`;
  * whether `public_key_path` is written absolute or relative, and what `load_policy` resolves it against;
  * whether it overwrites an existing file.
* **Recommendation:** Add `write_policy(product, contract_path, public_key_path, out_path)` to `contracts/loader.py` or a new `contracts/policy.py`, with exact defaults, path rule and overwrite behaviour, in a work package before WP-6.

#### C8. Error types and their exit codes are undefined

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M6`, part of `cd-1-N1`, part of `cd-1-M7`)
* **Affected scope:** #8, #11, #12, #21, #30, #37
* **Discrepancy:** Five entries raise `ContractError`, `PolicyError` or `MalformedEvidence`, but no file defines them or a shared base. The CLI table gives only pass and fail codes, not whether a load error exits 1 with a message or escapes as a traceback. `run_pipeline`'s four statuses do not cover a failure before staging.
* **Recommendation:** Add `src/verielt/errors.py` (base `VerieltError`) to WP-0. State in #37 that any `VerieltError` prints its message and exits 1. State in #30 that load and fuzz-setup errors raise rather than return a status.

#### C9. The forced fuzz cases are undefined and can break the relationship guarantee

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M7`, `cd-1-M5`)
* **Affected scope:** #22 (1479-1480), #52 (1779-1781); design 592-595
* **Discrepancy:** "Each input empty in turn with the others holding one row" gives no row values. If the row fails a per-row check, it is deleted and the case becomes all-empty. With `orders` empty and one refund row, the refund has no parent, which contradicts Q7 and #52's "the witness obeys relationships". Also unstated: whether a forced failure skips `find` and becomes the witness directly, and whether forced cases count toward `examples_run`.
* **Recommendation:** Define the forced rows (the strategy's minimal example after per-row checks, or fixed values per type). Skip combinations where a parent is empty but its child is not, or apply the orphan cascade. State that a forced failure returns at once with `shrink_runs=0` and counts toward `examples_run`.

#### C10. The example contract and SQL files are described, not written out

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M8`, `cd-1-M11`)
* **Affected scope:** #40-#47 (1655-1713)
* **Discrepancy:**
  * #40 asks for "the Layer 1 contract in full", but the Layer 1 example (373-419) leaves out metadata, output and invariants, and its assumption SQL is a placeholder (line 409).
  * **Empty output gives NULL.** The all-empty forced case gives an empty `__output__`, so `SUM(...)` is NULL, which fails conservation unless wrapped in `COALESCE(..., 0)`.
  * **Reference SQL drops days.** #43 does not require a `LEFT JOIN` with `COALESCE(refunds, 0)`. An inner join drops days with orders but no refunds, so `reference_equivalence` fails on the corrected SQL.
  * **ODCS columns come in nullable.** #41 does not require `required: true`, so the fuzzer generates NULL `order_id` and `refund_amount`.
  * **Expected findings depend on wording.** #44-#47 promise specific SEM findings that depend on each query's exact shape.
* **Recommendation:** Include `contract.yaml`, `odcs/refunds.yaml` and the six SQL files word for word; they are short. Write every invariant's SQL with `COALESCE`.

#### C11. The tolerance rationale does not hold

* **Reviewer lens:** `egm-style` (`st-1-M1`)
* **Affected scope:** lines 1661-1665 (#40)
* **Discrepancy:** "0.0001 is too tight for float sums near 200,000" is not supported: rounding error over about 1,000 terms totalling 200,000 is around 2e-8. "The business rule `docs/users.md` quotes" overstates the source, which gives $0.01 as an example. If the real worry is the fuzzer's large values, that is C2, and there 0.01 is too tight, not too loose.
* **Recommendation:** Give one reason, for example "Tolerance 0.01 (one cent), matching the example invariant in `docs/users.md`." Settle the fuzzer case under C2.

#### C12. `audit` and `AuditOutcome` are underspecified

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M9`, `cd-1-M7`)
* **Affected scope:** #30 (1563-1568), #33 (1594-1596)
* **Discrepancy:** `audit(loaded_contract, input_tables) -> AuditOutcome` writes and re-reads the output Parquet and sidecar but takes no output folder, so `run` (staging) and `replay` (temp folder) cannot share it as written. `AuditOutcome`'s fields are never listed. Also unstated: whether `audit` stops after a failed input check (design 562-563 says it must), when the private key loads (before staging or at signing), and whether `audit` opens and locks its own connection.
* **Recommendation:** Add `out_dir: Path` (and `now`), list `AuditOutcome`'s fields (input checks, output fingerprint and row count, invariants, `ProvenanceResult`, provenance fingerprint, passed), and state the stop rule and key-loading point.

#### C13. Provenance failure rules and the fallback sidecar are undefined

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M10`, part of `cd-1-M12`, part of `cd-1-N2`)
* **Affected scope:** #27 (1528-1535), #34, #54
* **Discrepancy:**
  * Only errors while rewriting become a fallback. A DuckDB error while running the rewritten query could be a fallback or an audit failure; the plan does not say.
  * A grain-set mismatch "is a failure", but no `CheckResult` kind or `ProvenanceResult` field records it.
  * The fallback sidecar is written and fingerprinted, but its Parquet schema is never given.
  * The plan does not say what `trace` returns or exits with on a fallback run.
  * It is not said whether NULL lists from unmatched outer-join rows become `[]` before writing, which changes the fingerprint and what #54 checks.
* **Recommendation:** Decide each case. Add a `provenance` `CheckResult` kind. Give the fallback sidecar schema. Make `trace` exit 1 with a "table-level only" message on a fallback run. State `coalesce(_prov_t, [])` in the final projection.

#### C14. `_src_rid` fails at bind time for grains with mixed column types

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M11`, part of `cd-1-M12`)
* **Affected scope:** #27 (1530); design 612-615
* **Discrepancy:** `to_json([a, b])` builds a DuckDB list, which needs one element type. A grain such as (VARCHAR, INTEGER) or (DATE, VARCHAR) fails with a binder error (confirmed above). The tracer rebuilds the same expression over raw files, so the fix must live in one place.
* **Recommendation:** Specify `to_json([CAST(c1 AS VARCHAR), ...])` or a struct, and make #54's multi-column-grain test use mixed types.

#### C15. The verifier lacks reason codes for file-level failures and rules for which checks suppress others

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M12`, `cd-1-M8`)
* **Affected scope:** #29 (`resolve_target`), #32 (1584-1587), #56 (1832-1840)
* **Discrepancy:**
  * #56 expects exactly one code per tamper, while the verifier "collects every failure". No rule says whether `UNTRUSTED_KEY` suppresses `SIGNATURE_INVALID`, whether content checks run after a bad signature, or whether `MALFORMED_EVIDENCE` stops everything.
  * There is no code for an unreadable data file, a missing or garbled `CURRENT`, a missing run folder or evidence file, or a required sidecar that is absent.
  * The key-swap test yields `UNTRUSTED_KEY` only if `signature.key_id` changes too; otherwise it yields `SIGNATURE_INVALID`.
  * `resolve_target` does not say how it finds the sidecar when given an explicit data file.
* **Recommendation:** Add a table of which failures stop which later checks. Add codes such as `DATA_UNREADABLE` and `NO_CURRENT_RUN`. Specify the key-swap change and the sidecar path rule.

#### C16. Replay outcome rules are incomplete

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M13`, `cd-1-M9`)
* **Affected scope:** #33 (1593-1596), #57 (1845-1853)
* **Discrepancy:**
  * **Signature elided.** The parameters are written as `replay(...)`.
  * **Early stops have no outcome.** A bad signature or unapproved contract stops replay before any SQL runs, but this maps to none of the four outcomes or to an exit code.
  * **No precedence.** The plan does not say which outcome wins when versions and fingerprints both differ.
  * **Check values have no comparison rule.** Invariant `lhs`/`rhs`/`delta` values have no float rule, so cross-platform drift defeats `--accept-tolerance` even when output cells match.
  * **No data path.** Replay takes none, so it is unclear where it reads the published output.
  * **Formula and versions.** The relative-difference formula (denominator, zeros) is missing, and so is whether a different Hypothesis version matters when `run_fuzzer=False`.
  * **`--fuzz` cannot repeat the run.** It reuses the seed, but only `examples_run` is recorded, not `num_cases`.
  * **Helpers and test setup.** The shared `verifier.py` helpers are unnamed. The DuckDB-version test needs validly signed evidence with another version, and the plan does not say how to make it.
* **Recommendation:** Write the full signature. Define the early-stop outcome and precedence order. Set comparison rules: `passed` flags exact, numbers exact or within `accept_tolerance` when set. Record `num_cases`, and name the shared helpers.

#### C17. Tracer filter rules are undefined

* **Reviewer lens:** `egm-implementation-readiness`, `egm-codebase-details` (`ir-1-M14`, part of `cd-1-N2`)
* **Affected scope:** #34 (1601-1605), CLI table (858), #58
* **Discrepancy:** `grain_filter` has no declared type, and `--where "col=value"` takes one value, so a multi-column grain cannot be expressed. The plan does not say whether the filter must cover the full grain, what happens on several or zero matches, or what happens when a cast fails. The 100-row cap has no parameter.
* **Recommendation:** Use `grain_filter: dict[str, str]` covering the full grain, make `--where` repeatable, exit 1 on zero matches, and add `max_raw_rows: int = 100`.

#### C18. "Every fallback construct has a test" is false

* **Reviewer lens:** all three (`ir-1-M15`, `cd-1-M13`, `st-1-M2`)
* **Affected scope:** Verification Plan (1898-1900); #54 (1808-1810); #50
* **Discrepancy:** Layer 3a (641-644) lists ten fallback constructs. #54 tests four (recursive CTE, `UNION`, window function, `IN (SELECT ...)`). `INTERSECT`, `EXCEPT`, `PIVOT`, `UNPIVOT`, scalar subqueries and `LATERAL` have none. A missed scalar subquery or `LATERAL` is the dangerous case: the grain-set check still passes and the evidence claims `tuple_level` with incomplete lists. SEM004's "JOIN without ON/USING" form also has no test in #50. The style reviewer checked the other categories and found them fully covered (SEM000-SEM007, all 15 reason codes, 4 replay outcomes, 4 run statuses).
* **Recommendation:** Add one test per missing construct, or narrow the claim.

#### C19. Real inputs are never checked against the declared columns and types

* **Reviewer lens:** `egm-codebase-details` (`cd-1-M6`)
* **Affected scope:** #19 (1445-1451), #25 (1505-1506), #7 (`kind` list)
* **Discrepancy:** Input checks cover grain, non-null, relationships, per-row checks and assumptions, but nothing checks that each input Parquet file has the declared columns and types. `load_tables` copies Arrow types as they are (for example `timestamp[ns]` becomes TIMESTAMP_NS, a string date stays VARCHAR), so the SQL runs on types the fuzzer never generated. Missing columns, extra columns and type mismatches are left to the implementer. This may also be a gap in the design, not only the plan.
* **Recommendation:** Add an `input_schema` check with a kind and ID, an exact-set-or-superset rule, type comparison after DuckDB normalization (as in #20), a fail-or-cast rule, and tests in #51.

#### C20. Shared test helpers are missing, and fixture scope puts the time budget at risk

* **Reviewer lens:** `egm-codebase-details`, `egm-implementation-readiness` (`cd-1-M14`, `ir-1-N10`)
* **Affected scope:** #48 (1718-1722), #56, #57, #59; Verification Plan (1894-1895)
* **Discrepancy:** Many tests need evidence that the trusted key signs validly but that has been altered (failed checks, a missing invariant, fallback provenance, too old, future-dated, another DuckDB version). conftest has no helper for this, so each test file would write its own. Fixture scopes are not stated, nor whether `published` runs the fuzzer; about 30 consumer tests each running a fuzzed publish put the 15-second gate at risk. Tamper tests need their own copies, and `CliRunner` needs absolute paths or a change of folder.
* **Recommendation:** Add `resign_evidence(path, mutate, private_key)` with its signature. Make `published` session- or module-scoped with a per-test copy for tests that alter it, and pin `run_fuzzer=False` where the fuzzer is not needed.

#### C21. The 15-second suite limit names no reference machine

* **Reviewer lens:** `egm-style` (`st-1-M5`)
* **Affected scope:** lines 1894-1895, 1901-1902
* **Discrepancy:** WP-7 is done only when "the whole Verification Plan passes", so "under 15 seconds" becomes a gate that depends on hardware. #52 already puts the 2-second check behind `VERIELT_PERF=1` because runner speed varies; the same reasoning applies here. "On a developer laptop" names no machine either.
* **Recommendation:** Name a reference machine, or make 15 seconds a target measured under `VERIELT_PERF=1` that does not block completion.

### 🟢 Nits

| ID | Lens | Scope | Finding and fix |
| --- | --- | --- | --- |
| N1 | IR, CD (`ir-1-N1`, `cd-1-N8`) | #19, #26, #30 | The plan overrides the design without saying so: input checks move to `input_checks.py` (design 549 says `invariants.py`); `run_pipeline` adds `sql_path` and `seed` and returns `RunResult(status="audit_failed")` instead of `AuditFailedResult` (735); `sql_fingerprints(sql_text)` hashes decoded text, where design 465-466 says raw bytes, so CRLF or a BOM changes the hash. State that the plan wins, or update the design. |
| N2 | IR, CD (`ir-1-N2`, `cd-1-N7`) | #26 (1518-1519) | The table fingerprint byte layout is not fixed: header separator and framing (column names can contain `:` or `,`), raw or hex row hashes, NaN bit pattern, float32 width, list-count width, timestamp text per unit, the "fixed pyarrow options", and the literal `SignatureBlock.algorithm`. This is a signed, persistent format. |
| N3 | IR, CD (`ir-1-N3`, part of `cd-1-N9`) | #29, WP-3 | `layout.py` has no test until WP-5, and `product_dir` has no signature. |
| N4 | IR (`ir-1-N4`) | 1263-1265 | No procedure if a cap of 500 does not reach a 4-row witness: step size, ceiling, and what happens if the needed cap breaks the 2-second target. |
| N5 | IR, CD (`ir-1-N5`, `cd-1-N10`) | #10, #11, #19, #21 | A field named `schema` shadows `BaseModel.schema`; use `Field(alias="schema")`. Order composite keys by `primaryKeyPosition`. Say how `physicalType` is compared with a verielt type without DuckDB, and how NULL child keys are treated in relationship checks and the fuzzer. |
| N6 | IR, CD (`ir-1-N6`, `cd-1-N6`) | #31, #33, #57 | Re-exporting the `replay` function rebinds `verielt.consumer.replay` to the function, so dotted-string monkeypatching in #57 breaks. Name the patch target. |
| N7 | IR (`ir-1-N7`) | #35 | `VerificationReport` carries no payload, but the card needs it. Decide whether `render_card` reloads the evidence or the report carries it, and name the Jinja loader. |
| N8 | IR, CD (`ir-1-N8`, `cd-1-N11`) | #39 | Fx rates, ID formats and amount spread are not fixed. Nothing guarantees a refund on 2026-10-01, which #58 and e2e scenario 3 rely on; pin the twice-refunded order to that date. |
| N9 | IR, CD (`ir-1-N9`, `cd-1-N3`) | #30 (1569-1573) | `git status --porcelain` prints paths from the repository root, so comparing with paths relative to the SQL folder misses files. Use `git status --porcelain -- <files>`, treat any output as dirty, and say whether untracked files and data paths count. |
| N10 | CD (`cd-1-N5`) | #35, #36 | `select_autoescape()` does not escape a `.html.j2` file (confirmed). Specify `autoescape=True`. |
| N11 | CD (`cd-1-N4`) | #1, #37 | Ruff's `B008` flags Typer's `typer.Option(...)` defaults. Require the `Annotated[...]` style or set `extend-immutable-calls`. |
| N12 | CD (`cd-1-N12`) | #1, #5 | A typed library checked with `mypy --strict` should ship `src/verielt/py.typed`; it is not in the file list. |
| N13 | CD (`cd-1-N9`) | #54, #55, #58 | "Summing the traced rows reproduces gross_revenue" compares float sums added in a different order; give a tolerance. #54's "published output equals the unmodified SQL" needs the WP-5 runner. #55's "evidence that verifies" does not name the verify function. |
| N14 | IR (`ir-1-N11`) | #17, #19, #20, #27, #32, #37 | Smaller unstated behaviours: type comparison for `assertion` `expected`; global aggregates with no `GROUP BY` in the rewriter; SEM003 on joins of three or more tables; `CheckItem.name` values; whether `check` runs the fuzzer after a static failure (only e2e scenario 1 implies it). |
| N15 | ST (`st-1-N1` to `st-1-N13`, `ST` wording) | various | Wording fixes. **1246**: "Nothing exists yet" is false, since `docs/` exists; say "No package, test or example files exist yet". **1289-1291**: `uv.lock` claim too broad, as replay checks only DuckDB and Hypothesis versions. **"fixed"** means both "corrected" (1676, 1777) and "constant" (1265, 1346, 1517, 1647); use "corrected" for the repaired query. **Vague pointers** at 1346, 1397, 1469, 1517, 1578: name the source or list the four consumer functions. **1555**: "flush" should be `os.fsync`. **Absolutes** to soften: 1472 "never generates wrong data", 1566 "cannot drift apart", 1652 "holds no binary files", 1887 "prove", 1904 "readable". **1363**: say "the removed `require_valid_signature` field". **1613**: "author text" should be "untrusted free text". **1664**: drop "now". **1700**: "SEM001 (and SEM007)" is unclear on whether SEM007 is required. **1806**: "`SELECT DISTINCT` groups." is a fragment. **1776**: replace "don't flake". **Terms**: "fingerprint" vs "digest" and "folder" vs "directory" are mixed; "Unit Tests" (1894) also covers integration and e2e modules; "EGM" (1910-1912) is never spelled out. |

## Traceability Matrix

| Consolidated | Raw findings |
| --- | --- |
| C1 | `cd-1-B1` |
| C2 | `ir-1-B1`, `cd-1-M4`, `st-1-M1` (routing note) |
| C3 | `ir-1-M1`, `ir-1-M2`, `cd-1-M1`, `st-1-M3`, `st-1-M4` |
| C4 | `cd-1-M2` |
| C5 | `ir-1-M3`, `cd-1-M3` (schema parts), `cd-1-N1` (models) |
| C6 | `ir-1-M4`, `cd-1-M3` (serialization parts) |
| C7 | `ir-1-M5`, `cd-1-M10` |
| C8 | `ir-1-M6`, `cd-1-N1` (error types), `cd-1-M7` (errors before staging) |
| C9 | `ir-1-M7`, `cd-1-M5` |
| C10 | `ir-1-M8`, `cd-1-M11` |
| C11 | `st-1-M1` |
| C12 | `ir-1-M9`, `cd-1-M7` |
| C13 | `ir-1-M10`, `cd-1-M12` (sidecar, errors, mismatch), `cd-1-N2` (trace on fallback) |
| C14 | `ir-1-M11`, `cd-1-M12` (`_src_rid`) |
| C15 | `ir-1-M12`, `cd-1-M8` |
| C16 | `ir-1-M13`, `cd-1-M9` |
| C17 | `ir-1-M14`, `cd-1-N2` (filter) |
| C18 | `ir-1-M15`, `cd-1-M13`, `st-1-M2` |
| C19 | `cd-1-M6` |
| C20 | `cd-1-M14`, `ir-1-N10` |
| C21 | `st-1-M5` |
| N1-N15 | as listed in each row |
