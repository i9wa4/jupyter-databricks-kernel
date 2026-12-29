---
type: guide
description: Install a Databricks kernel, run a local notebook, and inspect the result with standard Jupyter.
---

# Choose a notebook workflow for Databricks

Edit your notebook and modules locally. The kernel synchronizes selected
project files, sends cells to remote Python and Spark, and returns results to
Jupyter. Use the same notebook from an editor or a terminal.

## 1. Set up the kernel

Use Python 3.11 or later. Install the package in the environment that will
run the kernel. Install NBClient in the environment that launches
`jupyter execute`. Use JupyterLab or Jupyter Notebook for interactive work.

```bash
python -m pip install jupyter-databricks-kernel
```

In an existing uv project, use `uv add jupyter-databricks-kernel` and run the
Python commands with `uv run`. In a separate launcher environment, install
`jupyter-core` for the `jupyter` command and `nbclient` for `jupyter execute`.

### 1.1. Serverless SSH

You need the Databricks CLI on `PATH` (v1.30.0 is the documented baseline),
a named direct workspace OAuth profile, and a workspace that allows Serverless
SSH port forwarding. Confirm the workspace and user when setup prompts you.

```bash
databricks auth login --host https://your-workspace-url --profile NAME
python -m jupyter_databricks_kernel.install --serverless-ssh --profile NAME
```

