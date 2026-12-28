# Choose a notebook workflow for Databricks

Use the Serverless SSH kernel when you want to edit a local notebook and Python
modules, run Python and Spark on Databricks, and keep the executed notebook
locally. Your editor and agent work from the local project. The kernel
synchronizes project files and executes cells on remote compute.

## 1. Set up the kernel

For Serverless SSH, use Databricks CLI v1.30.0, an existing workspace OAuth
profile, and a workspace that allows Serverless SSH port forwarding. Install the
kernel in the environment you use for local Jupyter, then register the
Serverless SSH kernelspec for the named profile. Confirm the workspace and user
when prompted.
[Serverless SSH setup](../examples/README.md#set-up-serverless-ssh-once) ·
[Databricks SSH requirements](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel)

The first cell can start an internal bootstrap job and incur compute charges.
You can run this workflow without defining or deploying your own job. Shutting
down the kernel closes its SSH connection. The Databricks CLI handles remote
idle termination. The kernel requests a one-hour server lifetime and a
30-second shutdown delay after the last client disconnects. Compute can keep
incurring charges while the tunnel runs. The CLI may retain workspace files
and key metadata for the connection.
[Databricks SSH costs and lifetime](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel#costs-and-maximum-lifetime)

Choose the Classic `databricks` kernelspec if you use an authorized Classic
all-purpose cluster or Serverless SSH is unavailable in your workspace. Classic
uses Command Execution and its own file synchronization path.
[Classic setup](../README.md#classic)

## 2. Edit, run and inspect

1. Open a local project directory approved for transfer. Treat every file in
   that directory as eligible for upload. Keep credentials and local-only data
   outside it. Use the notebook and nested module from the
   [local-first example](../examples/README.md#local-first).
   Edit the local files. Serverless SSH checks the remote snapshot before each
   cell and preserves the relative paths of synchronized files.
2. Run the notebook with standard `jupyter execute` and explicitly select
   `databricks-serverless-ssh`. Send the executed notebook to a fresh sibling
   output directory outside the project being synchronized. The example gives
   the exact command and timeout options.
3. Inspect the exit status, errors and saved cells. For a known Python error,
   fix the source and use a new output destination when you run again. If a cell
   was interrupted after possible dispatch, check whether it took effect before
   choosing a manual retry. Restarting the kernel gives you a fresh worker. It
   does not replay the cell.
   [Serverless SSH recovery](#7-serverless-ssh-profile-and-recovery) ·
   [Workflow acceptance criteria](https://github.com/i9wa4/jupyter-databricks-kernel/issues/581)

For interactive work, open the same source notebook in your Jupyter client and
select the same kernelspec. Keep the kernel active to retain Python state
between cells. A separate CLI invocation starts a fresh kernel. In an active
Python session, importing a module again can reuse the cached module. Update
imported names explicitly when you reload a module.

## 3. Execution evidence

With the published kernel v1.6.0 and Databricks CLI v1.30.0, standard
`jupyter execute` ran both cells of the notebook. The kernel synchronized and
imported a nested Python module, retained its value of 42 in the second cell,
and ran a Spark aggregate with five rows and a sum of 15.

A separately approved second run used a fresh kernel and a fresh project copy
with the same notebook bytes, versions and profile. The module value was the
only source change, from 42 to 43. The new kernel imported and retained 43 and
returned the same Spark result. Both runs exited 0 and saved separate sibling
notebooks beside their respective projects, using different output names. The
notebook bytes matched across runs, and the notebook and module bytes matched
before and after each run in its own copy.
[Workflow acceptance criteria](https://github.com/i9wa4/jupyter-databricks-kernel/issues/581)
·
[Guide evidence scope](https://github.com/i9wa4/jupyter-databricks-kernel/issues/583)

The v1.6.0 Serverless SSH kernel can return bounded pandas previews as HTML
alongside plain text. The real runs above measured saved text output.
[Pandas previews in v1.6.0](https://github.com/i9wa4/jupyter-databricks-kernel/pull/575)

Further checks include editing and rerunning in one project directory,
same-kernel reload, interactive Jupyter clients and editor rendering, saved rich
output on real compute, the full Classic workflow, and a fresh end-to-end
install. The runs also leave open binary transfers and cache
behavior, kernel-side sync-root and output-path resolution, broader path
isolation, live failures and recovery after unknown outcomes, CLI-retained
assets, remote server shutdown, Jobs identity, count and terminal state,
provider cleanup and charges.
[Module reload verification](https://github.com/i9wa4/jupyter-databricks-kernel/issues/570)
·
[Tunnel lifecycle](https://github.com/i9wa4/jupyter-databricks-kernel/issues/565)

## 4. Compare the alternatives

| Workflow                         | When to choose it                                                                                                                                                                                                                                                                   |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Databricks Connect               | Debug Python locally and send supported Spark operations and user-defined functions to Databricks. Set up the client and compatible remote compute. [Databricks Connect](https://docs.databricks.com/aws/en/dev-tools/databricks-connect/)                                          |
| Declarative Automation Bundles   | Define repeatable deployments and jobs. `bundle sync` can also copy local changes before you commit them. [Bundles](https://docs.databricks.com/aws/en/dev-tools/bundles/) · [Bundle sync](https://docs.databricks.com/aws/en/dev-tools/cli/bundle-commands#databricks-bundle-sync) |
| Jobs Submit                      | Submit a one-time remote run with explicit task definitions and inputs. Inspect results through Jobs tooling. [Jobs Submit](https://docs.databricks.com/aws/en/dev-tools/cli/reference/jobs-commands#databricks-jobs-submit)                                                        |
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

Run local notebooks with `jupyter execute` or open them in your Jupyter editor.
The
[table-exporter example](../examples/table-exporter/README.md#migrate-existing-files-to-jupyter)
covers script and notebook migration.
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

The v1.7.1 Serverless run verified an imported nested module, a retained value
in the same worker, and a Spark result saved by standard `jupyter execute`.
The retained receipts did not establish which cloud hosted that run. The
upstream docs and local profile checks do not establish live Azure or Google
Cloud compatibility for this kernel.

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
