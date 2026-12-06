"""Deprecation warnings for end-of-support Python versions."""

from __future__ import annotations

import sys
import warnings

MINIMUM_SUPPORTED_PYTHON = (3, 12)


def warn_if_python_311() -> None:
    """Warn at startup when running on Python 3.11 or older.

    Python 3.11 support ends in v2.0 (planned for Q1 2027, see issue #15).
    Nothing is enforced yet; this only emits a FutureWarning, which Python
    shows by default (DeprecationWarning is hidden outside __main__).
    """
    if sys.version_info < MINIMUM_SUPPORTED_PYTHON:
        warnings.warn(
            "Python 3.11 support in jupyter-databricks-kernel ends in v2.0 "
            "(planned for Q1 2027). Upgrade to Python 3.12 or later.",
            FutureWarning,
            stacklevel=2,
        )
