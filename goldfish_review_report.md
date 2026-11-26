# Goldfish Annotated Review Report

**Status: resolved.** Auto-accepted on 2026-11-26: 35 findings fixed through 48 plan edits (E1-E48) and 11 Technical Plan edits (D1-D11). 0 contested (3 sub-points disputed inside fixed findings), 0 escalated, 1 declined (N15b), 0 left open. After the edits, the Detailed Implementation Plan runs from line 1257 to 2436. Checked after applying: code fences balance; the example YAML parses; all six example SQL files run on DuckDB 1.5.5, the corrected and reference queries agree (including a day with no refunds), and the fan-out query double-counts.

**Target:** `docs/designs/verielt-v1.md` (lines 1243-1912, "Detailed Implementation Plan" to end of file)
**Source findings:** `implementation_readiness_report.md` (round 1: 2 Blocker, 19 Major, 15 Nit)

## Summary

| Category | Count | Findings |
| --- | --- | --- |
| PROPOSE FIX | 35 | C1-C21, N1-N14, N15a |
| CONTEST | 0 whole findings; 3 sub-points inside C2, C5 and C10 (see each) | |
| ESCALATE | 0 | |
| DECLINE | 1 | N15b (the EGM footer) |

**How the edits are organised.** Each finding below names the edits that fix it. The edits themselves are in the **Edit set** at the end, written as the exact text that goes into the document:

- **E1-E48** change the plan (lines 1243-1912).
- **D1-D11** are small companion edits to the Technical Plan (lines 290-929). Without them the design would describe the broken shrink cap, the unbounded fuzz values and the old outcome lists, and would disagree with the plan. Skip the D edits if you want the Technical Plan left untouched; E1's "departs" note then needs those items added.

**Decisions made inside the fixes.** These are judgement calls, not facts. Each is marked **Decision** where it appears; check them before you accept:

1. Fuzz values are bounded: amounts within ±1e6, rates from 1e-6 to 100 (C2).
2. Every evidence field is always present, `null` when it does not apply. The git fields are no longer left out (C6).
3. `init-policy` requires every invariant in the contract, not only `inv_money_conservation` (C7).
4. An error while running the provenance query fails the audit. This follows the "fail closed" rule; the alternative was a table-level fallback (C13).
5. Two new reason codes, `NO_CURRENT_RUN` and `DATA_UNREADABLE` (C15).
6. A new replay outcome, `rejected`. The Hypothesis version only counts when replay re-runs the fuzzer (C16).
7. A new input check, `input_schema`, that compares each declared column's type and does not cast (C19).
8. The 15-second suite time becomes a target, not a pass condition (C21).

**Checked before proposing.** The C1 fix (a cache in front of the shrink cap) returns normally at caps of 0, 1, 5 and 500 with Hypothesis 6.170.17. The C14 fix (`to_json([CAST(c AS VARCHAR), ...])`) binds on DuckDB 1.5.5 and keeps `("a|b","c")` apart from `("a","b|c")`. The fuzz bounds in C2 keep products below 1e8, where one unit of float precision is about 1.5e-8.

## Prioritized Findings & AI Suggestions

