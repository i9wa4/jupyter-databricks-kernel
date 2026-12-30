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

Follow the [workflow guide](docs/choose-a-workflow.md) to install the package,
register a kernel, and run the same notebook in Jupyter or from a terminal.

<!-- rumdl-disable-next-line MD033 -->
<a name="13-serverless-ssh-kernel"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="serverless-ssh"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="51-cluster-id"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="classic"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="find-your-kernel"></a>

Use [Serverless SSH](docs/choose-a-workflow.md#11-serverless-ssh) where the
workspace supports it. Use [Classic](docs/choose-a-workflow.md#12-classic)
for an approved all-purpose cluster. Check
[which kernels Jupyter sees](docs/choose-a-workflow.md#13-find-your-kernel)
before running the notebook.

<!-- rumdl-disable-next-line MD033 -->
<a name="choose-a-workflow"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="52-sync-settings"></a>

<!-- rumdl-disable-next-line MD033 -->
<a name="project-files-and-execution-limits"></a>

See [sync settings](docs/choose-a-workflow.md#6-file-sync-configuration)
for execution limits and configuration.

The [v1.7.2 workspace checks](docs/verification-history.md) exercised both
backends, with the cloud provider unverified in the retained run receipts.

## 2. Documentation

- [Documentation index](docs/index.md)
- [Runnable examples](examples/README.md)
- [Contributing](CONTRIBUTING.md)
