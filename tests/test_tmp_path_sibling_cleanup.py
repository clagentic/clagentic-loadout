"""The conftest removes a test's tmp_path and siblings only when setup, call and
teardown all passed; a failure in any phase keeps both for diagnosis."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

_CONFTEST = Path(__file__).resolve().parent / "conftest.py"

_INNER_TESTS = """
import pytest


def _populate(tmp_path, suffix):
    (tmp_path / "marker").write_text(suffix)
    sibling = tmp_path.parent / (tmp_path.name + "-" + suffix)
    sibling.mkdir()
    (sibling / "marker").write_text("x")


@pytest.fixture
def failing_teardown():
    yield
    raise RuntimeError("teardown failure")


@pytest.fixture
def failing_setup(tmp_path):
    _populate(tmp_path, "setupfail")
    raise RuntimeError("setup failure")


def test_all_phases_pass(tmp_path):
    _populate(tmp_path, "passed")


def test_body_passes_teardown_fails(tmp_path, failing_teardown):
    _populate(tmp_path, "teardownfail")


def test_body_fails(tmp_path):
    _populate(tmp_path, "bodyfail")
    assert False


def test_setup_fails(failing_setup):
    pass
"""


_STALE_SHIM_TESTS = """
import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True, scope="session")
def _stale_shim(tmp_path_factory):
    stale = tmp_path_factory.getbasetemp() / "test_stale_shim0-sandbox-shim"
    (stale / "__pycache__").mkdir(parents=True)


def test_stale_shim(tmp_path):
    shim = tmp_path.parent / (tmp_path.name + "-sandbox-shim")
    assert (shim / "sitecustomize.py").is_file()
    assert os.environ["PYTHONPATH"].split(os.pathsep)[0] == str(shim)
"""


# Each row's file name makes `os.unlink`, as rmtree calls it, meet one fault.
_CLEANUP_FAULT_TESTS = """
import os

import pytest


@pytest.fixture(autouse=True, scope="session")
def _faulty_unlink():
    real = os.unlink

    def unlink(path, *args, **kwargs):
        name = os.path.basename(os.fspath(path))
        if name == "denied":
            raise PermissionError(13, "Permission denied", name)
        real(path, *args, **kwargs)
        if name == "vanishes":
            # Gone between listing and deleting: the delete that follows fails.
            real(path, *args, **kwargs)
        if name.startswith("grows"):
            os.close(os.open(name + "+", os.O_CREAT, dir_fd=kwargs.get("dir_fd")))

    os.unlink = unlink
    yield
    os.unlink = real


@pytest.mark.parametrize("name", ["vanishes", "grows", "denied"])
def test_fault(tmp_path, name):
    (tmp_path / "inner").mkdir()
    (tmp_path / "inner" / name).write_text("x")


def test_after():
    pass
"""


def test_a_fault_in_the_clean_up_never_ends_the_session(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(_CONFTEST.read_text(encoding="utf-8"))
    pytester.makepyfile(test_fault=_CLEANUP_FAULT_TESTS)
    basetemp = pytester.path / "bt"

    result = pytester.runpytest_inprocess(f"--basetemp={basetemp}", "-p", "no:cacheprovider")

    result.assert_outcomes(passed=4, errors=1)
    out = result.stdout.str()
    assert "INTERNALERROR" not in out
    assert not (basetemp / "test_fault_vanishes_0").exists()
    grown, denied = basetemp / "test_fault_grows_0", basetemp / "test_fault_denied_0"
    result.stdout.fnmatch_lines(
        [f"tmp_path clean-up of test_fault.py::test_fault[[]grows] left behind {grown}: OSError*not empty*"]
    )
    assert f"tmp_path clean-up of test_fault.py::test_fault[denied] failed: {denied}: PermissionError" in out
    assert "left behind " + str(denied) not in out


def test_preexisting_sandbox_shim_dir_does_not_fail_setup(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(_CONFTEST.read_text(encoding="utf-8"))
    pytester.makepyfile(test_stale=_STALE_SHIM_TESTS)
    basetemp = pytester.path / "bt"

    result = pytester.runpytest_inprocess(f"--basetemp={basetemp}", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=1)


def test_tmp_path_and_siblings_follow_all_phases_passed(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(_CONFTEST.read_text(encoding="utf-8"))
    pytester.makepyfile(test_inner=_INNER_TESTS)
    basetemp = pytester.path / "bt"

    result = pytester.runpytest_inprocess(f"--basetemp={basetemp}", "-p", "no:cacheprovider")
    result.assert_outcomes(passed=2, failed=1, errors=2)

    def survivors(suffix: str) -> tuple[bool, bool]:
        sibling = any(basetemp.glob(f"*-{suffix}/marker"))
        own = any(
            marker.read_text() == suffix
            for marker in basetemp.glob("*/marker")
            if not marker.parent.name.endswith(f"-{suffix}")
        )
        return own, sibling

    assert survivors("setupfail") == (True, True)
    assert survivors("bodyfail") == (True, True)
    assert survivors("teardownfail") == (True, True)
    assert survivors("passed") == (False, False)
