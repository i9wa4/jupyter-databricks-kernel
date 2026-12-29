"""Tests for kernel installation."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from shlex import split
from unittest.mock import MagicMock, patch

import pytest
from jupyter_client.kernelspec import KernelSpecManager

from jupyter_databricks_kernel.install import (
    KERNEL_NAME,
    KERNEL_SPEC,
    install_kernel,
    main,
)


class TestKernelSpec:
    """Tests for kernel specification constants."""

    def test_kernel_name(self) -> None:
        """Test that kernel name is correct."""
        assert KERNEL_NAME == "databricks"

    def test_kernel_spec_argv_starts_with_executable(self) -> None:
        """Test that argv starts with sys.executable."""
        assert KERNEL_SPEC["argv"][0] == sys.executable

    def test_kernel_spec_argv_has_module_flag(self) -> None:
        """Test that argv contains -m flag for module execution."""
        assert "-m" in KERNEL_SPEC["argv"]
        assert "jupyter_databricks_kernel" in KERNEL_SPEC["argv"]

    def test_kernel_spec_argv_has_connection_file(self) -> None:
        """Test that argv contains connection file placeholder."""
        assert "-f" in KERNEL_SPEC["argv"]
        assert "{connection_file}" in KERNEL_SPEC["argv"]

    def test_kernel_spec_display_name(self) -> None:
        """Test that display name is correct."""
        assert KERNEL_SPEC["display_name"] == "Databricks"

    def test_kernel_spec_language(self) -> None:
        """Test that language is python."""
        assert KERNEL_SPEC["language"] == "python"


@pytest.fixture
def isolated_jupyter_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "jupyter-data"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("JUPYTER_CONFIG_DIR", str(tmp_path / "jupyter-config"))
    monkeypatch.setenv("JUPYTER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("JUPYTER_PATH", str(tmp_path / "explicit-search-path"))
    return data_dir


class TestInstallKernel:
    """Tests for install_kernel function."""

    @patch("jupyter_client.kernelspec.KernelSpecManager")
    def test_install_kernel_default(self, mock_ksm_class: MagicMock) -> None:
        """Test default installation with prefix."""
        mock_ksm = MagicMock()
        mock_ksm.install_kernel_spec.return_value = "/path/to/kernels/databricks"
        mock_ksm_class.return_value = mock_ksm

        install_kernel(prefix=sys.prefix)

        mock_ksm.install_kernel_spec.assert_called_once()
        call_kwargs = mock_ksm.install_kernel_spec.call_args.kwargs
        assert call_kwargs["kernel_name"] == "databricks"
        assert call_kwargs["user"] is False
        assert call_kwargs["prefix"] == sys.prefix

    @patch("jupyter_client.kernelspec.KernelSpecManager")
    def test_install_kernel_user(self, mock_ksm_class: MagicMock) -> None:
        """Test user installation."""
        mock_ksm = MagicMock()
        mock_ksm.install_kernel_spec.return_value = (
            "/home/user/.local/share/jupyter/kernels/databricks"
        )
        mock_ksm_class.return_value = mock_ksm

        install_kernel(user=True)

        mock_ksm.install_kernel_spec.assert_called_once()
        call_kwargs = mock_ksm.install_kernel_spec.call_args.kwargs
        assert call_kwargs["kernel_name"] == "databricks"
        assert call_kwargs["user"] is True
        assert call_kwargs["prefix"] is None

    @patch("jupyter_client.kernelspec.KernelSpecManager")
    def test_install_kernel_custom_prefix(self, mock_ksm_class: MagicMock) -> None:
        """Test installation with custom prefix."""
        mock_ksm = MagicMock()
        mock_ksm.install_kernel_spec.return_value = (
            "/custom/path/share/jupyter/kernels/databricks"
        )
        mock_ksm_class.return_value = mock_ksm

        install_kernel(prefix="/custom/path")

        mock_ksm.install_kernel_spec.assert_called_once()
        call_kwargs = mock_ksm.install_kernel_spec.call_args.kwargs
        assert call_kwargs["kernel_name"] == "databricks"
        assert call_kwargs["user"] is False
        assert call_kwargs["prefix"] == "/custom/path"

    @pytest.mark.parametrize(
        ("serverless_ssh", "name"),
        [(False, "databricks"), (True, "databricks-serverless-ssh")],
    )
    @pytest.mark.parametrize("discovery", ["off_path", "on_path", "shadowed", "alias"])
    def test_reports_custom_prefix_destination(
        self,
        tmp_path: Path,
        isolated_jupyter_data: Path,
        capsys: pytest.CaptureFixture[str],
        serverless_ssh: bool,
        name: str,
        discovery: str,
    ) -> None:
        # Keep spaces in the prefix so the emitted value must be shell-quoted.
        prefix = tmp_path / "custom prefix"
        data_dir = prefix / "share" / "jupyter"
        destination = data_dir / "kernels" / name
        search_dir = isolated_jupyter_data / "kernels"
        search_dirs = [str(search_dir)]
        if discovery in {"on_path", "shadowed"}:
            search_dirs.append(str(destination.parent))
        if discovery == "shadowed":
            earlier_spec = search_dir / name
            earlier_spec.mkdir(parents=True)
            (earlier_spec / "kernel.json").write_text(
                json.dumps({**KERNEL_SPEC, "display_name": "Earlier kernel"})
            )
        if discovery == "alias":
            prefix.mkdir()
            alias = tmp_path / "prefix-alias"
            alias.symlink_to(prefix, target_is_directory=True)
            search_dirs.append(str(alias / "share" / "jupyter" / "kernels"))

        manager = KernelSpecManager(kernel_dirs=search_dirs, ensure_native_kernel=False)
        with patch("jupyter_client.kernelspec.KernelSpecManager", return_value=manager):
            install_kernel(prefix=str(prefix), serverless_ssh=serverless_ssh)

        installed = json.loads((destination / "kernel.json").read_text())
        assert installed["argv"] == KERNEL_SPEC["argv"]
        if serverless_ssh:
            assert installed["env"] == {
                "JUPYTER_DATABRICKS_KERNEL_BACKEND": "serverless-ssh"
            }
        else:
            assert "env" not in installed
        if discovery == "shadowed":
            assert manager.find_kernel_specs()[name] == str(earlier_spec)
        output = capsys.readouterr().out.splitlines()
        assert output[0] == f"Installed kernelspec {name} in {destination}"
        if discovery == "off_path":
            assert len(output) == 2
            assert output[1].startswith(
                "Note: This kernelspec is outside this environment's "
                "Jupyter search path. Add "
            )
            assert output[1].endswith(" to JUPYTER_PATH when launching Jupyter.")
            data_path = output[1].split("Add ", 1)[1].split(" to JUPYTER_PATH", 1)[0]
            assert split(data_path) == [str(data_dir)]
        else:
            assert len(output) == 1

    @pytest.mark.parametrize(
        ("serverless_ssh", "name"),
        [(False, "databricks"), (True, "databricks-serverless-ssh")],
    )
    def test_reports_user_destination(
        self,
        isolated_jupyter_data: Path,
        capsys: pytest.CaptureFixture[str],
        serverless_ssh: bool,
        name: str,
    ) -> None:
        manager = KernelSpecManager()
        user_kernels = isolated_jupyter_data / "kernels"
        assert Path(manager.user_kernel_dir) == user_kernels
        assert str(user_kernels) in manager.kernel_dirs
        with patch("jupyter_client.kernelspec.KernelSpecManager", return_value=manager):
            install_kernel(user=True, serverless_ssh=serverless_ssh)

        destination = user_kernels / name
        installed = json.loads((destination / "kernel.json").read_text())
        assert installed["argv"] == KERNEL_SPEC["argv"]
        assert capsys.readouterr().out.splitlines() == [
            f"Installed kernelspec {name} in {destination}"
        ]

    @pytest.mark.parametrize(
        ("serverless_ssh", "name"),
        [(False, "databricks"), (True, "databricks-serverless-ssh")],
    )
    def test_reports_default_environment_destination(
        self,
        isolated_jupyter_data: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        serverless_ssh: bool,
        name: str,
    ) -> None:
        prefix = isolated_jupyter_data.parent / "environment"
        kernels_dir = prefix / "share" / "jupyter" / "kernels"
        manager = KernelSpecManager(kernel_dirs=[str(kernels_dir)])
        monkeypatch.setattr(sys, "prefix", str(prefix))
        argv = ["install"]
        if serverless_ssh:
            argv.extend(("--serverless-ssh", "--profile", "fixture-profile"))
        monkeypatch.setattr(sys, "argv", argv)

        with (
            patch("jupyter_client.kernelspec.KernelSpecManager", return_value=manager),
            patch("jupyter_databricks_kernel.install.confirm_binding") as confirm,
        ):
            main()

        destination = kernels_dir / name
        installed = json.loads((destination / "kernel.json").read_text())
        assert installed["argv"] == KERNEL_SPEC["argv"]
        if serverless_ssh:
            confirm.assert_called_once_with("fixture-profile")
            assert installed["env"] == {
                "JUPYTER_DATABRICKS_KERNEL_BACKEND": "serverless-ssh"
            }
        else:
            confirm.assert_not_called()
            assert "env" not in installed
        assert capsys.readouterr().out.splitlines() == [
            f"Installed kernelspec {name} in {destination}"
        ]

    @patch("jupyter_client.kernelspec.KernelSpecManager")
    def test_install_kernel_writes_kernel_json(self, mock_ksm_class: MagicMock) -> None:
        """Test that kernel.json is written to temp directory."""
        mock_ksm = MagicMock()
        mock_ksm.install_kernel_spec.return_value = "/path/to/kernels/databricks"
        mock_ksm_class.return_value = mock_ksm

        install_kernel(prefix=sys.prefix)

        # Verify install_kernel_spec was called with a valid directory
        call_args = mock_ksm.install_kernel_spec.call_args
        source_dir = call_args.args[0]
        assert source_dir is not None


class TestMain:
    """Tests for main CLI function."""

    @patch("jupyter_databricks_kernel.install.install_kernel")
    def test_main_default_args(self, mock_install: MagicMock) -> None:
        """Test main with no arguments uses sys.prefix."""
        with patch("sys.argv", ["install"]):
            main()

        mock_install.assert_called_once_with(prefix=sys.prefix)

    @patch("jupyter_databricks_kernel.install.install_kernel")
    def test_main_user_flag(self, mock_install: MagicMock) -> None:
        """Test main with --user flag."""
        with patch("sys.argv", ["install", "--user"]):
            main()

        mock_install.assert_called_once_with(user=True)

    @patch("jupyter_databricks_kernel.install.install_kernel")
    def test_main_sys_prefix_flag(self, mock_install: MagicMock) -> None:
        """Test main with --sys-prefix flag."""
        with patch("sys.argv", ["install", "--sys-prefix"]):
            main()

        mock_install.assert_called_once_with(prefix=sys.prefix)

    @patch("jupyter_databricks_kernel.install.install_kernel")
    def test_main_prefix_option(self, mock_install: MagicMock) -> None:
        """Test main with --prefix option."""
        with patch("sys.argv", ["install", "--prefix", "/custom/path"]):
            main()

        mock_install.assert_called_once_with(prefix="/custom/path")

    @patch("jupyter_databricks_kernel.install.install_kernel")
    def test_main_user_takes_precedence(self, mock_install: MagicMock) -> None:
        """Test that --user takes precedence over --prefix."""
        with patch("sys.argv", ["install", "--user", "--prefix", "/custom/path"]):
            main()

        mock_install.assert_called_once_with(user=True)


def test_installer_help_links_to_workflow(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["install", "--help"])
    with pytest.raises(SystemExit) as result:
        main()
    assert result.value.code == 0
    help_text = capsys.readouterr().out
    url = "https://github.com/i9wa4/jupyter-databricks-kernel/blob/main/docs/choose-a-workflow.md"
    assert help_text.count(url) == 1
    for flag in ("--user", "--sys-prefix", "--prefix", "--serverless-ssh", "--profile"):
        assert flag in help_text


def test_kernel_info_defaults_to_workflow_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from traitlets import List

    from jupyter_databricks_kernel import __version__
    from jupyter_databricks_kernel.config import Config
    from jupyter_databricks_kernel.kernel import DatabricksKernel

    monkeypatch.delenv("JUPYTER_DATABRICKS_KERNEL_BACKEND", raising=False)
    monkeypatch.setattr(Config, "load", lambda **_: Config())
    kernel = DatabricksKernel()
    assert kernel.kernel_info["implementation_version"] == __version__
    assert kernel.kernel_info["help_links"] == [
        {
            "text": "Choose a notebook workflow",
            "url": "https://github.com/i9wa4/jupyter-databricks-kernel/blob/main/docs/choose-a-workflow.md",
        }
    ]

    links = [{"text": "Custom help", "url": "https://example.test/help"}]
    assert DatabricksKernel(help_links=links).kernel_info["help_links"] == links
    assert DatabricksKernel(help_links=[]).kernel_info["help_links"] == []

    class CustomHelpKernel(DatabricksKernel):
        help_links = List(default_value=links)

    assert CustomHelpKernel().kernel_info["help_links"] == links
    assert CustomHelpKernel(help_links=[]).kernel_info["help_links"] == []
