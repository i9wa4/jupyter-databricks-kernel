"""Tests for the Python 3.11 deprecation warning."""

from __future__ import annotations

import sys
import warnings

import pytest

from jupyter_databricks_kernel._deprecation import warn_if_python_311


def test_warns_on_python_311(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.11 triggers a FutureWarning that names v2.0."""
    monkeypatch.setattr(sys, "version_info", (3, 11, 9, "final", 0))

    with pytest.warns(FutureWarning, match="ends in v2.0"):
        warn_if_python_311()


def test_does_not_warn_on_python_312(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.12 emits no warning."""
    monkeypatch.setattr(sys, "version_info", (3, 12, 0, "final", 0))

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warn_if_python_311()
