import hashlib
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import BAD_PRODUCT_NAMES

from verielt import load_contract, load_policy, write_policy
from verielt.contracts import DataProductContract, Requirements
from verielt.errors import ContractError, PolicyError
from verielt.runtime.attestation import KeyInfo
from verielt.runtime.engine import connect, create_tables, normalize_type

Change = Callable[[dict[str, Any]], None]
INVARIANT_IDS = ["inv_money_conservation", "inv_non_negative_gross", "inv_reference_equivalence"]
INJECTED_TYPE = "INTEGER)); SELECT 42; SELECT typeof(CAST(NULL AS INTEGER"


def edit_yaml(path: Path, change: Change) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def column(contract: dict[str, Any], table: str, name: str) -> dict[str, Any]:
    columns: dict[str, Any] = contract["inputs"][table]["columns"]
    return columns.setdefault(name, {})


def expect_contract_error(contract_path: Path, field: str, text: str) -> None:
    with pytest.raises(ContractError) as error:
        load_contract(contract_path)
    message = str(error.value)
    assert f"{contract_path.resolve()}: " in message
    assert field in message
    assert text in message


def tree_digest(folder: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(folder)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def test_example_loads_with_paths_resolved(example_dir: Path, contract_path: Path) -> None:
    loaded = load_contract(contract_path)

    models = example_dir.resolve() / "models"
    assert loaded.base_dir == example_dir.resolve()
    assert loaded.sql_path == models / "mart_daily_revenue.sql"
    assert loaded.sql_bytes == (models / "mart_daily_revenue.sql").read_bytes()
    assert loaded.sql_text == loaded.sql_bytes.decode("utf-8")
    assert loaded.reference_sql == {
        "inv_reference_equivalence": (models / "ref_daily_revenue.sql").read_text(encoding="utf-8")
    }
    for name in ("orders", "refunds"):
        assert loaded.input_path(name) == example_dir.resolve() / "data" / "raw" / f"{name}.parquet"
        assert loaded.input_path(name).is_file()
    assert [invariant.id for invariant in loaded.spec.invariants] == INVARIANT_IDS
    assert len(loaded.fingerprint) == 64


def test_sql_override_replaces_the_transformation_sql(
    example_dir: Path, contract_path: Path
) -> None:
    override = example_dir / "models" / "buggy_fanout.sql"

    loaded = load_contract(contract_path, sql_override=override)

    assert loaded.sql_path == override.resolve()
    assert loaded.sql_bytes == override.read_bytes()
    assert loaded.fingerprint == load_contract(contract_path).fingerprint


LOAD_ERRORS = [
    pytest.param(
        lambda c: c["inputs"]["orders"].update(grain=["order_key"]),
        "inputs.orders.grain[0]",
        "'order_key' is not in columns",
        id="missing grain column",
    ),
    pytest.param(
        lambda c: c["invariants"][0].update(type="monotonic"),
        "invariants[0]",
        "'monotonic'",
        id="unknown invariant type",
    ),
    pytest.param(
        lambda c: column(c, "orders", "gross_amount").update(additivity="summable"),
        "inputs.orders.columns.gross_amount.additivity",
        "Input should be 'additive', 'semi_additive' or 'non_additive'",
        id="bad additivity",
    ),
    pytest.param(
        lambda c: column(c, "orders", "gross_amount").update(unit="USD"),
        "inputs.orders.columns.gross_amount",
        "set unit or unit_column, not both",
        id="unit with unit_column",
    ),
    pytest.param(
        lambda c: column(c, "orders", "gross_amount").update(unit_column="refund_id"),
        "inputs.orders.columns.gross_amount.unit_column",
        "'refund_id' is not a column of the same table",
        id="unit_column outside its table",
    ),
    pytest.param(
        lambda c: c["inputs"]["refunds"]["relationships"][0]["references"].update(
            columns=["order_date"]
        ),
        "inputs.refunds.relationships[0].references.columns",
        "must be exactly the grain of orders",
        id="relationship to non-grain columns",
    ),
    pytest.param(
        lambda c: column(c, "orders", "order_id").update(type="BIGINT"),
        "inputs.refunds.relationships[0].columns[0]",
        "order_id is VARCHAR but orders.order_id is BIGINT",
        id="relationship type mismatch",
    ),
    pytest.param(
        lambda c: c["inputs"]["orders"].update(
            relationships=[
                {
                    "columns": ["order_id"],
                    "references": {"input": "refunds", "columns": ["refund_id"]},
                    "cardinality": "one_to_one",
                }
            ]
        ),
        "relationships",
        "relationships form a cycle",
        id="relationship cycle",
    ),
    pytest.param(
        lambda c: c["inputs"]["orders"]["checks"][0].update(id="inv_money_conservation"),
        "invariants[0].id",
        "already used at inputs.orders.checks[0].id",
        id="ID shared by a check and an invariant",
    ),
    pytest.param(
        lambda c: c["assumptions"][0].update(id="refund_positive"),
        "assumptions[0].id",
        "already used at inputs.refunds.checks[0].id",
        id="ID shared by a check and an assumption",
    ),
    pytest.param(
        lambda c: c["invariants"][1].update(id="inv_money_conservation"),
        "invariants[1].id",
        "already used at invariants[0].id",
        id="ID used by two invariants",
    ),
    pytest.param(
        lambda c: c["inputs"].update({"raw-orders": c["inputs"].pop("orders")}),
        "inputs.raw-orders",
        "String should match pattern",
        id="non-identifier input name",
    ),
    pytest.param(
        lambda c: c["inputs"].update(Orders=c["inputs"].pop("refunds")),
        "inputs.Orders",
        "clashes with input 'orders'",
        id="input names differing only in case",
    ),
    pytest.param(
        lambda c: c["inputs"].update(__refunds=c["inputs"].pop("refunds")),
        "inputs.__refunds",
        "names starting with __ are reserved",
        id="input name starting with __",
    ),
    pytest.param(
        lambda c: column(c, "orders", "order_date").update(type=INJECTED_TYPE),
        "inputs.orders.columns.order_date.type",
        "unsupported type",
        id="type string carrying SQL",
    ),
    pytest.param(
        lambda c: c["transformation"].update(allow_fan_out=True),
        "transformation.allow_fan_out",
        "Extra inputs are not permitted",
        id="unknown field",
    ),
    pytest.param(
        lambda c: column(c, "orders", "order_id").update(nullable=True),
        "inputs.orders.columns.order_id.nullable",
        "order_id is in the grain, and a grain column cannot hold NULL",
        id="nullable input grain column",
    ),
    pytest.param(
        lambda c: c["output"]["columns"]["order_date"].update(nullable=True),
        "output.columns.order_date.nullable",
        "order_date is in the grain, and a grain column cannot hold NULL",
        id="nullable output grain column",
    ),
]


@pytest.mark.parametrize(("change", "field", "text"), LOAD_ERRORS)
def test_load_error(contract_path: Path, change: Change, field: str, text: str) -> None:
    edit_yaml(contract_path, change)

    expect_contract_error(contract_path, field, text)


@pytest.mark.parametrize(
    ("missing", "field"),
    [
        pytest.param("models/mart_daily_revenue.sql", "transformation.sql_path", id="SQL file"),
        pytest.param(
            "models/ref_daily_revenue.sql",
            "invariants[2].reference_sql_path",
            id="reference SQL file",
        ),
        pytest.param("odcs/refunds.yaml", "inputs.refunds.odcs.path", id="ODCS file"),
    ],
)
def test_missing_file_fails(
    example_dir: Path, contract_path: Path, missing: str, field: str
) -> None:
    (example_dir / missing).unlink()

    expect_contract_error(contract_path, field, missing.split("/")[-1])


@pytest.mark.parametrize(
    ("change", "field", "text"),
    [
        pytest.param(
            lambda c: c["invariants"][0].update(id="inv:money"),
            "invariants[0].conservation.id",
            "String should match pattern",
            id="ID containing a colon",
        ),
        pytest.param(
            lambda c: c["inputs"]["orders"]["checks"][0].update(id="output_grain"),
            "inputs.orders.checks[0].id",
            "'output_grain' is the ID of a built-in check",
            id="ID equal to output_grain",
        ),
    ],
)
def test_reserved_or_malformed_id_fails(
    contract_path: Path, change: Change, field: str, text: str
) -> None:
    edit_yaml(contract_path, change)

    expect_contract_error(contract_path, field, text)


def test_odcs_import_takes_types_nullability_and_grain(
    example_dir: Path, contract_path: Path
) -> None:
    def loosen(odcs: dict[str, Any]) -> None:
        properties = {prop["name"]: prop for prop in odcs["schema"][0]["properties"]}
        del properties["refund_amount"]["physicalType"]
        properties["order_id"]["required"] = False

    edit_yaml(example_dir / "odcs" / "refunds.yaml", loosen)

    refunds = load_contract(contract_path).spec.inputs["refunds"]

    assert refunds.grain == ["refund_id"]
    assert {name: (spec.type, spec.nullable) for name, spec in refunds.columns.items()} == {
        "refund_id": ("VARCHAR", False),
        "order_id": ("VARCHAR", True),
        "refund_amount": ("DOUBLE", False),
    }
    assert refunds.columns["refund_amount"].unit == "USD"
    assert refunds.columns["refund_amount"].additivity == "additive"


def test_grain_column_with_nullable_unset_loads_as_not_null(contract_path: Path) -> None:
    def unset(contract: dict[str, Any]) -> None:
        del column(contract, "orders", "order_id")["nullable"]
        del contract["output"]["columns"]["order_date"]["nullable"]

    edit_yaml(contract_path, unset)

    spec = load_contract(contract_path).spec

    assert spec.inputs["orders"].columns["order_id"].nullable is False
    assert spec.output.columns["order_date"].nullable is False


def test_odcs_grain_column_that_is_not_required_fails(
    example_dir: Path, contract_path: Path
) -> None:
    odcs_path = example_dir / "odcs" / "refunds.yaml"
    edit_yaml(odcs_path, lambda o: o["schema"][0]["properties"][0].update(required=False))

    expect_contract_error(
        contract_path,
        "inputs.refunds.columns.refund_id.nullable",
        "is true (required: false in ./odcs/refunds.yaml), but refund_id is in the grain",
    )


def test_odcs_key_that_leaves_required_out_imports_as_not_null(
    example_dir: Path, contract_path: Path
) -> None:
    odcs_path = example_dir / "odcs" / "refunds.yaml"
    edit_yaml(odcs_path, lambda o: o["schema"][0]["properties"][0].pop("required"))

    refunds = load_contract(contract_path).spec.inputs["refunds"]

    assert refunds.grain == ["refund_id"]
    assert refunds.columns["refund_id"].nullable is False


def test_odcs_type_conflict_fails(contract_path: Path) -> None:
    edit_yaml(contract_path, lambda c: column(c, "refunds", "refund_amount").update(type="FLOAT8"))
    load_contract(contract_path)

    edit_yaml(contract_path, lambda c: column(c, "refunds", "refund_amount").update(type="INTEGER"))

    expect_contract_error(
        contract_path, "inputs.refunds.columns.refund_amount.type", "INTEGER differs from DOUBLE"
    )


def test_odcs_unknown_column_fails(contract_path: Path) -> None:
    edit_yaml(contract_path, lambda c: column(c, "refunds", "refund_note").update(unit="USD"))

    expect_contract_error(contract_path, "inputs.refunds.columns.refund_note", "not a column in")


def test_odcs_unknown_logical_type_fails(example_dir: Path, contract_path: Path) -> None:
    odcs_path = example_dir / "odcs" / "refunds.yaml"
    edit_yaml(odcs_path, lambda o: o["schema"][0]["properties"][2].update(logicalType="money"))

    with pytest.raises(ContractError) as error:
        load_contract(contract_path)

    message = str(error.value)
    assert str(odcs_path.resolve()) in message
    assert "schema[refunds].properties[refund_amount].logicalType" in message
    assert "unknown logical type 'money'" in message


def test_odcs_physical_type_carrying_sql_fails(example_dir: Path, contract_path: Path) -> None:
    odcs_path = example_dir / "odcs" / "refunds.yaml"
    edit_yaml(
        odcs_path, lambda o: o["schema"][0]["properties"][2].update(physicalType=INJECTED_TYPE)
    )

    with pytest.raises(ContractError) as error:
        load_contract(contract_path)

    message = str(error.value)
    assert str(odcs_path.resolve()) in message
    assert "schema[refunds].properties[refund_amount].physicalType" in message
    assert "unsupported type" in message


@pytest.mark.parametrize(
    ("name", "normalized"),
    [
        ("VARCHAR", "VARCHAR"),
        ("DECIMAL(18, 3)", "DECIMAL(18,3)"),
        ("TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITH TIME ZONE"),
        ("INTEGER[]", "INTEGER[]"),
    ],
)
def test_normalize_type_accepts(name: str, normalized: str) -> None:
    assert normalize_type(name) == normalized


def test_create_tables_rejects_a_type_carrying_sql(contract_path: Path) -> None:
    data = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    column(data, "orders", "order_id")["type"] = (
        "INTEGER); CREATE TABLE injected (x INTEGER); CREATE TABLE t (y INTEGER"
    )
    contract = DataProductContract.model_validate(data)
    conn = connect()

    with pytest.raises(ContractError, match="unsupported type"):
        create_tables(conn, contract)

    assert conn.execute("SELECT table_name FROM duckdb_tables()").fetchall() == []


def test_odcs_ambiguous_schema_fails(example_dir: Path, contract_path: Path) -> None:
    odcs_path = example_dir / "odcs" / "refunds.yaml"
    edit_yaml(odcs_path, lambda o: o["schema"].append(dict(o["schema"][0], name="refunds_v2")))
    edit_yaml(contract_path, lambda c: c["inputs"]["refunds"]["odcs"].pop("schema"))

    with pytest.raises(ContractError) as error:
        load_contract(contract_path)

    message = str(error.value)
    assert f"{odcs_path.resolve()}: schema: " in message
    assert "name one with odcs.schema" in message


def reformat_yaml(folder: Path) -> None:
    contract = folder / "contract.yaml"
    data = yaml.safe_load(contract.read_text(encoding="utf-8"))
    contract.write_text(yaml.safe_dump(data, sort_keys=True, indent=4), encoding="utf-8")


def add_comments(folder: Path) -> None:
    contract = folder / "contract.yaml"
    text = contract.read_text(encoding="utf-8")
    contract.write_text(f"# reviewed by finance\n{text}\n# end of contract\n", encoding="utf-8")


def move_input_data(folder: Path) -> None:
    (folder / "elsewhere").mkdir()
    shutil.move(folder / "data" / "raw" / "orders.parquet", folder / "elsewhere" / "o.parquet")
    edit_yaml(
        folder / "contract.yaml",
        lambda c: c["inputs"]["orders"].update(path="./elsewhere/o.parquet"),
    )


def edit_transformation_sql(folder: Path) -> None:
    sql = folder / "models" / "mart_daily_revenue.sql"
    sql.write_text(sql.read_text(encoding="utf-8") + "ORDER BY o.order_date\n", encoding="utf-8")


def change_tolerance(folder: Path) -> None:
    edit_yaml(folder / "contract.yaml", lambda c: c["invariants"][0].update(tolerance=0.02))


def edit_reference_sql(folder: Path) -> None:
    sql = folder / "models" / "ref_daily_revenue.sql"
    sql.write_text(sql.read_text(encoding="utf-8") + "-- checked\n", encoding="utf-8")


def edit_odcs_file(folder: Path) -> None:
    edit_yaml(folder / "odcs" / "refunds.yaml", lambda o: o.update(version="1.0.1"))


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(reformat_yaml, id="YAML reformatting"),
        pytest.param(add_comments, id="comments"),
        pytest.param(move_input_data, id="input data paths"),
        pytest.param(edit_transformation_sql, id="transformation SQL edits"),
    ],
)
def test_fingerprint_unchanged_by(
    example_dir: Path, contract_path: Path, change: Callable[[Path], None]
) -> None:
    before = load_contract(contract_path).fingerprint
    files_before = tree_digest(example_dir)

    change(example_dir)

    assert tree_digest(example_dir) != files_before
    assert load_contract(contract_path).fingerprint == before


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(change_tolerance, id="invariant tolerance"),
        pytest.param(edit_reference_sql, id="reference SQL file"),
        pytest.param(edit_odcs_file, id="imported ODCS file"),
    ],
)
def test_fingerprint_changed_by(
    example_dir: Path, contract_path: Path, change: Callable[[Path], None]
) -> None:
    before = load_contract(contract_path)

    change(example_dir)

    after = load_contract(contract_path)
    assert after.spec.inputs["refunds"].columns == before.spec.inputs["refunds"].columns
    assert after.fingerprint != before.fingerprint


