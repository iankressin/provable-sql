# Reconciliation: design_draft.md against docs/first-draft.md, docs/users.md, docs/sota.md

Each line quotes the source, then the draft. "Brief" means the three source docs.

## Resolved at finalization

1.  `sota.md` Part 3, Layer 3: "Signed execution attestation linking exact Git commit + SQL AST + runtime engine + input digests" → draft now records optional `git_commit` and `git_dirty` in `execution_env`, for information only. (Author decision at reconciliation.)

## Decided by the author during drafting

2.  `first-draft.md` §1: "Extended ODCS YAML" → draft: "verielt keeps its own contract format … and drops the 'Extended ODCS' name. An input or the output may import its columns from an ODCS v3 file." (Q1)
3.  `users.md` §1A: "Even teams running Snowflake, BigQuery, or dbt can wire `verielt check` into GitHub Actions" → draft Non-Goals: "SQL other than DuckDB SQL."
4.  `first-draft.md` §2.1: `gross_amount: { …, unit: "USD" }` → draft: `gross_amount: { …, unit_column: currency }`, converted with `fx_rate`. (Q10)
5.  `first-draft.md` WP-2: "shrink the failing input dataset (try dropping rows greedily …)" → draft: Hypothesis `find` shrinks rows and values, capped at `max_shrink_runs`. (Q12, Q14)
6.  `first-draft.md` WP-2: "the fuzzer must reliably fail within < 2 seconds" → draft: "the cap counts runs, not seconds"; a slow machine may take longer than 2 seconds. (Q14)
7.  `first-draft.md` WP-5: "atomically move `<name>.parquet`, `<name>.provenance.parquet`, and `<name>.evidence.json` into `publish_dir`" → draft: `runs/<run_id>/` plus a `CURRENT` pointer. (Q9)
8.  `first-draft.md` §2.3: policy with no contract field → draft: required `approved_contract_sha256` and `CONTRACT_NOT_APPROVED`. (Q4)
9.  `first-draft.md` WP-7: five CLI commands → draft adds `verielt replay`, exact match unless `--accept-tolerance`. (Q2, Q15)
10. `first-draft.md` §2.1: inputs declare schema and grain only → draft adds `relationships`, `checks` and `assumptions`, which block `run` when real inputs break them. (Q7, Q13)

## Decided by Claude while drafting, then approved at a section review

11. `first-draft.md` WP-1: SEM003 fires when "the join equality keys on B do not form a superset of B's declared grain" → draft: fires "only if the query then applies something that repetition inflates".
12. `first-draft.md` WP-1: "normalize whitespace/casing/aliases where safe" → draft: "Aliases are not renamed."
13. `first-draft.md` WP-4: `compute_table_digest(parquet_path_or_arrow_table)` with header `col_name:arrow_type` → draft: one Parquet read path; reader-dependent type names folded.
14. `first-draft.md` WP-4: "explicit null marker `\x00NULL\x00`" → draft: a tag byte and an 8-byte length per cell.
15. `first-draft.md` WP-4: "`key_id = sha256(public_key_pem_bytes)`" → draft: SHA-256 of the raw 32-byte key.
16. `first-draft.md` WP-3: `_src_rid` from grain "or `row_number()` if needed"; "single-level CTEs" → draft: grain only (checked on real inputs), JSON for multi-column grain, any CTE nesting, provenance from a separate query.
17. `first-draft.md` WP-3: fallback for "`UNION` across heterogeneous schemas, `PIVOT`, complex window frames" → draft: all set operations, all window functions, subqueries outside `FROM`, `LATERAL`.
18. `first-draft.md` WP-2: `reference_equivalence` "compare sorted rows/aggregates" → draft: full outer join on the output grain.
19. `first-draft.md` §2.3: `require_valid_signature: true` → draft: field removed; a policy that sets it fails to load.
20. `first-draft.md` §2.3: no product field → draft: required `product_name` and `WRONG_PRODUCT`.
21. `first-draft.md` WP-7: `verielt report <evidence.json> --policy …` → draft: `verielt report TARGET [--evidence FILE] --policy …`, which also verifies the data.
22. `first-draft.md` §1: `templates/verification_card.html.j2` at the repository root → draft: `src/verielt/templates/`.
23. `first-draft.md` §2.1: `tolerance: 0.0001` → draft example: `0.01`.
24. `first-draft.md` WP-5: "raise/return `AuditFailedResult`" → draft: one `RunResult` with a `status`.
25. `first-draft.md` §5: "across all 8 test modules" → draft: 11 test modules.
26. `users.md` §1B: the card gives "confirmation that no numbers were manually altered after generation" → draft: the card states "it is a summary of signed evidence and is not proof on its own".
27. `users.md` §1D: recipients "inspect the proven reconciliation checks" → draft: "the listed checks ran and passed" is proven "only for a consumer who has the inputs and runs `verielt replay`".

## Additions that change the architecture, an interface or a dependency

28. Every DuckDB connection sets `threads = 1`.
29. Contract SQL runs after `enable_external_access = false` and `lock_configuration = true`.
30. CLI: `init-policy`; `--sql` on `check`, `run` and `replay`; `--run` on `trace`; `verify` and `report` accept a product folder.
31. Modules not in `first-draft.md`'s layout: `results.py`, `evidence.py`, `contracts/odcs.py`, `contracts/fingerprint.py`, `static_analysis/units.py`, `verification/input_checks.py`, `verification/strategies.py`, `runtime/engine.py`, `runtime/layout.py`, `consumer/replay.py`.
32. Rules SEM000, SEM006 and SEM007.
33. Build with hatchling, commit `uv.lock`, and make `hypothesis` a runtime dependency.

## Not counted as conflicts

`sota.md`'s blueprint also includes Iceberg branches, bounded equivalence (VeriEQL), a ZK-SQL tier and click-through tracing in the card. `first-draft.md` had already ruled all four out of v1, and the draft follows it.
