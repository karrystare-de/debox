from __future__ import annotations

import pytest

from debox.core.errors import DeboxError
from debox.core.packages import check_packages, normal


def test_plain_requirements_pass_with_their_spaces_squeezed():
    assert check_packages(["requests", "requests >= 2.31", "pytest[x]>=8"]) == (
        "requests",
        "requests >= 2.31",
        "pytest[x]>=8",
    )


@pytest.mark.parametrize(
    "spec",
    [
        "git+https://u:UNKNOWN-S3CRET-7@host/r",
        "./local/path",
        r"C:\wheels\x.whl",
        "pkg @ https://host/x.whl",
        "--index-url=https://host/simple",
        "requests --hash=sha256:00",
        "",
    ],
)
def test_a_refused_spec_is_named_by_position_never_by_value(spec):
    with pytest.raises(DeboxError) as caught:
        check_packages(["requests", spec], flag="--package")
    e = caught.value
    assert e.code == "INVALID_PARAMS" and e.message.startswith("--package #2 is ")
    assert "UNKNOWN-S3CRET-7" not in e.message + (e.hint or "")


@pytest.mark.parametrize("spec", ["debox", "Debox_Db", "debox-dataset>=1"])
def test_debox_itself_is_refused(spec):
    with pytest.raises(DeboxError) as caught:
        check_packages([spec])
    assert caught.value.message.startswith("--package #1 is part of debox")


def test_normal_is_the_one_comparable_form():
    assert normal("Foo_Bar.baz") == "foo-bar-baz"