@pytest.mark.parametrize(
    ("change", "field", "text"),
    [
        pytest.param(
            lambda p, other: p["trusted_keys"][0].update(key_id=other.key_id),
            "trusted_keys[0].key_id",
            "does not match ../keys/producer.pub",
            id="key_id mismatch",
        ),
        pytest.param(
            lambda p, other: p.update(approved_contract_sha256=[]),
            "approved_contract_sha256",
            "List should have at least 1 item",
            id="empty approved_contract_sha256",
        ),
        pytest.param(
            lambda p, other: p["requirements"].update(require_valid_signature=True),
            "requirements.require_valid_signature",
            "Extra inputs are not permitted",
            id="require_valid_signature",
        ),
    ],
)
def test_policy_load_error(
    policy_path: Path,
    other_keys: KeyInfo,
    change: Callable[[dict[str, Any], KeyInfo], None],
    field: str,
    text: str,
) -> None:
    edit_yaml(policy_path, lambda policy: change(policy, other_keys))

    with pytest.raises(PolicyError) as error:
        load_policy(policy_path)

    message = str(error.value)
    assert f"{policy_path}: " in message
    assert field in message
    assert text in message


def test_write_policy_writes_a_loadable_policy(
    contract_path: Path, keys: KeyInfo, policy_path: Path
) -> None:
    policy = load_policy(policy_path)

    key_path = policy.spec.trusted_keys[0].public_key_path
    assert not Path(key_path).is_absolute()
    assert (policy_path.parent / key_path).resolve() == keys.public_path.resolve()
    assert policy.spec.product_name == "mart_daily_revenue"
    assert policy.spec.approved_contract_sha256 == [load_contract(contract_path).fingerprint]
    assert policy.spec.requirements == Requirements(required_invariant_ids=INVARIANT_IDS)
    assert list(policy.keys) == [keys.key_id]


