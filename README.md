# jupyter-databricks-kernel

**Keep your project local. Run Python and Spark remotely.**

[![PyPI version](https://badge.fury.io/py/jupyter-databricks-kernel.svg)](https://badge.fury.io/py/jupyter-databricks-kernel)
[![CI](https://github.com/i9wa4/jupyter-databricks-kernel/actions/workflows/ci.yaml/badge.svg)](https://github.com/i9wa4/jupyter-databricks-kernel/actions/workflows/ci.yaml)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python](https://img.shields.io/pypi/pyversions/jupyter-databricks-kernel.svg)](https://pypi.org/project/jupyter-databricks-kernel/)

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/i9wa4/jupyter-databricks-kernel)

Edit your notebook and Python modules locally. The kernel copies selected
project files to Databricks and sends cells to remote Python and Spark.
Open the notebook in Jupyter or run it from a terminal and save results locally.

```mermaid
flowchart LR
    subgraph Local["Your machine"]
        notebook["Notebook and Python modules"] --> jupyter["Jupyter editor or CLI"]
        jupyter --> kernel["Databricks kernel"]
        kernel --> results["Cell output and saved notebook"]
    end
    subgraph Remote["Databricks workspace"]
        serverless["Serverless SSH · Python and Spark"]
        classic["Classic Command Execution (installer default) · Python and Spark"]
    end
    kernel <-->|"Selected files, cells, and output"| serverless
    kernel <-->|"Optional Classic route"| classic
```

<!-- rumdl-disable-next-line MD033 -->
<a name="3-quick-start"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="quick-start"></a>

## 1. Quick start

Use Python 3.11 or later and install the kernel in a local Python environment.
In the environment that launches Jupyter, use `jupyter-core` for the `jupyter`
command, [nbclient](https://nbclient.readthedocs.io/en/latest/) for
`jupyter execute`, and JupyterLab or Jupyter Notebook for interactive use.

```bash
python -m pip install jupyter-databricks-kernel
```

In an existing uv project, use `uv add jupyter-databricks-kernel` and run the
Python commands with `uv run`.

<!-- rumdl-disable-next-line MD033 -->
<a name="13-serverless-ssh-kernel"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="serverless-ssh"></a>

### 1.1. Serverless SSH

You need Databricks CLI v1.30.0 on `PATH`, a named direct workspace OAuth
profile, and a workspace that allows
[Serverless port forwarding](https://docs.databricks.com/aws/en/admin/workspace-settings/port-forwarding-serverless).
The first cell can start a bootstrap job and incur compute charges.

```bash
databricks auth login --host https://your-workspace-url --profile NAME
python -m jupyter_databricks_kernel.install --serverless-ssh --profile NAME
```

Confirm the workspace and user in the terminal. Select
**Databricks Serverless SSH** in your editor, or run the
[local-first notebook](./examples/README.md#local-first) with `jupyter execute`
and `--kernel_name=databricks-serverless-ssh`. This route requires no cluster
ID.

[Detailed setup](./examples/README.md#set-up-serverless-ssh-once) ·
[Profile requirements, cloud verification, and recovery](./docs/choose-a-workflow.md#7-serverless-ssh-profile-and-recovery)

<!-- rumdl-disable-next-line MD033 -->
<a name="51-cluster-id"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="classic"></a>

### 1.2. Classic

Choose Classic when you have access to an all-purpose cluster. Sign in to
the workspace and select your cluster.

```bash
databricks auth login --profile NAME --configure-cluster
export DATABRICKS_CONFIG_PROFILE=NAME
python -m jupyter_databricks_kernel.install
```

Select **Databricks** in your editor, or use `jupyter execute` with
`--kernel_name=databricks`. The installer without flags registers the Classic
kernel. Select the other kernelspec explicitly to change compute routes.

[Classic authentication and cluster selection](./docs/choose-a-workflow.md#5-classic-routing)

<!-- rumdl-disable-next-line MD033 -->
<a name="find-your-kernel"></a>

### 1.3. Find your kernel

The installer records the Python interpreter that runs it. Run
`jupyter kernelspec list` in the environment that launches your terminal
client, or check the kernel picker in your editor.

For a custom prefix outside that launcher's search path, add
`PATH/share/jupyter` to its `JUPYTER_PATH` and keep the existing entries. Check
`jupyter --paths` and `jupyter kernelspec list` from the launcher. Use
`python -m jupyter_databricks_kernel.install --help` for installation options.

<!-- rumdl-disable-next-line MD033 -->
<a name="choose-a-workflow"></a>

## 2. Choose a workflow

- Open a local notebook in a Jupyter editor or run it to a separate output
  file with `jupyter execute`. Follow the
  [local-first example](./examples/README.md#local-first).
- Run scripts and notebooks directly on Classic. Start with the
  [table-exporter example](./examples/table-exporter/) or
  `databricks-run --help`. `databricks-run --serverless` exits with an
  unsupported-backend error.
- Compare native SSH, Databricks Connect, Bundles, Jobs, and IDE options in the
  [decision guide](./docs/choose-a-workflow.md).

<!-- rumdl-disable-next-line MD033 -->
<a name="52-sync-settings"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="project-files-and-execution-limits"></a>

## 3. Project files and execution limits

Open only a local directory approved for transfer. Keep credentials and
local-only data outside it. File selection respects `.gitignore` by default.
The [sync reference](./docs/choose-a-workflow.md#6-file-sync-configuration)
explains exclusions, size limits, and safe Classic extraction paths.

Databricks documents native SSH on
[AWS](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel),
[Azure](https://learn.microsoft.com/en-us/azure/databricks/dev-tools/ssh-tunnel),
and [Google Cloud](https://docs.databricks.com/gcp/en/dev-tools/ssh-tunnel).
This kernel has its own
[profile requirements and evidence limits](./docs/choose-a-workflow.md#7-serverless-ssh-profile-and-recovery).
The recorded v1.7.1 Serverless run verified a nested import, cell state, and
Spark. The provider, editor rendering, and rich output from real Spark
results remain unverified. Interactive prompts and widgets are unsupported.
If a cell may have run
without returning a result, check its effects before choosing a manual retry.

<!-- rumdl-disable-next-line MD033 -->
<a name="development"></a>

## 4. Development

[Contributing](CONTRIBUTING.md) · [Releasing](RELEASING.md) ·
[Apache License 2.0](LICENSE)
