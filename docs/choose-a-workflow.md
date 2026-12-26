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
[Serverless SSH kernel setup](../README.md#13-serverless-ssh-kernel) ·
[Databricks SSH requirements](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel)

The first cell can start an internal bootstrap job and incur compute charges.
You can run this workflow without defining or deploying your own job. Shutting
down the kernel closes its SSH connection. The Databricks CLI handles remote
idle termination. The kernel requests a one-hour server lifetime and a
30-second shutdown delay after the last client disconnects. Compute can keep
incurring charges while the tunnel runs. The CLI may retain workspace files
and key metadata for the connection.
[Serverless SSH lifecycle](../README.md#13-serverless-ssh-kernel) ·
[Databricks SSH costs and lifetime](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel#costs-and-maximum-lifetime)

Choose the Classic `databricks` kernelspec if you use an authorized Classic
all-purpose cluster or Serverless SSH is unavailable in your workspace. Classic
uses Command Execution and its own file synchronization path.
[Classic setup](../README.md#3-quick-start)

## 2. Edit, run and inspect

1. Open a local project directory approved for transfer. Treat every file in
   that directory as eligible for upload. Keep credentials and local-only data
   outside it. Use the notebook and nested module from the
   [local-first example](https://github.com/i9wa4/jupyter-databricks-kernel/blob/392d0254df4a67cd81eb0d7be02da654c41d9a6a/examples/README.md#local-first).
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
   [Serverless SSH recovery](../README.md#13-serverless-ssh-kernel) ·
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