def test_write_policy_refuses_a_product_the_contract_does_not_name(
    tmp_path: Path, contract_path: Path, keys: KeyInfo
) -> None:
    out_path = tmp_path / "consumer" / "policy.yaml"

    with pytest.raises(PolicyError, match="metadata.name: is 'mart_daily_revenue', but the"):
        write_policy("mart_weekly_revenue", contract_path, keys.public_path, out_path)

    assert not out_path.exists()


@pytest.mark.parametrize(
    "below", ["policy.yaml", "consumer/policy.yaml"], ids=["in a file", "under a file"]
)
def test_write_policy_into_a_folder_it_cannot_create_raises(
    tmp_path: Path, contract_path: Path, keys: KeyInfo, below: str
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("in the way", encoding="utf-8")
    out_path = (blocker / below).resolve()

    with pytest.raises(PolicyError, match=re.escape(f"{out_path}: cannot write the policy")):
        write_policy("mart_daily_revenue", contract_path, keys.public_path, out_path)


def test_write_policy_refuses_to_overwrite(
    contract_path: Path, keys: KeyInfo, policy_path: Path
) -> None:
    written = policy_path.read_bytes()

    with pytest.raises(PolicyError, match="already exists"):
        write_policy("mart_daily_revenue", contract_path, keys.public_path, policy_path)

    assert policy_path.read_bytes() == written


@pytest.mark.parametrize("name", BAD_PRODUCT_NAMES)
def test_product_name_must_be_a_plain_folder_name(contract_path: Path, name: str) -> None:
    edit_yaml(contract_path, lambda contract: contract["metadata"].update(name=name))

    expect_contract_error(contract_path, "metadata.name", "letters, digits")


def test_product_name_of_128_characters_loads(contract_path: Path) -> None:
    name = "a" * 127 + "z"
    edit_yaml(contract_path, lambda contract: contract["metadata"].update(name=name))

    assert load_contract(contract_path).spec.metadata.name == name