### [C1] [`egm-codebase-details`] - Severity: Blocker
*   **Affected Scope:** [Lines 1474-1485](docs/designs/verielt-v1.md#L1474-L1485) (#22 `fuzzer.py`), [1770-1783](docs/designs/verielt-v1.md#L1770-L1783) (#52)
*   **Discrepancy Description:** After the cap, the condition returns false. Hypothesis replays the minimal example before `find` returns, gets false, and raises `FlakyFailure`.
*   **Rationale:** Reproduced: caps of 1 and 5 raise `FlakyFailure`. #52's "`max_shrink_runs=1` still returns a failing witness" fails every time.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid and reproduced. A cache keyed by the example lets the replay get its stored `true`; the cap applies only to examples not seen before. Tested: returns normally at every cap.
*   ***Proposed Edit:*** E18 (#22), E40 (#52), D1 (Layer 2b shrink cap).

### [C2] [`egm-implementation-readiness`, `egm-codebase-details`, `egm-style`] - Severity: Blocker
*   **Affected Scope:** [Lines 1462-1472](docs/designs/verielt-v1.md#L1462-L1472) (#21), [1655-1665](docs/designs/verielt-v1.md#L1655-L1665) (#40), [1770-1783](docs/designs/verielt-v1.md#L1770-L1783) (#52)
*   **Discrepancy Description:** No value bounds. The 1e12 pool value makes `gross_amount * fx_rate` reach 1e24, where float rounding dwarfs a 0.01 tolerance. NaN and infinity are possible, and NaN passes `>= 0` and `> 0`.
*   **Rationale:** The corrected SQL can fail its own invariants, so #52's "passes 50 cases" depends on the seed.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. **Partial contest:** `ir-1-B1` says DuckDB raises on DOUBLE overflow. DuckDB 1.5.5 returns `inf`, but the finding still holds, since a non-finite value fails the check (design lines 684-686). **Decision:** bound the values per type rather than make tolerances relative. Layer 2b defines tolerance as absolute, and bounds keep that meaning.
*   ***Proposed Edit:*** E17 (#21), E40 (#52), D3 (Layer 2b pool).

### [C3] [all three] - Severity: Major
*   **Affected Scope:** [Lines 1245-1267](docs/designs/verielt-v1.md#L1245-L1267) (Build order); #5, #6, #12, #18, #24, #40-#48
*   **Discrepancy Description:** WP-0's test needs example files placed in WP-7. WP-0's package root imports modules from WP-1 to WP-6, and `__main__.py` imports the WP-7 CLI. Two `__init__.py` files have no work package. `load_policy` (WP-0) needs `key_id_for` (WP-3). WP-6 needs init-policy logic from WP-7. The table mixes path bases and uses globs.
*   **Rationale:** Work packages cannot each end with passing tests as the plan promises.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid; checked against the table. The fix moves the example, conftest and `attestation.py` into WP-0, moves `__main__.py` to WP-7, and states each `__init__.py`'s exports per package. Files are named by entry number, which ties each to its full path.
*   ***Proposed Edit:*** E1 (Build order), E3 (#5), E19 (#24), E36 (#48).

### [C4] [`egm-codebase-details`] - Severity: Major
*   **Affected Scope:** #5, #12, [#24 (1494-1498)](docs/designs/verielt-v1.md#L1494-L1498), #25, #30
*   **Discrepancy Description:** `runtime/__init__.py` re-exports `run_pipeline`, so importing `runtime.engine` loads the runner, which loads the fuzzer, which imports `runtime.engine`: a cycle that depends on statement order.
*   **Rationale:** Ruff's `I` rules sort imports, so the order cannot be relied on.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. The fix states layered import rules and removes `run_pipeline` from `runtime/__init__.py`.
*   ***Proposed Edit:*** E1 (Import rules), E19 (#24), E3 (#5).

### [C5] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#7 (1323-1336)](docs/designs/verielt-v1.md#L1323-L1336), [#8 (1338-1348)](docs/designs/verielt-v1.md#L1338-L1348), [#10 (1356-1366)](docs/designs/verielt-v1.md#L1356-L1366)
*   **Discrepancy Description:** Evidence, policy and model schemas point to `first-draft.md`, which this design revises in 12 places. Unclear points: `--no-fuzz` in `fuzz_checks`, the shape of `failed_evidence.json`, IDs for built-in checks, the `CheckResult` mapping, and the missing metadata, references and per-type invariant models.
*   **Rationale:** The models forbid unknown fields and the payload is signed, so exact names matter.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid overall. **Partial contest:** `ir-1-M3` says `run_id` "has no home". `first-draft.md` §2.2 line 141 has `"run_id": "uuid-v4"`, and Layer 3b keeps first-draft's fields. That reviewer did not read `first-draft.md`. The fix writes out every field anyway, so `run_id` appears explicitly.
*   ***Proposed Edit:*** E5 (#7), E7 (#8), E8 (#10), E10 (#12, ID rule), E37 (#49).

### [C6] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#8 (1345-1346)](docs/designs/verielt-v1.md#L1345-L1346), #13, #28, [#30 (1569-1573)](docs/designs/verielt-v1.md#L1569-L1573)
*   **Discrepancy Description:** `canonical_payload_bytes` fixes the `json.dumps` call but not its input (model or dict), the dump options, the omit-or-null rule, or what the verifier hashes.
*   **Rationale:** Signer and verifier can produce different bytes for the same evidence.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. The fix takes plain JSON data. The signer passes `model_dump(mode="json")`, and the verifier passes the raw `payload` object from the file, which Python's `json` round-trips exactly. **Decision:** every field is always present, `null` when it does not apply. This removes the one-off rule that left git fields out, at the cost of a small departure from Layer 3b (D10).
*   ***Proposed Edit:*** E7 (#8), E25 (#30), E41 (#53, round-trip test), E43 (#55), D10.

### [C7] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** #12, [#37 (1627-1634)](docs/designs/verielt-v1.md#L1627-L1634), [#48 (1715-1722)](docs/designs/verielt-v1.md#L1715-L1722)
*   **Discrepancy Description:** No library function writes a policy, yet conftest needs one from WP-6. The defaults, the key-path rule and overwrite behaviour are open.
*   **Rationale:** The CLI holds no logic, so the logic has no home.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. Adds `write_policy` to `loader.py` in WP-0. **Decision:** `required_invariant_ids` lists every invariant in the contract. first-draft's `["inv_money_conservation"]` fits only the example, and for the example the new rule is stricter.
*   ***Proposed Edit:*** E10 (#12), E31 (#37), E36 (#48), E37 (#49), D11 (CLI table).

### [C8] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** #8, #11, #12, #21, #30, #37
*   **Discrepancy Description:** `ContractError`, `PolicyError` and `MalformedEvidence` have no home. Exit behaviour for load errors and failures before staging is undefined.
*   **Rationale:** Each command would handle errors its own way.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. Adds `errors.py` with a `VerieltError` base; the CLI turns any `VerieltError` into exit 1.
*   ***Proposed Edit:*** E6 (new #7a), E10, E23, E25, E31.

### [C9] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#22 (1479-1480)](docs/designs/verielt-v1.md#L1479-L1480), #52; design 592-595
*   **Discrepancy Description:** Forced cases have no row values. "Each input empty in turn" leaves orphan refunds when `orders` is empty. Whether a forced failure skips `find` and counts toward `examples_run` is unstated.
*   **Rationale:** The forced witness could break the relationship guarantee (Q7).
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. Inputs that reference an emptied input are emptied too, row values are fixed per type, and a forced failure returns at once.
*   ***Proposed Edit:*** E18 (#22), E40 (#52), D2.

### [C10] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#40-#47 (1655-1713)](docs/designs/verielt-v1.md#L1655-L1713)
*   **Discrepancy Description:** "The Layer 1 contract in full" does not exist, and the assumption SQL is a placeholder. The reference SQL's join type is open, the ODCS file need not mark columns `required`, and the expected SEM findings depend on each query's exact wording.
*   **Rationale:** An inner join in the reference query fails `reference_equivalence` on days with no refunds. Without `required: true`, the fuzzer makes NULL refund columns.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. **Partial contest:** `ir-1-M8(a)` says empty output makes the sums NULL. `first-draft.md` lines 119-120 already wrap both sides in `COALESCE`. The fix writes the files out word for word, which settles every point, and adds one units rule (E13) so each buggy query gives exactly its expected finding.
*   ***Proposed Edit:*** E33 (#40), E34 (#41), E35 (#42-#47), E13 (#16), E38 (#50).

### [C11] [`egm-style`] - Severity: Major
*   **Affected Scope:** [Lines 1661-1665](docs/designs/verielt-v1.md#L1661-L1665) (#40)
*   **Discrepancy Description:** "0.0001 is too tight for float sums near 200,000" is not true: rounding there is about 2e-8. `docs/users.md` gives $0.01 as an example, not a rule.
*   **Rationale:** The stated reason misleads the reader.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid; `docs/users.md` line 19 says "e.g.". The fix gives one honest reason.
*   ***Proposed Edit:*** E33 (#40).

### [C12] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#30 (1563-1568)](docs/designs/verielt-v1.md#L1563-L1568), #33
*   **Discrepancy Description:** `audit` takes no output folder, yet writes files. `AuditOutcome` has no fields. The stop rule after a failed input check and the point where the key loads are not stated.
*   **Rationale:** `run` and `replay` cannot share `audit` as written.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid.
*   ***Proposed Edit:*** E25 (#30).

### [C13] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#27 (1524-1535)](docs/designs/verielt-v1.md#L1524-L1535), #34, #54
*   **Discrepancy Description:** Several provenance cases are undecided: an error while running the rewritten query, how a grain mismatch is recorded, the fallback sidecar's schema, `trace` on a fallback run, and NULL versus `[]` for unmatched rows.
*   **Rationale:** Each choice changes the fingerprint or the evidence.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. **Decision:** a query error fails the audit through a new `provenance` check. The "Fail closed" rule (lines 341-344) says a query that errors is a failed check. The fallback sidecar has one `input` column, unmatched rows hold `[]`, and `trace` raises on a fallback run.
*   ***Proposed Edit:*** E22 (#27), E5 (#7), E29 (#34), E42 (#54), D6.

### [C14] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#27 (1530)](docs/designs/verielt-v1.md#L1530); design 612-615
*   **Discrepancy Description:** `to_json([a, b])` fails to bind for grain columns of different types.
*   **Rationale:** Confirmed on DuckDB 1.5.5: `Binder Error: Cannot deduce template type 'T'`.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid; the cast fix is tested.
*   ***Proposed Edit:*** E22 (#27), E42 (#54), D5.

### [C15] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** #29, [#32 (1580-1587)](docs/designs/verielt-v1.md#L1580-L1587), [#56 (1828-1840)](docs/designs/verielt-v1.md#L1828-L1840)
*   **Discrepancy Description:** No rule says which failures suppress others. There is no code for an unreadable data file or a missing `CURRENT`. The key-swap test gives `SIGNATURE_INVALID` unless `key_id` changes too, and the sidecar path for an explicit data file is open.
*   **Rationale:** #56 cannot expect "exactly the expected code".
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. **Decision:** two new codes, `NO_CURRENT_RUN` and `DATA_UNREADABLE`, plus skip rules for the cases where a later check cannot run.
*   ***Proposed Edit:*** E27 (#32), E24 (#29), E44 (#56), D7.

### [C16] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#33 (1589-1596)](docs/designs/verielt-v1.md#L1589-L1596), [#57 (1842-1853)](docs/designs/verielt-v1.md#L1842-L1853)
*   **Discrepancy Description:**
    *   Early stops have no outcome, and no precedence order is given.
    *   No float rule covers check values, and the published-output location and the relative-difference formula are missing.
    *   The fuzz re-run lacks `num_cases`, and it is unclear whether the Hypothesis version counts.
*   **Rationale:** Replay results would depend on the implementer.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. The plan's `replay(...)` also hides the signature that design line 794 already gives. **Decision:** a new `rejected` outcome for early stops. The Hypothesis version counts only when replay runs the fuzzer, since without the fuzzer Hypothesis does not affect the output. `delta` is not compared, because a near-zero difference drifts by a large relative amount.
*   ***Proposed Edit:*** E28 (#33), E45 (#57), E7 (`num_cases`), D8.

### [C17] [`egm-implementation-readiness`, `egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#34 (1598-1605)](docs/designs/verielt-v1.md#L1598-L1605), CLI line 858, #58
*   **Discrepancy Description:** `grain_filter` has no type, `--where` takes one value, and partial grains, no matches, cast failures and the 100-row cap parameter are undefined.
*   **Rationale:** A multi-column grain cannot be traced.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. The reviewers rated this Major and Nit; the higher rating stands.
*   ***Proposed Edit:*** E29 (#34), E46 (#58), D9.

### [C18] [all three] - Severity: Major
*   **Affected Scope:** [Verification Plan 1898-1900](docs/designs/verielt-v1.md#L1898-L1900), [#54 (1808-1810)](docs/designs/verielt-v1.md#L1808-L1810), #50
*   **Discrepancy Description:** Six of the ten fallback constructs and SEM004's "JOIN without ON/USING" have no test, yet the plan says every one does.
*   **Rationale:** A missed scalar subquery or `LATERAL` publishes wrong provenance labelled `tuple_level`.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid; checked against lines 641-644. Add the tests rather than narrow the claim.
*   ***Proposed Edit:*** E42 (#54), E38 (#50).

### [C19] [`egm-codebase-details`] - Severity: Major
*   **Affected Scope:** [#19 (1442-1451)](docs/designs/verielt-v1.md#L1442-L1451), #25, #7
*   **Discrepancy Description:** Nothing checks that input files have the declared columns and types; `timestamp[ns]` or a string date reaches the SQL unchecked.
*   **Rationale:** The SQL then runs on types the fuzzer never generated.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid; the Layer 2b input-check list has no such check. **Decision:** add `input_schema`. Declared columns must exist with the declared type after DuckDB normalises it; extra columns are allowed and nothing is cast. This is an addition to the design, so D4 adds it to Layer 2b.
*   ***Proposed Edit:*** E15 (#19), E5 (#7), E20 (#25), E39 (#51), D4.

### [C20] [`egm-codebase-details`, `egm-implementation-readiness`] - Severity: Major
*   **Affected Scope:** [#48 (1715-1722)](docs/designs/verielt-v1.md#L1715-L1722), #56, #57
*   **Discrepancy Description:** No helper re-signs altered evidence. Fixture scopes are unstated, and a fuzzed publish per test would break the time budget.
*   **Rationale:** Each test file would write its own signing code.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid.
*   ***Proposed Edit:*** E36 (#48), E44 (#56), E45 (#57).

### [C21] [`egm-style`] - Severity: Major
*   **Affected Scope:** [Lines 1894-1895, 1901-1902](docs/designs/verielt-v1.md#L1894-L1902)
*   **Discrepancy Description:** "Under 15 seconds" names no machine, yet gates WP-7.
*   **Rationale:** #52 already moved the 2-second check behind `VERIELT_PERF=1` for this reason.
*   ***AI Suggestion:*** PROPOSE FIX
*   ***Justification:*** Valid. **Decision:** make 15 seconds a target, not a pass condition, rather than name a machine nobody has agreed on.
*   ***Proposed Edit:*** E48.

### Nits

| ID | Lens | Suggestion | Justification | Edit |
| --- | --- | --- | --- | --- |
| N1 | IR, CD | PROPOSE FIX | The design and plan disagree in four places; D4 fixes one at its source, and E1's note states the rest. `sql_fingerprints` takes bytes, as design line 466 says. | E1, E12, D4 |
| N2 | IR, CD | PROPOSE FIX | A signed, persistent format with no fixed framing; cheap to settle now and costly to change later. | E21 |
| N3 | IR, CD | PROPOSE FIX | Layout tests join #53, and `product_dir` gets a signature. | E24, E41 |
| N4 | IR | PROPOSE FIX | Gives the steps if a cap of 500 is not enough, keeping Q14's ranking. | E1 |
| N5 | IR, CD | PROPOSE FIX | A `schema` alias, `primaryKeyPosition`, type normalisation through DuckDB, and NULL child keys. | E8, E9, E10, E15 |
| N6 | IR, CD | PROPOSE FIX | Names the patch target. | E26, E45 |
| N7 | IR | PROPOSE FIX | `VerificationReport` carries the evidence. | E27, E30 |
| N8 | IR, CD | PROPOSE FIX | Folded into the make_data rewrite. | E32 |
| N9 | IR, CD | PROPOSE FIX | Pathspecs and untracked files. | E25 |
| N10 | CD | PROPOSE FIX | Confirmed: `select_autoescape()` returns `False` for `.html.j2`. | E30 |
| N11 | CD | PROPOSE FIX | Typer `Annotated` form. | E31 |
| N12 | CD | PROPOSE FIX | Adds `py.typed`. | E4 |
| N13 | CD | PROPOSE FIX | Float tolerances in tests; moves the WP-5 assertion out of #54; names the verify function. | E42, E43, E46 |
| N14 | IR | PROPOSE FIX | Each item is one sentence. | E14, E16, E22, E27, E31 |
| N15a | ST | PROPOSE FIX | Wording fixes; most fall inside the rewrites above. | E1, E2, E11, E24, E25, E30, E32, E35, E40-E43, E47, E48 |
| N15b | ST | DECLINE | "EGM" in the footer (lines 1910-1912) is the drafting tool's provenance marker, set by the comment above it. | none |

---

## Edit set

Each edit gives its location and the exact new text. "Replace" swaps the whole entry body (the lines under its heading) or the quoted text.

### E1. Build order (replace lines 1245-1267, from "All paths are relative" to "extend them in WP-7.")

```markdown
All paths are relative to the repository root (currently `provable-sql/`).
No package, test or example files exist yet; every file below is new. In the
build order, `#N` means entry N under Target Files, which gives the full path;
`#5a` and `#7a` are entries added between existing numbers.

### Build order

Each work package ends with its tests passing. A package that adds to a file
an earlier package created says so in brackets.

| Package | Files | Depends on | Done when |
| --- | --- | --- | --- |
| WP-0 Scaffold, contracts, keys, example | #1-#3; #5 (WP-0 exports); #5a; #7; #7a; #8; #9-#13; #18 (empty); #23; #24 (`generate_keypair` only); #25; #28; #39-#47 (example generator, contract, ODCS file, six SQL files); #48 (WP-0 fixtures); #49 | none | `test_contracts.py` passes |
| WP-1 Static checks | #14-#17; #5 (adds `check_sql`); #50 | WP-0 | `test_semantic_checker.py` passes |
| WP-2 Checks and fuzzer | #19-#22; #18 (adds its exports); #5 (adds `fuzz`); #51; #52 | WP-0 | `test_input_checks_invariants.py` and `test_fuzzer.py` pass; shrink cap set |
| WP-3 Fingerprints and layout | #26; #29; #24 (adds `compute_table_digest`); #53 | WP-0 | `test_hashing_attestation.py` passes |
| WP-4 Provenance | #27; #54 | WP-0, WP-1 | `test_provenance.py` passes |
| WP-5 Runner | #30; #5 (adds `run_pipeline`); #48 (adds `published`); #55 | WP-1 to WP-4 | `test_wap_runner.py` passes |
| WP-6 Consumer tools | #31-#36; #5 (adds the four consumer functions); #48 (adds `resign_evidence`); #56-#58 | WP-3, WP-5 | `test_consumer_verifier.py`, `test_replay.py`, `test_trace_report.py` pass |
| WP-7 CLI, docs, end-to-end | #4; #6; #37; #38; #59 | all | the whole Verification Plan passes |

WP-1, WP-2 and WP-3 can run in parallel after WP-0. In WP-2, write the fan-out
fuzzer test first. It measures whether the default shrink cap of 500 gets the
witness to 4 rows (Q14) and sets the default before anything depends on it.
If 500 is not enough, raise the cap in steps of 500, up to 2,000, and keep the
smallest cap that reaches 4 rows. If that cap makes the `perf` test take more
than 2 seconds, keep the largest cap that stays under 2 seconds, change the
witness-size test to the size that cap reaches, and record both numbers under
Q14.

**Import rules.** A module imports only from its own layer or a lower one:
(1) `errors`, `results`, `evidence`; (2) `contracts`, `runtime.engine`,
`runtime.attestation`, `runtime.hashing`, `runtime.layout`; (3)
`static_analysis`, `verification`, `runtime.provenance`; (4)
`runtime.wap_runner`; (5) `consumer`; (6) `cli` and the package root. A
subpackage `__init__.py` re-exports only from layers 1-3, so importing
`verielt.runtime.engine` never loads the runner. No module inside the package
imports from the root `verielt` namespace.

**Where this plan departs from the Technical Plan.** The plan wins in these
places: `run_pipeline` also takes `sql_path` and `seed`, and returns
`RunResult` with a `status` field instead of `AuditFailedResult`; every
evidence field is always present, with `null` where a value does not apply,
so `fallback_reason` is `null` for a tuple-level run instead of left out; an
error while running the provenance query fails the audit, as the "Fail
closed" rule requires.
```

### E2. #2 `uv.lock`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: Pins exact versions for every install made with
    `uv sync`, so tests and producer runs use the same libraries on every
    machine. Replay compares only the DuckDB version, and the Hypothesis
    version when it re-runs the fuzzer; a consumer's own install need not
    match the lock file.
```

### E3. #5 `src/verielt/__init__.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: `__version__ = "0.1.0"` and the public API, each name
    added by the work package that builds it: `load_contract`, `load_policy`,
    `write_policy`, `generate_keypair` (WP-0); `check_sql` (WP-1); `fuzz`
    (WP-2); `run_pipeline` (WP-5); `verify_dataset`, `replay`,
    `trace_output_row`, `render_card` (WP-6).
```

### E4. New entry after #5

```markdown
#### 5a. `./src/verielt/py.typed` (Create)

*   **Type / Scope**: Typing marker.
*   **Proposed Changes**: An empty file (PEP 561), so `mypy` in projects that
    use verielt reads its type hints. Hatchling ships it with the package.
```

### E5. #7 `results.py`: replace the Proposed Changes text

```markdown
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
    `FuzzResult(passed, engine, engine_version, seed, num_cases, examples_run, discarded, max_shrink_runs, shrink_runs, witness)`.
```

### E6. New entry after #7

```markdown
#### 7a. `./src/verielt/errors.py` (Create)

*   **Type / Scope**: Error types.
*   **Proposed Changes**: `VerieltError(Exception)` and its subclasses
    `ContractError`, `PolicyError`, `MalformedEvidence`, `KeyFileError` (a key
    file that is missing, unreadable, not Ed25519, or would be overwritten)
    and `TraceError` (see #34). Library functions raise only these for
    problems in the user's files or arguments; any other exception is a bug.
```

### E7. #8 `evidence.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: Pydantic models that forbid unknown fields. Every
    field is required; a value that does not apply is `null`, never left out.
    *   `EvidenceBundle(schema_version: Literal["verielt-evidence/v1"], payload: EvidencePayload, signature: SignatureBlock)`.
    *   `SignatureBlock(algorithm: Literal["Ed25519"], key_id, public_key_pem, signature_b64)`.
    *   `EvidencePayload` keeps `first-draft.md` §2.2's fields, except that
        `fuzz_checks` takes the shape below (dropping `cases_tested` and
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
            `{passed, engine, engine_version, seed, num_cases, examples_run, discarded, max_shrink_runs, shrink_runs}`,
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
        including an unknown `schema_version`.
```

### E8. #10 `contracts/models.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: Pydantic models; every one forbids unknown fields, so
    typos and the removed `require_valid_signature` field fail at load.
    *   `DataProductContract(apiVersion: Literal["verielt/v1"], kind: Literal["DataProductContract"], metadata: MetadataSpec, inputs: dict[str, TableSpec], assumptions: list[AssumptionSpec] = [], transformation: TransformationSpec, output: OutputSpec, invariants: list[InvariantSpec])`.
    *   `MetadataSpec(name, version, owner, description: str | None = None)`.
    *   `TableSpec(path, grain: list[str] | None = None, columns: dict[str, ColumnSpec], odcs: OdcsRef | None = None, relationships: list[RelationshipSpec] = [], checks: list[RowCheckSpec] = [])`;
        `OutputSpec` is the same without `path`, `relationships` and `checks`.
    *   `ColumnSpec(type: str | None, nullable: bool | None, unit: str | None, unit_column: str | None, additivity: Literal["additive", "semi_additive", "non_additive"] | None, converts: ConvertsSpec | None)`;
        `type` and `nullable` may be omitted only for a column imported from
        ODCS. `ConvertsSpec(unit_column, to)`.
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
    `unit_column`, identifier names, `apiVersion` and `kind`. Rules that span
    tables run in `loader.py` after ODCS columns are merged.
```

### E9. #11 `contracts/odcs.py`: append to the Proposed Changes text

```markdown
    The grain is the `primaryKey: true` properties, ordered by
    `primaryKeyPosition` (file order where it is missing).
```

### E10. #12 `contracts/loader.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `load_contract(path, sql_override=None) -> LoadedContract(spec, base_dir, sql_path, sql_bytes, sql_text, reference_sql: dict[str, str], fingerprint)`.
    Reads YAML, resolves paths, merges ODCS imports (conflicts are errors),
    runs the cross-table load rules from Layer 1, reads the SQL files and
    computes the fingerprint. Type names are compared after
    `engine.normalize_type` (#25), for ODCS conflicts and relationship types
    alike. Load also fails on an ID that is not a plain identifier, or that
    equals a built-in check ID (`output_grain`, `output_not_null`,
    `output_types`, `provenance`).
    `load_policy(path) -> LoadedPolicy(spec, keys: dict[str, Ed25519PublicKey])`
    resolves each `public_key_path` against the policy file's folder, loads
    the key, recomputes its `key_id` with `attestation.key_id_for` and fails
    on a mismatch.
    `write_policy(product, contract_path, public_key_path, out_path) -> Path`
    is the `init-policy` logic. It writes a policy with `product_name`, the
    contract's fingerprint as the only approved one, the key, and the
    `Requirements()` defaults, except that `required_invariant_ids` lists
    every invariant ID in the contract. It writes `public_key_path` relative
    to the policy file's folder and refuses to overwrite an existing file.
    Failures raise `ContractError`, `PolicyError` or `KeyFileError` with the
    file path and the field path in the message.
```

### E11. #13 `contracts/fingerprint.py`: in the Proposed Changes text

Replace `canonical JSON (the evidence's settings) of the` with `canonical JSON (`canonical_payload_bytes`, #8) of the`.

### E12. #15 `static_analysis/lineage.py`: in the Proposed Changes text

Replace `` `sql_fingerprints(sql_text) -> tuple[str, str]` (raw and canonical); `` with `` `sql_fingerprints(sql_bytes) -> tuple[str, str]` (raw: SHA-256 of the bytes as read; canonical: from the UTF-8 text); ``.

### E13. #16 `static_analysis/units.py`: append to the Proposed Changes text

```markdown
    Where SEM002 or SEM007 fires, the result's unit becomes unknown, so one
    mistake gives one finding; #45-#47 rely on this.
```

### E14. #17 `static_analysis/semantic_checker.py`: append to the Proposed Changes text

```markdown
    In a chain of joins, each join's right side is checked as side B for
    SEM003, and every column from the sources joined before it counts as
    side A.
```

### E15. #19 `verification/input_checks.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: `check_inputs(conn, contract) -> list[CheckResult]`
    runs, per input in relationship order, the schema check, then the grain,
    non-null, relationship and per-row checks, then the multi-input
    assumptions (Layer 2b). The schema check (`input_schema:<input>`) passes
    when every declared column exists and its DuckDB type (`DESCRIBE`)
    equals the declared type after `engine.normalize_type`. Extra columns are
    allowed; nothing is cast. If any schema check fails, the other checks do
    not run and are recorded as failed with the error "input schema check
    failed". A relationship check ignores child rows whose key holds a NULL,
    as SQL foreign keys do. For the fuzzer:
    `drop_rows_failing_row_checks(conn, contract) -> None` (per-row deletions,
    then child cascade in relationship order) and
    `assumptions_hold(conn, contract) -> bool`. Every query error becomes a
    failed `CheckResult` with the error text.
```

### E16. #20 `verification/invariants.py`: append to the Proposed Changes text

```markdown
    `assertion` needs one row with one column, and passes when that value
    equals `expected`: numbers compare as numbers (`0` equals `0.0`);
    strings and booleans compare exactly.
```

### E17. #21 `verification/strategies.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `database_strategy(contract) -> SearchStrategy[dict[str, list[dict]]]`
    per Layer 2b, fuzzer step 1: inputs in relationship order, grain-unique
    rows, child keys drawn from parent keys, 0-15 rows per input, NULL only
    where the column is nullable. Every value is finite:
    *   DOUBLE: `floats(-1e6, 1e6, allow_nan=False, allow_infinity=False)`,
        mixed with the pool 0.0, -0.01, 1e-9 and 1e6. A `converts` column (a
        rate) draws instead from `floats(1e-6, 100)` and the pool 1e-6, 1.0
        and 100.
    *   DECIMAL(p, s): `decimals(places=s, allow_nan=False, allow_infinity=False)`
        within ±min(1e6, 10^(p-s) - 10^-s). Plain `DECIMAL` means DuckDB's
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
```

### E18. #22 `verification/fuzzer.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `fuzz(contract, sql, num_cases=50, seed=42, max_shrink_runs=500) -> FuzzResult`.
    Opens one connection, creates typed empty tables and locks it down.
    `evaluate(example) -> bool` replaces table contents with parameter-bound
    inserts (allowed after lock-down), applies per-row deletions, discards on
    broken assumptions, and runs the SQL and the checks.
    *   **Forced cases** run first, through `evaluate`: every input empty;
        then, for each input in relationship order, that input empty, every
        input that references it (directly or through others) empty, and
        every other input holding one row. That row holds VARCHAR `"a"`,
        INTEGER and BIGINT `1`, DOUBLE and DECIMAL `1.0`, BOOLEAN `true`, DATE
        `2026-10-01`, TIMESTAMP `2026-10-01 00:00:00` and, in a
        `unit_column`, `"USD"`; child key columns copy the parent's row.
        Identical databases run once. A forced case that fails becomes the
        witness at once: `find` is not called and `shrink_runs` is 0. Forced
        cases count toward `examples_run`, and toward `discarded` when an
        assumption rejects them.
    *   **Search.** `hypothesis.find` gets the Layer 2b settings,
        `random=random.Random(seed)`, and a condition that wraps `evaluate`
        with a cache and the shrink cap. The cache keys each example by
        `json.dumps(example, sort_keys=True, default=str)`. A key seen before
        returns its stored result without running anything and is not a
        shrink run. After the first failure each new key counts as one shrink
        run; once `max_shrink_runs` new keys have run, a new key returns false
        without running anything and is not stored. Before `find` returns,
        Hypothesis replays the example it chose; that example always ran
        before, so the cache answers true and `find` returns instead of
        raising `FlakyFailure`.
    *   **Witness.** `evaluate` runs once more, without the cap, on the
        returned example, to collect the rows and the failing checks.
```

### E19. #24 `runtime/__init__.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: Re-exports `generate_keypair` (WP-0) and
    `compute_table_digest` (WP-3). It does not re-export `run_pipeline`, so
    importing any runtime module never loads the runner (see Import rules).
```

### E20. #25 `runtime/engine.py`: append to the Proposed Changes text

```markdown
    `normalize_type(name) -> str` returns DuckDB's name for a type
    (`typeof(CAST(NULL AS <name>))`, so `FLOAT8` gives `DOUBLE`) on its own
    locked-down in-memory connection, and raises `ContractError` for an
    unknown type. `column_types(conn, table) -> dict[str, str]` reads
    `DESCRIBE <table>`.
```

### E21. #26 `runtime/hashing.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: `read_parquet(path) -> pa.Table` is the one Parquet
    reader: `pyarrow.parquet.read_table(path, use_threads=False, use_pandas_metadata=False)`.
    `table_digest(table) -> tuple[int, str]` implements Layer 3b's type
    folding, cell encoding and sorted row hashes, with these byte-level
    choices. Every length and count is 8-byte big-endian. The schema header
    is the column count, then, for each column sorted by name, its name and
    its folded type string, each as a length followed by UTF-8 bytes. Floats
    keep their width (4 or 8 bytes); NaN is written as `0x7FC00000` or
    `0x7FF8000000000000`. Timestamps carry as many fraction digits as their
    unit (0, 3, 6 or 9); zoned ones are converted to UTC and end in `Z`. The
    result is SHA-256 of the header followed by the sorted 32-byte raw row
    hashes.
    `compute_table_digest(path)` reads then hashes. The runner hashes inputs
    with `table_digest(read_parquet(path))` and loads that same Arrow table
    into DuckDB.
```

### E22. #27 `runtime/provenance.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `rewrite_for_provenance(sql, contract) -> Rewritten | Fallback` applies the
    Layer 3a rules using the lineage scope helpers. A query with aggregates
    and no `GROUP BY` counts as one group, so each `_prov_t` merges every
    row's list.
    `source_row_id(alias, grain) -> exp.Expression` builds `_src_rid`:
    `CAST(c AS VARCHAR)` for a one-column grain, and
    `to_json([CAST(c1 AS VARCHAR), CAST(c2 AS VARCHAR), ...])` for more, since
    a DuckDB list needs one element type. The tracer calls the same function.
    `capture_provenance(conn, sql, contract) -> ProvenanceResult(mode, fallback_reason, table, inputs, check)`
    runs the rewritten query into `__prov__`, keeps the grain and `_prov_*`
    columns, writes `coalesce(_prov_t, [])` so an unmatched outer-join row
    holds an empty list, and checks that the grain-key sets match
    `__output__`. `check` is the `provenance` `CheckResult`. It fails, with
    the error text or the count of unmatched keys, when the rewritten query
    errors or the sets differ, and the audit then fails. An exception while
    rewriting becomes a fallback whose reason is the exception text; the
    fallback sidecar has one column, `input` (VARCHAR), with one row per
    contract input, and `check` passes.
```

### E23. #28 `runtime/attestation.py`: in the Proposed Changes text

Replace `refuses to overwrite and writes the private key with mode 0600.` with `refuses to overwrite (`KeyFileError`) and writes the private key with mode 0600.`

### E24. #29 `runtime/layout.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: The Layer 3c layout:
    `product_dir(publish_dir, product) -> Path`;
    `new_staging_dir(product_dir) -> tuple[str, Path]`;
    `promote(product_dir, run_id)`: a folder rename, then `CURRENT.tmp` is
    written, passed to `os.fsync`, and moved onto `CURRENT` with
    `os.replace`; `resolve_current(product_dir) -> Path`, which raises
    `VerieltError` when `CURRENT` is missing or empty or names a missing run
    folder; and
    `resolve_target(target, evidence_path) -> ArtifactPaths(data, provenance, evidence)`.
    For an explicit data file `X.parquet`, the sidecar is
    `X.provenance.parquet` in the same folder. Run IDs are UUIDv4 strings.
```

### E25. #30 `runtime/wap_runner.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `run_pipeline(contract_path, publish_dir, private_key_path, *, sql_path=None, run_fuzzer=True, fuzz_cases=50, seed=42, now=None) -> RunResult(status, run_id, run_dir, staging_dir, static, fuzz, input_checks, invariants, provenance_mode, evidence_path)`,
    where `status` is `published`, `blocked_static`, `blocked_fuzz` or
    `audit_failed`. Before step 1 it loads the contract, the SQL and the
    private key; a problem there raises `VerieltError`, and nothing is
    written.
    `audit(loaded, input_tables: Mapping[str, pa.Table], out_dir: Path) -> AuditOutcome(passed, stage, input_checks, output_row_count, output_digest, invariants, provenance: ProvenanceResult, provenance_row_count, provenance_digest)`
    performs steps 4 and 5 of Layer 3c on its own connection (`connect`,
    `load_tables`, `lock_down`) and writes `<product>.parquet` and
    `<product>.provenance.parquet` into `out_dir`. It stops after a failed
    input check without running the SQL; `stage` names the step that failed,
    or is `None`. `run` passes the staging folder and `replay` a temporary
    folder, so both share the audit code. Any unexpected exception after
    staging starts is recorded in `failed_evidence.json` (`FailedRun`, #8)
    with stage `exception`, and returned as `audit_failed`.
    Before signing, it records `git_commit` (`git rev-parse HEAD` in the SQL
    file's folder) and `git_dirty`: true if
    `git status --porcelain --untracked-files=all -- <files>`, run in that
    folder, prints anything for the SQL file, the contract or any file the
    contract references (reference SQL and ODCS files, not input data). Each
    git call has a 5-second timeout. If git is missing, the folder is outside
    a work tree, or a call fails, both fields are `null`. They never fail a
    run.
```

### E26. #31 `consumer/__init__.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: Re-exports `verify_dataset`, `replay`,
    `trace_output_row` and `render_card`. The attribute
    `verielt.consumer.replay` is therefore the function; code that needs the
    module uses `importlib.import_module("verielt.consumer.replay")`.
```

### E27. #32 `consumer/verifier.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `verify_dataset(target, policy_path, evidence_path=None, now=None) -> VerificationReport(verified, product, run_id, evidence: EvidenceBundle | None, items: list[CheckItem(name, reason_code, passed, detail)])`
    runs the checks in the Layer 4 table, in that order, and never raises for
    a problem in the target's files. `CheckItem.name` is one of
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
    `check_signature(bundle, raw_payload, policy) -> list[CheckItem]` and
    `check_product_and_contract(payload, policy) -> list[CheckItem]` are
    public, so `replay` reuses them.
```

### E28. #33 `consumer/replay.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `replay(contract_path, evidence_path, policy_path, input_overrides=None, sql_path=None, run_fuzzer=False, accept_tolerance=None, now=None) -> ReplayReport(outcome, exit_code, differences, max_float_rel_diff, versions)`
    per Layer 4. It reuses `check_signature` and `check_product_and_contract`
    from `verifier.py` and `audit` from `wap_runner.py`, and writes nothing
    outside a temporary folder. Rules the Layer 4 text leaves open:
    *   **Order.** A failed signature, product or contract-approval check
        gives `rejected` (exit 1) before any SQL runs. A contract, SQL or
        input fingerprint that differs from the evidence gives
        `not_reproduced`, naming it, also before any SQL runs. Otherwise the
        audit runs. If the DuckDB version differs from the evidence, or the
        Hypothesis version differs and `run_fuzzer` is set, the outcome is
        `inconclusive`, with the comparison still shown. Otherwise the
        comparison decides between `reproduced`,
        `reproduced_within_tolerance` and `not_reproduced`.
    *   **Comparison.** Output and provenance fingerprints, then each check
        result by ID. `passed` must match exactly. `lhs`, `rhs` and
        `observed` must match exactly or, for floats when `accept_tolerance`
        is set, within it. `delta` is not compared, since it follows from
        `lhs` and `rhs`. The relative difference of two floats is 0 when they
        are equal, else `|a - b| / max(|a|, |b|)`.
    *   **Published output.** When output fingerprints differ, replay reads
        the published file from the evidence file's folder, at
        `artifacts.output.path`, and joins it with the re-run output on
        grain.
    *   **Fuzz.** With `run_fuzzer`, the fuzzer runs with the recorded `seed`
        and `num_cases`, and `passed`, `examples_run`, `discarded` and
        `shrink_runs` are compared. If the evidence has `fuzz_checks: null`,
        the report says so and skips the fuzz comparison.
```

### E29. #34 `consumer/tracer.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `trace_output_row(published_dir, product_name, grain_filter: Mapping[str, str], raw_input_paths: Mapping[str, Path] | None = None, run_id: str | None = None, max_raw_rows: int = 100) -> TraceResult(output_row, source_ids: dict[str, list[str]], raw_rows: dict[str, list[dict]], raw_totals: dict[str, int], changed_inputs: list[str])`
    per Layer 4. `grain_filter` must name every output grain column; its
    values are cast to the grain columns' types before matching, so
    `"2026-10-01"` matches a DATE. It raises `TraceError` when a grain column
    is missing from the filter, a value cannot be cast, no output row
    matches, or the run's provenance is `table_level_fallback` (the message
    gives the fallback reason). Raw rows are found by computing
    `source_row_id` (#27) over the raw file.
```

### E30. #35 `consumer/reporter.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**:
    `render_card(target, policy_path, out_path, evidence_path=None, now=None) -> VerificationReport`
    runs `verify_dataset` and renders the template from `report.evidence`;
    when that is `None`, the card shows only the unverified badge and the
    failures. The Jinja environment is
    `Environment(loader=PackageLoader("verielt", "templates"), autoescape=True)`:
    `select_autoescape()` would not escape a `.html.j2` file, and contract
    descriptions are untrusted free text. It writes one file.
```

### E31. #37 `cli.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: A Typer app with the commands in the CLI table. Each
    command calls the library function, prints with `rich` (a violations
    table; one table per witness input; failing checks with both sides;
    verification items with reason codes), and exits with the code in the
    table. A `VerieltError` prints its message to stderr and exits 1; any
    other exception is a bug and keeps its traceback. `check` runs the fuzzer
    even when the static checks fail, so both results print. `init-policy`
    calls `write_policy` (#12). Parameters use the
    `Annotated[..., typer.Option(...)]` form, so Ruff's B008 rule does not
    fire. The CLI holds no logic beyond parsing arguments, printing and exit
    codes.
```

### E32. #39 `make_data.py`: replace the Proposed Changes text

```markdown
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
```

### E33. #40 `contract.yaml`: replace the Proposed Changes text

````markdown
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
````

### E34. #41 `odcs/refunds.yaml`: replace the Proposed Changes text

````markdown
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
````

### E35. #42-#47 SQL files: replace each entry's Type / Scope and Proposed Changes

Shared CTE used by #42, #45, #46 and #47:

```sql
WITH refund_totals AS (
  SELECT order_id, SUM(refund_amount) AS refund_total
  FROM refunds
  GROUP BY order_id
)
```

**#42 `mart_daily_revenue.sql`.** Type / Scope: "Example SQL (corrected)." Proposed Changes: "This file, word for word. Expected: passes `check`, publishes with `run`."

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

**#43 `ref_daily_revenue.sql`.** Proposed Changes: "This file, word for word. The `LEFT JOIN` keeps days with no refunds."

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

**#44 `buggy_fanout.sql`.** Proposed Changes: "This file, word for word. Joining refunds straight to orders repeats an order once per refund, so its amount counts twice. Expected: SEM003 only, and a fuzz witness breaking `inv_money_conservation`."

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

**#45 `buggy_sum_fx_rate.sql`.** Proposed Changes: "The shared CTE, then the select below. Expected: SEM001 and SEM007, nothing else."

```sql
SELECT
  o.order_date,
  SUM(o.gross_amount) * SUM(o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount) * SUM(o.fx_rate) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
```

**#46 `buggy_unit_mix.sql`.** Proposed Changes: "The shared CTE, then the select below. Expected: SEM002 only."

```sql
SELECT
  o.order_date,
  SUM(o.gross_amount * o.fx_rate) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount - COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
```

**#47 `buggy_unconverted_currency.sql`.** Proposed Changes: "The shared CTE, then the select below. Expected: SEM007 only."

```sql
SELECT
  o.order_date,
  SUM(o.gross_amount) AS gross_revenue,
  SUM(COALESCE(rt.refund_total, 0)) AS total_refunds,
  SUM(o.gross_amount) - SUM(COALESCE(rt.refund_total, 0)) AS net_revenue
FROM orders o
LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
GROUP BY o.order_date
```

In the document, each SQL block goes under its entry, indented to sit inside the Proposed Changes bullet, with the shared CTE written out in full in each file.

### E36. #48 `tests/conftest.py`: replace the Proposed Changes text

```markdown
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
        `shutil.copytree` copy for tests that change files.
    *   WP-6: `resign_evidence(evidence_path, mutate, private_key_path) -> None`
        loads the file as JSON, calls `mutate(payload)` on the payload dict,
        signs the result with `canonical_payload_bytes` and the given key,
        and writes it back.
```

### E37. #49 `tests/test_contracts.py`: append to the Proposed Changes text

```markdown
    An ID containing `:` or equal to `output_grain` fails to load.
    `write_policy` writes a policy that `load_policy` loads, with a relative
    key path and every invariant ID required, and refuses to overwrite.
```

### E38. #50 `tests/test_semantic_checker.py`: in the Proposed Changes text

Replace `SEM004: cross join and comma join without equality fail;` with `SEM004: cross join, a JOIN without ON or USING, and a comma join without equality each fail;`. Append: `Each example query #44-#47 gives exactly the findings its entry expects.`

### E39. #51 `tests/test_input_checks_invariants.py`: append to the Proposed Changes text

```markdown
    `input_schema` fails on a missing declared column, a DATE column stored
    as VARCHAR, and a TIMESTAMP column stored as `timestamp[ns]`, and passes
    with an extra column; after a schema failure the other input checks are
    recorded as failed without running. The relationship check ignores a
    NULL child key. `assertion` with `expected: 0` passes on a query that
    returns `0.0`.
```

### E40. #52 `tests/test_fuzzer.py`: replace the Proposed Changes text

```markdown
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
    reports `discarded > 0`. `max_shrink_runs=1` returns normally, without
    `FlakyFailure`, with a failing witness and `shrink_runs <= 1`; examples
    answered from the cache do not count toward `shrink_runs`.
```

### E41. #53 `tests/test_hashing_attestation.py`: edits to the Proposed Changes text

Replace `Same digest for` with `Same fingerprint for` and `Different digest for` with `Different fingerprint for`. Append:

```markdown
    Round trip: a payload whose git fields and one check side are `null` is
    signed, written, read with `load_evidence`, and verifies over the raw
    payload. Layout: `new_staging_dir` creates `.staging/<run_id>/` with a
    UUIDv4 ID; `promote` moves it to `runs/<run_id>/` and `CURRENT` names it;
    `resolve_current` raises on a missing, empty or dangling `CURRENT`;
    `resolve_target` finds `X.provenance.parquet` next to an explicit
    `X.parquet`.
```

### E42. #54 `tests/test_provenance.py`: replace the Proposed Changes text

```markdown
*   **Proposed Changes**: A flat join with `GROUP BY` gives `tuple_level`, and
    summing the traced `gross_amount * fx_rate` reproduces `gross_revenue`
    within 1e-9. In the pre-aggregated refunds CTE, refund IDs reach the outer
    row, and summing them reproduces `total_refunds` within 1e-9. Unmatched
    left-join rows hold `[]`, not NULL. A self-join merges lists.
    `SELECT DISTINCT` merges the lists of the rows it collapses, as
    `GROUP BY` does. An aggregate with no `GROUP BY` gives one row holding
    every source ID. Lists are sorted and identical across two runs.
    Multi-column grain IDs over a VARCHAR and an INTEGER column bind without
    error and don't collide. A forced grain-set mismatch and a rewritten query
    that errors each fail the `provenance` check. A recursive CTE, `UNION`,
    `INTERSECT`, `EXCEPT`, `PIVOT`, `UNPIVOT`, a window function,
    `IN (SELECT ...)`, a scalar subquery and `LATERAL` each give
    `table_level_fallback` with a reason naming the construct and a sidecar
    with one `input` column, and raise nothing.
```

### E43. #55 `tests/test_wap_runner.py`: edits to the Proposed Changes text

*   Replace `produces evidence that verifies with digests matching the files` with `produces evidence that `verify_dataset` accepts, with fingerprints matching the files`.
*   Replace `give identical output and provenance digests` with `give identical output and provenance fingerprints`.
*   Replace `Outside a repository both fields are absent and the run still publishes.` with `Outside a repository both fields are `null` and the run still publishes. The published output equals the output of the unmodified SQL. A missing private key raises `KeyFileError` before anything is written.`

### E44. #56 `tests/test_consumer_verifier.py`: replace the Proposed Changes text

```markdown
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
    alone; doing the same but keeping the trusted `key_id` gives
    `SIGNATURE_INVALID`. A file with several problems reports all of them.
```

### E45. #57 `tests/test_replay.py`: replace the Proposed Changes text

```markdown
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
    publish folder.
```

### E46. #58 `tests/test_trace_report.py`: edits to the Proposed Changes text

Replace `and the raw rows sum to the published values` with `and the raw rows sum to the published values within 1e-9`. After `` `run_id` selects an earlier run. `` insert: `A filter missing a grain column, a value that cannot be cast, no matching row, and a run with table-level provenance each raise `TraceError`.`

### E47. #59 `tests/test_e2e_scenarios.py`: in the Proposed Changes text

Replace `to prove the module entry point works.` with `to check the module entry point.` Replace `` `trace` prints the order and refund IDs for 2026-10-01 `` with `` `trace --where order_date=2026-10-01` prints the order and refund IDs ``.

### E48. Verification Plan (lines 1894-1905): edits

*   Replace `*   **Unit Tests**: `uv run pytest -v`. All 11 test modules pass in under 15 seconds.` with:

    ```markdown
    *   **Test suite**: `uv run pytest -v`; all 11 test modules pass. The suite
        should finish in under 15 seconds on a developer laptop. That is a
        target to watch, not a pass condition; only the `perf` test asserts a
        time.
    ```

*   Replace `prints a readable witness table showing the double-counted rows` with `prints a witness table with one order row and its two refund rows`.

### Companion edits to the Technical Plan

**D1. Layer 2b, shrink cap (lines 589-590).** Replace `the condition returns false without running anything, so `find` keeps the smallest failing case found so far.` with `the condition returns false for any example it has not run before, without running it. Results are cached by example, so an example that already ran returns its stored result, and `find` keeps and returns the smallest failing case found so far.`

**D2. Layer 2b, forced cases (lines 593-594).** Replace `every input empty, and each input empty in turn with the others holding one row.` with `every input empty, and each input empty in turn, with the inputs that reference it also empty and the others holding one row (the plan's #22 gives the values).`

**D3. Layer 2b, value pool (lines 576-577).** Replace `and numeric columns often from 0.0, −0.01, 1e-9 and 1e12.` with `and numeric columns often from 0.0, −0.01, 1e-9 and 1e6 (rates from 1e-6, 1.0 and 100). Every value is finite and bounded, so float rounding cannot break an absolute tolerance (the plan's #21 gives the bounds).`

**D4. Layer 2b, input checks (line 549 and the list below it).** Replace `**Input checks (`invariants.py`, used by `run` and `replay`).**` with `**Input checks (`input_checks.py`, used by `run` and `replay`).**` and insert as the first bullet: `*   Each input has every declared column, with the declared type after normalising both through DuckDB. Extra columns are allowed; nothing is cast. If this fails, the other input checks do not run.`

**D5. Layer 3a, source row IDs (lines 613-614).** Replace `or `to_json([...])` of the grain values for a multi-column grain.` with `or `to_json([...])` of the grain values, each cast to VARCHAR, for a multi-column grain (a DuckDB list needs one element type).`

**D6. Layer 3a, fallback (line 645).** Replace `The sidecar then lists only the input tables.` with `The sidecar then has one `input` column with one row per contract input.`

**D7. Layer 4, verifier table (lines 777-792).** Insert as the first row: `| `CURRENT` names an existing run (product-folder targets) | `NO_CURRENT_RUN` |`. Insert after the `CONTRACT_NOT_APPROVED` row: `| The data file, and the sidecar when required or named in the evidence, can be read | `DATA_UNREADABLE` |`.

**D8. Layer 4, replay outcomes (lines 812-820).** Insert before the `reproduced` bullet: `*   `rejected`: the signature, product or contract-approval check failed; nothing ran.` Replace `*   `inconclusive`: the DuckDB or Hypothesis version differs from the evidence.` with `*   `inconclusive`: the DuckDB version differs from the evidence, or the Hypothesis version differs when replay re-runs the fuzzer.`

**D9. CLI table (line 858).** Replace `` `verielt trace DIR PRODUCT --where "col=value" [--raw NAME=PATH ...] [--run ID]` `` with `` `verielt trace DIR PRODUCT --where COL=VALUE [--where ...] [--raw NAME=PATH ...] [--run ID]` `` and `Source row IDs and raw rows for one output row.` with `Source row IDs and raw rows for one output row; the `--where` values must cover the output grain.`

**D10. Layer 3b, execution_env (lines 695-696).** Replace `and, when the SQL file sits in a git work tree, `git_commit` and `git_dirty`.` with `and `git_commit` and `git_dirty`, which are `null` when the SQL file is outside a git work tree.`

**D11. CLI table (line 853).** Replace `with `first-draft.md`'s default requirements.` with `with `first-draft.md`'s default requirements, except that every invariant in the contract is required.`
