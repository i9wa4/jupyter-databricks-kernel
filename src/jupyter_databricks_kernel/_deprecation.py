"""Deprecation warnings for end-of-support Python versions."""

from __future__ import annotations

import logging
import sys
import warnings

logger = logging.getLogger(__name__)

MINIMUM_SUPPORTED_PYTHON = (3, 12)

PYTHON_311_MESSAGE = (
    "Python 3.11 support in jupyter-databricks-kernel ends in v2.0 "
    "(planned for Q1 2027). Upgrade to Python 3.12 or later."
)


def python_311_message() -> str | None:
    """Return the Python 3.11 deprecation message, or None on 3.12 and later."""
    if sys.version_info < MINIMUM_SUPPORTED_PYTHON:
        return PYTHON_311_MESSAGE
    return None


def warn_if_python_311() -> None:
    """Warn at startup when running on Python 3.11 or older.

    Python 3.11 support ends in v2.0 (planned for Q1 2027, see issue #15).
    Nothing is enforced yet. This emits a FutureWarning, which Python shows by
    default (DeprecationWarning is hidden outside __main__).

    The warning is attributed to the caller (stacklevel=2), so a ``module=``
    warning filter must name ``jupyter_databricks_kernel.kernel`` or
    ``jupyter_databricks_kernel.runner``. If the warning filters turn warnings
    into errors (``-W error``, ``PYTHONWARNINGS=error``), the message is logged
    instead so that startup never fails because of this notice.
    """
    message = python_311_message()
    if message is None:
        return
    try:
        warnings.warn(message, FutureWarning, stacklevel=2)
    except Warning:
        logger.warning(message)
