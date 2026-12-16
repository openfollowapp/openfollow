# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Michel Honold and Paul Hermann
"""The suite refuses to run against packages ``poetry.lock`` does not name."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
from types import ModuleType, SimpleNamespace

import _lock_check as lock_check
import pytest

pytestmark = pytest.mark.unit

_LOCK = """
[[package]]
name = "pyspacemouse"
version = "2.2.0"
groups = ["main"]

[[package]]
name = "PyYAML"
version = "6.0.3"
groups = ["dev", "main"]

[[package]]
name = "nvidia-cublas"
version = "13.1.1.3"
groups = ["main"]

[[package]]
name = "nvidia-cublas"
version = "13.6.1.10"
groups = ["main"]

[[package]]
name = "mutmut"
version = "3.10.0"
groups = ["mutation"]

[[package]]
name = "pip"
version = "26.3"
groups = ["dev"]

[[package]]
name = "setuptools"
version = "80.0.0"
groups = ["dev"]

[[package]]
name = "wheel"
version = "0.45.0"
groups = ["dev"]

[[package]]
name = "oddball"
version = "build-7"
groups = ["dev"]
"""


def _install(site: Path, name: str, version: str) -> None:
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")


def _env(tmp_path: Path, *installed: tuple[str, str], base: tuple[tuple[str, str], ...] = ()) -> list[Path]:
    """The venv's site-packages, then the base interpreter's, in import order."""
    venv = tmp_path / "venv" / "lib" / "site-packages"
    outside = tmp_path / "base" / "lib" / "site-packages"
    for site, packages in ((venv, installed), (outside, base)):
        site.mkdir(parents=True)
        for name, version in packages:
            _install(site, name, version)
    return [venv, outside]


def _mismatches(tmp_path: Path, *installed: tuple[str, str], base: tuple[tuple[str, str], ...] = ()) -> list:
    path = _env(tmp_path, *installed, base=base)
    return lock_check.lock_mismatches(_LOCK, importlib.metadata.distributions(path=path), tmp_path / "venv")


def test_an_environment_installed_from_the_lock_passes(tmp_path: Path) -> None:
    assert _mismatches(tmp_path, ("pyspacemouse", "2.2.0"), ("PyYAML", "6.0.3"), ("mutmut", "3.10.0")) == []


def test_a_package_at_another_version_than_the_lock_is_reported(tmp_path: Path) -> None:
    assert _mismatches(tmp_path, ("pyspacemouse", "2.1.0"), ("mutmut", "3.8.0")) == [
        lock_check.Mismatch("mutmut", "3.8.0", ("3.10.0",), ("mutation",)),
        lock_check.Mismatch("pyspacemouse", "2.1.0", ("2.2.0",), ("main",)),
    ]


@pytest.mark.parametrize("version", ["13.1.1.3", "13.6.1.10"])
def test_a_package_locked_twice_may_be_at_either_version(tmp_path: Path, version: str) -> None:
    assert _mismatches(tmp_path, ("nvidia-cublas", version)) == []


def test_a_package_locked_twice_at_neither_version_lists_both(tmp_path: Path) -> None:
    (mismatch,) = _mismatches(tmp_path, ("nvidia-cublas", "12.0"))
    assert mismatch.locked == ("13.1.1.3", "13.6.1.10")


@pytest.mark.parametrize(
    ("name", "version", "reported"),
    [
        ("pyyaml", "6.0.3", False),
        ("PyYAML", "6.0.3.0", False),
        ("PyYAML", "6.0.4", True),
        ("oddball", "build-7", False),
        ("oddball", "build-8", True),
    ],
    ids=["name-case", "version-spelling", "version-differs", "non-pep440-same", "non-pep440-differs"],
)
def test_names_and_versions_compare_as_packaging_spells_them(
    tmp_path: Path, name: str, version: str, reported: bool
) -> None:
    assert bool(_mismatches(tmp_path, (name, version))) is reported


def test_a_package_the_lock_does_not_name_is_left_alone(tmp_path: Path) -> None:
    assert _mismatches(tmp_path, ("openfollow", "0.5.0"), ("pyspacemouse", "2.2.0")) == []


def test_the_copy_pip_keeps_while_uninstalling_is_left_alone(tmp_path: Path) -> None:
    site = _env(tmp_path, ("PyYAML", "6.0.3"))
    stash = site[0] / "~yyaml-6.0.2.dist-info"
    stash.mkdir()
    (stash / "METADATA").write_text("Metadata-Version: 2.1\nName: PyYAML\nVersion: 6.0.2\n", encoding="utf-8")
    assert lock_check.lock_mismatches(_LOCK, importlib.metadata.distributions(path=site), tmp_path / "venv") == []


def test_a_package_without_a_version_is_reported(tmp_path: Path) -> None:
    site = _env(tmp_path)
    info = site[0] / "pyspacemouse-2.2.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: pyspacemouse\n", encoding="utf-8")
    found = lock_check.lock_mismatches(_LOCK, importlib.metadata.distributions(path=site), tmp_path / "venv")
    assert [(m.name, m.installed) for m in found] == [("pyspacemouse", "(no version)")]


@pytest.mark.parametrize("installer", ["pip", "setuptools", "wheel"])
def test_an_upgraded_installer_is_left_alone(tmp_path: Path, installer: str) -> None:
    assert _mismatches(tmp_path, (installer, "99.0")) == []


def test_a_locked_package_that_is_not_installed_is_left_alone(tmp_path: Path) -> None:
    assert _mismatches(tmp_path) == []


def test_a_package_from_outside_the_environment_is_left_alone(tmp_path: Path) -> None:
    assert _mismatches(tmp_path, base=(("pyspacemouse", "2.1.0"),)) == []


def test_a_distribution_without_a_name_is_skipped(tmp_path: Path) -> None:
    site = _env(tmp_path, ("pyspacemouse", "2.1.0"))
    nameless = site[0] / "broken-1.0.dist-info"
    nameless.mkdir()
    (nameless / "METADATA").write_text("Metadata-Version: 2.1\nVersion: 1.0\n", encoding="utf-8")
    found = lock_check.lock_mismatches(_LOCK, importlib.metadata.distributions(path=site), tmp_path / "venv")
    assert [m.name for m in found] == ["pyspacemouse"]


def test_the_report_names_each_package_and_the_way_out() -> None:
    report = lock_check.mismatch_report(
        [lock_check.Mismatch("pyspacemouse", "2.1.0", ("2.2.0",), ("main",))], Path("/repo/poetry.lock")
    )
    assert "do not match /repo/poetry.lock" in report
    assert "pyspacemouse 2.1.0 installed, the lock has 2.2.0 (main)" in report
    assert "poetry install -E detection" in report
    assert "unset VIRTUAL_ENV" in report
    assert f"{lock_check.SKIP_ENV}=1" in report
    assert "more" not in report


def test_a_long_report_lists_the_first_ten_and_counts_the_rest() -> None:
    many = [lock_check.Mismatch(f"pkg{i:02}", "1", ("2",), ("dev",)) for i in range(13)]
    report = lock_check.mismatch_report(many, Path("poetry.lock"))
    assert "pkg09 1 installed" in report
    assert "pkg10" not in report
    assert "and 3 more" in report


def _conftest(config: pytest.Config) -> ModuleType:
    tests_dir = Path(__file__).resolve().parent
    for plugin in config.pluginmanager.get_plugins():
        if (
            isinstance(plugin, ModuleType)
            and Path(getattr(plugin, "__file__", "")).resolve() == tests_dir / "conftest.py"
        ):
            return plugin
    raise AssertionError("tests/conftest.py is not loaded")


@pytest.fixture
def stale_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    venv_site, _ = _env(tmp_path, ("pyspacemouse", "2.1.0"))
    lock = tmp_path / "poetry.lock"
    lock.write_text(_LOCK, encoding="utf-8")
    monkeypatch.setattr(_conftest(request.config), "_LOCK_PATH", lock)
    monkeypatch.syspath_prepend(str(venv_site))
    monkeypatch.setattr("sys.prefix", str(tmp_path / "venv"))
    monkeypatch.delenv(lock_check.SKIP_ENV, raising=False)


@pytest.mark.usefixtures("stale_environment")
def test_a_run_against_a_stale_environment_stops_before_any_test(request: pytest.FixtureRequest) -> None:
    session = SimpleNamespace(config=SimpleNamespace())
    with pytest.raises(pytest.exit.Exception) as stopped:
        _conftest(request.config).pytest_sessionstart(session)
    assert stopped.value.returncode == pytest.ExitCode.USAGE_ERROR
    assert "pyspacemouse 2.1.0 installed, the lock has 2.2.0" in str(stopped.value.msg)


@pytest.mark.usefixtures("stale_environment")
def test_the_check_can_be_skipped(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lock_check.SKIP_ENV, "1")
    _conftest(request.config).pytest_sessionstart(SimpleNamespace(config=SimpleNamespace()))


@pytest.mark.usefixtures("stale_environment")
def test_an_xdist_worker_leaves_the_check_to_the_controller(request: pytest.FixtureRequest) -> None:
    _conftest(request.config).pytest_sessionstart(SimpleNamespace(config=SimpleNamespace(workerinput={})))


@pytest.mark.usefixtures("stale_environment")
def test_a_copy_of_the_suite_without_the_lock_runs(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    (tmp_path / "poetry.lock").unlink()
    _conftest(request.config).pytest_sessionstart(SimpleNamespace(config=SimpleNamespace()))


def test_the_hook_reads_the_repository_s_lock(request: pytest.FixtureRequest) -> None:
    lock_path = _conftest(request.config)._LOCK_PATH
    assert lock_path == Path(__file__).resolve().parent.parent / "poetry.lock"
    assert lock_path.is_file()


def test_this_checkout_s_code_passes(tmp_path: Path) -> None:
    assert lock_check.foreign_code_report(tmp_path / "openfollow" / "__init__.py", tmp_path) is None


def test_another_checkout_s_code_is_named_with_the_way_out(tmp_path: Path) -> None:
    report = lock_check.foreign_code_report(tmp_path / "main" / "openfollow" / "__init__.py", tmp_path / "wt")
    assert report is not None
    assert f"would test {tmp_path / 'main' / 'openfollow'}, not {tmp_path / 'wt'}/openfollow" in report
    assert "unset VIRTUAL_ENV" in report


@pytest.mark.parametrize("skipped", [False, True], ids=["checked", "lock-check-skipped"])
def test_a_run_testing_another_checkout_s_code_stops_even_when_the_lock_check_is_skipped(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, skipped: bool
) -> None:
    import openfollow

    monkeypatch.setattr(openfollow, "__file__", str(tmp_path / "main" / "openfollow" / "__init__.py"))
    if skipped:
        monkeypatch.setenv(lock_check.SKIP_ENV, "1")
    else:
        monkeypatch.delenv(lock_check.SKIP_ENV, raising=False)
    with pytest.raises(pytest.exit.Exception) as stopped:
        _conftest(request.config).pytest_sessionstart(SimpleNamespace(config=SimpleNamespace()))
    assert stopped.value.returncode == pytest.ExitCode.USAGE_ERROR
    assert "would test" in str(stopped.value.msg)
