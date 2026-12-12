#!/usr/bin/env python3
"""The test suite is split by layer, and this test keeps it that way.

``tests/`` used to be 132 sibling files.  That layout had two costs.  Changing
``runtime/`` meant also running the accessory tests, even though the accessory
code lives in another environment (the ASR service runs on a different machine),
and nothing in the tree said which of the 132 files guarded which layer.

The directories are the taxonomy now, and four things quietly depend on it:

  * ``testpaths`` in ``pytest.ini`` lists the buckets that form the default
    lane, so a bare ``pytest`` never reaches ``tests/accessories``.  A new bucket
    that is not added there is invisible to every run.
  * roughly thirty test files compute the repository root as
    ``Path(__file__).parents[2]`` (or three nested ``os.path.dirname`` calls),
    because a test file sits exactly two levels below the root.  Re-nesting the
    tree breaks them silently: the guards would read ``tests/runtime`` instead of
    ``runtime`` and pass on an empty set.
  * ``tests.*`` dotted imports between test files need every directory in the
    chain to be a package.
  * without ``tests/__init__.py`` and the package chain, pytest's default import
    mode stops putting the repository root on ``sys.path``.

Every one of those failures is silent, which is the whole reason this file
exists.
"""

import configparser
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TESTS = REPO / "tests"

# Buckets that are excluded from a bare ``pytest``, and why.  ``accessories``
# drives code that runs in another environment; its tests belong to the machine
# that hosts the accessory, reached with an explicit path.
DEFAULT_LANE_EXCLUDED = {
    "accessories": "runs against accessories/, which lives in another environment",
}


def _buckets():
    return sorted(
        d.name for d in TESTS.iterdir()
        if d.is_dir() and not d.name.startswith((".", "__"))
    )


def _default_lane_from_pytest_ini():
    parser = configparser.ConfigParser()
    parser.read(REPO / "pytest.ini", encoding="utf-8")
    raw = parser.get("pytest", "testpaths", fallback="")
    return [token for token in raw.split() if token]


def test_the_top_level_is_not_a_pile_of_test_files():
    strays = sorted(p.name for p in TESTS.glob("test_*.py"))
    assert not strays, (
        "tests/ must not hold test files directly; put each file in the bucket "
        "of the layer it guards: %s" % ", ".join(strays)
    )


def test_every_bucket_is_a_package():
    missing = [d.name for d in TESTS.iterdir()
               if d.is_dir() and not d.name.startswith((".", "__"))
               and not (d / "__init__.py").is_file()]
    assert not missing, (
        "buckets without __init__.py break `from tests.<bucket>.test_x import` "
        "and stop pytest from putting the repository root on sys.path: %s"
        % ", ".join(missing)
    )


def test_repository_is_importable_as_the_package_parent():
    # tests/__init__.py is what makes dotted `tests.<bucket>.<module>` imports
    # resolve, instead of 132 files competing over bare top-level module names.
    assert (TESTS / "__init__.py").is_file()


def test_every_test_file_sits_exactly_two_levels_down():
    offenders = [str(p.relative_to(REPO)) for p in TESTS.rglob("test_*.py")
                 if p.parents[2] != REPO]
    assert not offenders, (
        "test files compute the repository root by going up two levels; these "
        "are at a different depth: %s" % ", ".join(offenders)
    )


def test_every_bucket_is_in_the_default_lane_or_excluded_on_purpose():
    buckets = set(_buckets())
    listed = {entry.split("/")[-1] for entry in _default_lane_from_pytest_ini()}
    unknown = listed - buckets
    assert not unknown, "pytest.ini testpaths names unknown buckets: %s" % sorted(unknown)
    unlisted = buckets - listed - set(DEFAULT_LANE_EXCLUDED)
    assert not unlisted, (
        "these buckets exist but no run would reach them: add them to "
        "testpaths in pytest.ini, or to DEFAULT_LANE_EXCLUDED with a reason: %s"
        % ", ".join(sorted(unlisted))
    )


def test_excluded_buckets_stay_excluded():
    listed = {entry.split("/")[-1] for entry in _default_lane_from_pytest_ini()}
    leaked = set(DEFAULT_LANE_EXCLUDED) & listed
    assert not leaked, (
        "these buckets are documented as off-lane but are in testpaths, so the "
        "default lane would run code that needs another environment: %s"
        % ", ".join(sorted(leaked))
    )


def test_every_testpaths_entry_is_a_directory():
    # testpaths is a path list: a renamed bucket would quietly collect nothing.
    missing = [entry for entry in _default_lane_from_pytest_ini()
               if not (REPO / entry).is_dir()]
    assert not missing, "pytest.ini testpaths entries that do not exist: %s" % missing


def test_the_off_lane_bucket_is_still_runnable_and_still_guarded():
    target = TESTS / "accessories"
    assert target.is_dir()
    assert list(target.glob("test_*.py")), "tests/accessories holds no tests"
    # The environment gate lives in the conftest: without it, a machine whose
    # torch aborts on import loses the whole pytest process (exit 134) instead
    # of reporting a skip.
    from tests.accessories import conftest as accessory_conftest
    assert callable(accessory_conftest.torch_importable)
    assert callable(accessory_conftest.pytest_ignore_collect)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