Select **Databricks Serverless SSH** or use the kernelspec
`databricks-serverless-ssh`. The first cell may start billable compute.
[Profile requirements and recovery](#7-serverless-ssh-profile-and-recovery) ·
[Databricks SSH requirements](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel)

### 1.2. Classic

Use an authorized Classic all-purpose cluster. Sign in and select the cluster
before launching Jupyter in the same environment.

```bash
databricks auth login --profile NAME --configure-cluster
export DATABRICKS_CONFIG_PROFILE=NAME
python -m jupyter_databricks_kernel.install
```

Select **Databricks** or use the kernelspec `databricks`. The installer
without flags registers Classic. [Classic routing](#5-classic-routing)

### 1.3. Find your kernel

Run `jupyter kernelspec list` from the launcher environment or check the
kernel picker in your editor. The kernelspec records the interpreter that ran
the installer. For a custom prefix outside the launcher's search path, add
`PATH/share/jupyter` to its `JUPYTER_PATH` and keep the existing entries.
Use `jupyter --paths` and `python -m jupyter_databricks_kernel.install --help`
to verify the paths and installation options.

## 2. Edit, run and inspect

Open a project approved for file transfer. Keep credentials and local-only
data outside it. The [local-first example](../examples/README.md#local-first)
provides a notebook and a nested module you can copy and edit. The nearest
`pyproject.toml` determines the sync root. Keep output outside that root.
[File sync configuration](#6-file-sync-configuration)

Run the notebook with an explicit kernelspec and a fresh output path. From
the example's project directory:

```bash
mkdir -p ../outputs || exit 1
output=../outputs/executed
if [ -e "${output}.ipynb" ] || [ -L "${output}.ipynb" ]; then
  printf '%s\n' "Choose a fresh output name." >&2
  exit 1
fi
jupyter execute analysis.ipynb \
  --kernel_name=databricks-serverless-ssh \
  --timeout=600 --startup_timeout=60 \
  --output="$output" || exit 1
test -f "${output}.ipynb" || exit 1
```

For Classic, choose `--kernel_name=databricks`. Check `jupyter execute --help`
for timeout options. The standard run stops on the first cell error by default.
Check the exit status before opening the saved notebook. When retrying after
a known error, fix the source and choose a fresh output path. If dispatch may
have happened, check the cell's effects before manually retrying.
[Serverless SSH recovery](#7-serverless-ssh-profile-and-recovery)

For interactive work, open the same source notebook in a Jupyter client and
select the same kernel. Keep the kernel active to retain state across cells.
After editing an already imported module, reload it and refresh any names
imported from it. Each separate CLI invocation starts a fresh kernel.

## 3. Execution evidence

[Verification history](verification-history.md) records the exact versions,
backends, and results for workspace runs and local synthetic checks. The
published v1.7.2 package ran complete notebooks on both Serverless SSH and
Classic. The v1.8.0 migration check used local synthetic SSH and Spark.

## 4. Compare the alternatives

| Workflow                         | When to choose it                                                                                                                                                                                                                                                                   |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Databricks Connect               | Debug Python locally and send supported Spark operations and user-defined functions to Databricks. Set up the client and compatible remote compute. [Databricks Connect](https://docs.databricks.com/aws/en/dev-tools/databricks-connect/)                                          |
| Declarative Automation Bundles   | Define repeatable deployments and jobs. `bundle sync` can also copy local changes before you commit them. [Bundles](https://docs.databricks.com/aws/en/dev-tools/bundles/) · [Bundle sync](https://docs.databricks.com/aws/en/dev-tools/cli/bundle-commands#databricks-bundle-sync) |
| Databricks extension for VS Code | Work in the extension's workflow for workspace synchronization, job execution and Databricks Connect debugging. [Databricks extension](https://docs.databricks.com/aws/en/dev-tools/vscode-ext/) · [Run code](https://docs.databricks.com/aws/en/dev-tools/vscode-ext/run)          |
| Native Databricks SSH            | Use an IDE or terminal with a remote workspace directory and Python environment. [Databricks SSH](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel)                                                                                                                          |
| Databricks Labs JupyterLab       | Consult the archived repository for its SSH cluster workflow and project setup. Current compute support and comparable project synchronization remain unverified. [Archived integration](https://github.com/databrickslabs/jupyterlab-integration)                                  |

## 5. Classic routing

Classic uses an authorized all-purpose cluster. The first cell may wait
several minutes to start a stopped cluster. Set a cell timeout appropriate
for that wait. Use `jupyter execute --help` for cell and kernel startup
timeouts. Run from the same local environment whose credentials and config
your Jupyter kernel inherits.

The cluster ID comes from the first of these sources that sets it:

1. `DATABRICKS_CLUSTER_ID`.
2. The active profile in `$HOME/.databrickscfg`. Choose it with
   `DATABRICKS_CONFIG_PROFILE`, which defaults to `DEFAULT`.
3. The project-local `.databricks/jupyter-databricks-kernel.json`.

The JSON file can set `cluster_id` and `mcp_profile`, a routing hint for an
external MCP adapter. Keep credentials in the
[Databricks SDK authentication locations](https://docs.databricks.com/aws/en/dev-tools/sdk-python#authentication).
The package reads its own JSON filename and excludes `.databricks/` from
sync. A companion MCP server can call `DatabricksExecutor` on Classic and
owns its own transport, authentication, session storage, and output files.

Select the Classic kernel and [run the notebook](#2-edit-run-and-inspect).
[Papermill](https://papermill.readthedocs.io/) can pass parameters to a notebook
through the Classic Jupyter kernel.

## 6. File sync configuration

Configure file selection in the nearest project `pyproject.toml`. Without
one, the kernel uses the local launch directory and its default sync settings.
Keep output files outside the sync root if you do not want them copied back
on a later run.

```toml
[tool.jupyter-databricks-kernel.sync]
enabled = true
source = "."
exclude = ["data/", "*.log"]
max_size_mb = 100.0
max_file_size_mb = 10.0
compression_level = 1
use_gitignore = true
```

Sync is enabled by default with source `"."`, no extra excludes, and no size
limits. `use_gitignore` defaults to `true`. ZIP compression accepts levels
0 through 9 and otherwise uses Python's default. When sync feels slow, inspect
the selected paths and exclude generated files, local environments, and large
data before increasing a timeout.

<!-- rumdl-disable-next-line MD033 -->
<a name="classic-extraction-safety"></a>

### 6.1. Classic extraction safety

Use a dedicated absolute, driver-local extraction directory if you set
`sync.workspace_extract_dir`. The `JUPYTER_DATABRICKS_KERNEL_EXTRACT_DIR`
environment variable takes precedence. The path must be at least two levels
deep. Paths under `/Workspace`, parent components such as `..`, and control
characters are refused. The kernel deletes and recreates its dedicated
extraction directory on sync. Avoid using a directory that contains other
data. For default paths the driver UID selects the parent and the local
project name and hash select the leaf.

The kernel checks the direct parent's type, ownership, and permissions. It
accepts the root-owned sticky `/tmp` parent. Before deleting an existing
extraction directory, it checks the directory's type, owner, and
`.jupyter_databricks_kernel` marker. It creates its replacement with mode
`0700` and checks its permissions before writing. Later setup steps recheck
the extraction directory. These checks cover the direct parent and leaf.
Driver UID checks cannot separate users sharing the same OS identity. Run
kernels using the same driver UID and project root sequentially when they sync.

On a refusal, use a separate dedicated path. If an earlier kernel left an
unmarked directory, remove or rename it only if you own it and have checked
its contents.

## 7. Serverless SSH profile and recovery

Databricks upstream documents its Beta SSH feature on
[AWS](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel),
[Azure](https://learn.microsoft.com/en-us/azure/databricks/dev-tools/ssh-tunnel),
and [Google Cloud](https://docs.databricks.com/gcp/en/dev-tools/ssh-tunnel).
The upstream minimum CLI version is 1.5.0. Use v1.30.0 for this kernel's
Serverless SSH workflow.

Use a named direct HTTPS workspace profile with Databricks CLI OAuth user
sign-in. Setup saves an owner-only local binding to the profile, workspace,
and principal, and the kernel checks it when it connects. The projected CLI
profile contains only the host and OAuth type. Setup rejects token,
password, client credential, Azure workspace-resource, and Google credential
fields in the source profile. If the source has an account or workspace
routing ID, it requires a canonical AWS workspace hostname before dropping
those fields. This condition is specific to profiles with routing IDs.

[Verification history](verification-history.md) describes the workspace runs.

Sign in from a terminal and rerun setup if the bound profile is missing,
changed, or expired. For an error before dispatch, check workspace port
forwarding and the selected profile first. The kernel suppresses SSH CLI stderr,
so the error may omit the provider's reason. For an unknown outcome after
dispatch, inspect possible effects before manually retrying and restart the
kernel for a fresh worker.

Serverless SSH handles one shell and one cell at a time. Large text and
tracebacks can be truncated. Interactive prompts, widgets, and IPython
magics are outside the supported Serverless workflow. See
[execution evidence](#3-execution-evidence) for the limits of live output and
editor verification.

The project supports Python 3.11 or later. Python 3.11 issues a deprecation
notice on startup, with removal planned for v2.0. Use Python 3.12 or later
to avoid the notice.
