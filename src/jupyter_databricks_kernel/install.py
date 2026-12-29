"""Kernel installation script."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from os.path import realpath
from pathlib import Path
from shlex import quote
from typing import Any, TypedDict

from . import _WORKFLOW_GUIDE_URL
from .serverless_poc import PoCError
from .serverless_profile import confirm_binding
from .serverless_ssh import BACKEND_ENV, SERVERLESS_SSH

KERNEL_NAME = "databricks"
KERNEL_SPEC: dict[str, Any] = {
    "argv": [
        sys.executable,
        "-m",
        "jupyter_databricks_kernel",
        "-f",
        "{connection_file}",
    ],
    "display_name": "Databricks",
    "language": "python",
}


class _InstallOptions(TypedDict, total=False):
    serverless_ssh: bool


def install_kernel(
    user: bool = False, prefix: str | None = None, *, serverless_ssh: bool = False
) -> None:
    """Install the Databricks kernel spec.

    Args:
        user: Install to user directory (~/.local/share/jupyter/kernels/)
        prefix: Install to specific prefix (e.g., sys.prefix for venv)
        serverless_ssh: Install the opt-in Serverless SSH kernelspec.
    """
    from jupyter_client.kernelspec import KernelSpecManager

    name = KERNEL_NAME
    spec = KERNEL_SPEC
    if serverless_ssh:
        name = "databricks-serverless-ssh"
        spec = {
            **KERNEL_SPEC,
            "display_name": "Databricks Serverless SSH",
            "interrupt_mode": "message",
            "env": {BACKEND_ENV: SERVERLESS_SSH},
        }
    with tempfile.TemporaryDirectory() as td:
        kernel_dir = Path(td)
        with open(kernel_dir / "kernel.json", "w") as f:
            json.dump(spec, f, indent=2)

        ksm = KernelSpecManager()
        dest = ksm.install_kernel_spec(
            str(kernel_dir),
            kernel_name=name,
            user=user,
            prefix=prefix,
        )

    print(f"Installed kernelspec {name} in {dest}")
    kernels_dir = Path(dest).parent
    search_dirs = {Path(realpath(directory)) for directory in ksm.kernel_dirs}
    if Path(realpath(kernels_dir)) not in search_dirs:
        data_dir = quote(str(kernels_dir.parent.absolute()))
        print(
            "Note: This kernelspec is outside this environment's Jupyter search path. "
            f"Add {data_dir} to JUPYTER_PATH when launching Jupyter."
        )


def main() -> None:
    """CLI entry point for kernel installation."""
    parser = argparse.ArgumentParser(
        description="Install the Databricks kernel",
        epilog=f"Choose a notebook workflow: {_WORKFLOW_GUIDE_URL}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--user",
        action="store_true",
        help="Install for the current user (~/.local/share/jupyter/kernels/)",
    )
    parser.add_argument(
        "--sys-prefix",
        action="store_true",
        help="Install to sys.prefix (current venv). This is the default.",
    )
    parser.add_argument(
        "--prefix",
        type=str,
        help="Install to a specific prefix",
    )

    parser.add_argument(
        "--serverless-ssh",
        action="store_true",
        help="Install the Serverless SSH kernel",
    )
    parser.add_argument(
        "--profile", metavar="NAME", help="Existing workspace CLI OAuth profile"
    )
    args = parser.parse_args()
    if args.serverless_ssh:
        if not args.profile:
            parser.error("--serverless-ssh requires --profile NAME")
        try:
            confirm_binding(args.profile)
        except PoCError as error:
            parser.error(str(error))
    elif args.profile is not None:
        parser.error("--profile requires --serverless-ssh")
    kwargs: _InstallOptions = {"serverless_ssh": True} if args.serverless_ssh else {}

    if args.user:
        install_kernel(user=True, **kwargs)
    elif args.prefix:
        install_kernel(prefix=args.prefix, **kwargs)
    else:
        # Default: --sys-prefix
        install_kernel(prefix=sys.prefix, **kwargs)


if __name__ == "__main__":
    main()
