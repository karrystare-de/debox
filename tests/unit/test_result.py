import json
from datetime import UTC, datetime

import pytest

from debox.contracts import (
    Artifact,
    ContractError,
    ErrorCategory,
    ExecutionResult,
    ExitCode,
    Issue,
    Status,
    Target,
)


def _result(**overrides):
    base = dict(
        tool="db.connection_test",
        tool_version="0.1.0",
        run_id="r1",
        status=Status.SUCCESS,
        started_at=datetime(2026, 12, 5, 1, 0, tzinfo=UTC),
        duration_ms=10,
    )
    base.update(overrides)
    return ExecutionResult(**base)


@pytest.fixture
def fixture_data(fixtures_dir):
    return json.loads((fixtures_dir / "contracts" / "result_partial.json").read_text())


def test_fixture_round_trips(fixture_data):
    result = ExecutionResult.from_dict(fixture_data)
    assert result.status is Status.PARTIAL
    assert result.target == Target(platform="oracle", profile="development", schema="DEMO")
    assert result.warnings[0].code == "LIMITED_CATALOG_VISIBILITY"
    assert result.exit_code is ExitCode.OK
    assert json.loads(result.to_json()) == fixture_data


def test_readers_tolerate_additive_fields(fixture_data):
    fixture_data["future_field"] = {"anything": True}
    fixture_data["target"]["future_target_field"] = "x"
    assert ExecutionResult.from_dict(fixture_data).run_id == "example-run-id"


@pytest.mark.parametrize("missing", ["tool", "run_id", "status", "started_at", "schema_version"])
def test_missing_required_field(fixture_data, missing):
    del fixture_data[missing]
    with pytest.raises(ContractError, match=missing):
        ExecutionResult.from_dict(fixture_data)


def test_unknown_schema_version_rejected(fixture_data):
    fixture_data["schema_version"] = 2
    with pytest.raises(ContractError, match="schema_version"):
        ExecutionResult.from_dict(fixture_data)


def test_naive_timestamp_rejected(fixture_data):
    fixture_data["started_at"] = "2026-12-05T01:00:00"
    with pytest.raises(ContractError, match="UTC offset"):
        ExecutionResult.from_dict(fixture_data)


def test_bool_is_not_a_metric(fixture_data):
    fixture_data["metrics"]["objects_collected"] = True
    with pytest.raises(ContractError):
        ExecutionResult.from_dict(fixture_data)


@pytest.mark.parametrize(
    ("category", "code"),
    [
        (ErrorCategory.INVALID_INPUT, ExitCode.INVALID_INPUT),
        (ErrorCategory.PERMISSION, ExitCode.PERMISSION),
        (ErrorCategory.UNSUPPORTED, ExitCode.UNSUPPORTED),
        (ErrorCategory.EXECUTION, ExitCode.EXECUTION),
        (ErrorCategory.QUALITY, ExitCode.QUALITY),
    ],
)
def test_failed_result_exit_code_follows_category(category, code):
    result = _result(status=Status.FAILED, errors=(Issue("E", "boom", category),))
    assert result.exit_code is code
    assert ExecutionResult.from_json(result.to_json()) == result


def test_failed_without_error_rejected():
    with pytest.raises(ContractError):
        _result(status=Status.FAILED)


def test_error_without_category_rejected():
    with pytest.raises(ContractError):
        _result(status=Status.FAILED, errors=(Issue("E", "boom"),))


@pytest.mark.parametrize("path", ["/etc/passwd", "../outside.parquet", "a/../../b"])
def test_artifact_paths_must_stay_relative(path):
    with pytest.raises(ContractError):
        Artifact.from_dict({"type": "metadata", "format": "parquet", "path": path})


def test_timestamps_serialize_as_utc_z():
    assert _result().to_dict()["started_at"] == "2026-12-05T01:00:00Z"


def test_safety_tier_and_classification_round_trip_and_are_omitted_when_unset():
    plain = _result()
    assert "safety_tier" not in plain.to_dict() and "classification" not in plain.to_dict()
    tagged = _result(safety_tier="S2", classification="internal")
    again = ExecutionResult.from_json(tagged.to_json())
    assert (again.safety_tier, again.classification) == ("S2", "internal")


def test_unknown_safety_tier_is_rejected():
    with pytest.raises(ContractError):
        _result(safety_tier="S9")


def test_target_user_round_trips():
    result = _result(target=Target(platform="oracle", user="debox_reader"))
    assert ExecutionResult.from_json(result.to_json()).target.user == "debox_reader"
