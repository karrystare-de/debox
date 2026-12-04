import pytest

from debox.modules.database.types.oracle.permissions import (
    ObjectRef,
    RequirementError,
    normalize_privilege,
)


def test_object_names_are_uppercased_unless_quoted():
    assert ObjectRef.parse("hr.employees") == ObjectRef("HR", "EMPLOYEES")
    assert ObjectRef.parse('"MixedOwner"."Odd.Name"') == ObjectRef("MixedOwner", "Odd.Name")
    assert ObjectRef.parse("dual") == ObjectRef(None, "DUAL")


def test_object_sql_is_quoted():
    assert ObjectRef("HR", "EMPLOYEES").sql() == '"HR"."EMPLOYEES"'


@pytest.mark.parametrize("text", ["a.b.c", "hr.emp; drop table x", "1abc", "", "hr."])
def test_invalid_object_names(text):
    with pytest.raises(RequirementError):
        ObjectRef.parse(text)


def test_privileges_are_normalized_and_validated():
    assert normalize_privilege(" create   table ") == "CREATE TABLE"
    with pytest.raises(RequirementError):
        normalize_privilege("CREATE TABLE; DROP USER X")
