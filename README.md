# jupyter-databricks-kernel

[![PyPI version](https://badge.fury.io/py/jupyter-databricks-kernel.svg)](https://badge.fury.io/py/jupyter-databricks-kernel)
[![CI](https://github.com/i9wa4/jupyter-databricks-kernel/actions/workflows/ci.yaml/badge.svg)](https://github.com/i9wa4/jupyter-databricks-kernel/actions/workflows/ci.yaml)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python](https://img.shields.io/pypi/pyversions/jupyter-databricks-kernel.svg)](https://pypi.org/project/jupyter-databricks-kernel/)

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/i9wa4/jupyter-databricks-kernel)

A Jupyter kernel for complete remote execution on Databricks clusters.

See [Choose a notebook workflow for Databricks](docs/choose-a-workflow.md).

## 1. Features

- Execute Python code entirely on Databricks clusters
  - Works with VS Code, JupyterLab, and other Jupyter frontends
  - CLI execution support with `jupyter execute` command
- Automatic file synchronization to the Databricks cluster driver node
  - Syncs your local project files to the cluster driver node before each
    execution
  - Respects `.gitignore` patterns and configurable exclude rules
  - Configurable size limits to prevent syncing large files

## 2. Requirements

- Python 3.11 or later. Support for Python 3.11 ends in v2.0, planned for Q1
  2027. On Python 3.11, the kernel and runner issue a startup `FutureWarning`.
  The notebook shows it on the first non-silent cell if Python emits it.
  `-W ignore::FutureWarning` or `PYTHONWARNINGS=ignore::FutureWarning`
  suppresses the warning. When the active filter treats the warning as an error,
  startup continues and the notice goes only to the logger. Upgrade to Python
  3.12 or later to stop the warning.
- Databricks workspace with authentication configured (supports Personal Access
  Token, OAuth M2M with Service Principal, etc.)
- A compute route (choose one):
  - Serverless SSH (opt-in): Databricks CLI v1.30.0 on `PATH`, a named direct
    workspace OAuth user-to-machine profile, and a workspace that allows
    [port forwarding to serverless compute][serverless-port-forwarding].
    No cluster ID.
  - Classic: an all-purpose cluster.

## 3. Quick start

In a uv project, install the package into the project's Python environment:

```bash
uv add jupyter-databricks-kernel
```

The `uv add` and `uv run` examples assume a uv project. If you use an existing
Python and Jupyter environment outside a uv project, activate it and install
the package before choosing a backend:

```bash
python -m pip install jupyter-databricks-kernel
```

In that environment, follow the
[Serverless SSH setup](./examples/README.md#set-up-serverless-ssh-once) if you
choose Serverless SSH. For Classic, run:

```bash
python -m jupyter_databricks_kernel.install
```

The interpreter running the installer is the interpreter recorded to launch
the kernel. Your Jupyter CLI or editor may launch from another environment.
In the environment that launches Jupyter, run `jupyter kernelspec list` and
confirm that the expected kernel appears. For an editor, also confirm the
kernel appears in its picker.

Then choose one route. Neither route falls back to the other.

- **Serverless SSH (opt-in).** Install the Databricks CLI v1.30.0 and sign in
  with `databricks auth login --host https://your-workspace-url --profile NAME`.
  Then run

  ```bash
  uv run python -m jupyter_databricks_kernel.install \
    --serverless-ssh --profile NAME
  ```

  Confirm the workspace and user it shows before you answer `y`, then select
  **Databricks Serverless SSH**. Costs and limits are in
  [Serverless SSH kernel](#13-serverless-ssh-kernel); a notebook you can run
  from the standard Jupyter CLI is in
  [examples/README.md#local-first](./examples/README.md#local-first). Version
  1.6.0 shows a bounded pandas table as HTML with a `text/plain` fallback
  ([#575][pandas-table-output]). Rich output from real Spark results and images
  is not verified, and the example does not check saved rich output.

- **Classic.** Follow the steps below. The default
  `uv run python -m jupyter_databricks_kernel.install` installs only the
  Classic **Databricks** kernel.

1. Install the Classic kernel:

   ```bash
   uv run python -m jupyter_databricks_kernel.install
   ```

   Install options:

| Option          | Description                                              |
| --------------- | -------------------------------------------------------- |
| (default)       | Install to current venv (`sys.prefix`)                   |
| `--user`        | Install to user site (`~/.local/share/jupyter/kernels/`) |
| `--prefix PATH` | Install to custom path                                   |

   With a custom prefix, include `PATH/share/jupyter` in `JUPYTER_PATH` for
   the Jupyter launcher if it is outside the launcher's search path. Keep the
   existing entries. Run `jupyter --paths` and `jupyter kernelspec list` in
   that launcher environment, then confirm the kernel in the editor if used.
   With v1.6.0, registration could write a kernelspec outside those search
   paths and then fail when the installer looked it up. Registration and
   discovery are separate checks.

2. Configure authentication and cluster:

   ```bash
   # Recommended: Use Databricks CLI to set up everything
   databricks auth login --configure-cluster
   ```

   This creates `~/.databrickscfg` with authentication credentials and
   cluster ID.

   Alternatively, use environment variables:

   ```bash
   # Override cluster ID (optional, takes priority over ~/.databrickscfg)
   export DATABRICKS_CLUSTER_ID=your-cluster-id

   # Authentication (if not using ~/.databrickscfg)
   export DATABRICKS_HOST=https://your-workspace.cloud.databricks.com
   export DATABRICKS_TOKEN=your-personal-access-token

   # Service Principal authentication (alternative to PAT)
   export DATABRICKS_CLIENT_ID=your-client-id
   export DATABRICKS_CLIENT_SECRET=your-client-secret

   # Use specific profile from ~/.databrickscfg (optional)
   export DATABRICKS_CONFIG_PROFILE=your-profile-name
   ```

   For authentication options, see [Databricks SDK Authentication][sdk-auth].

3. Open a notebook and select "Databricks" kernel:

   **VS Code:**

   1. Install the [Jupyter extension][vscode-jupyter]
   2. Open a `.ipynb` file
   3. Click "Select Kernel" and choose "Databricks"

   **JupyterLab:**

   ```bash
   jupyter-lab
   ```

   Select "Databricks" from the kernel list.

4. Run a simple test:

   ```python
   spark.version
   ```

If the cluster is stopped, the first execution may take 5-6 minutes while
the cluster starts.

## 4. Examples

See [examples/](./examples/) for sample projects:

- [table-exporter](./examples/table-exporter/) — Skinny notebook wrapper with
  pure Python business logic for exporting an existing Databricks table.

## 5. Configuration

### 5.1. Cluster ID

Cluster ID is read from (in order of priority):

1. `DATABRICKS_CLUSTER_ID` environment variable
2. `~/.databrickscfg` (from active profile)
3. `.databricks/jupyter-databricks-kernel.json` project routing config

Active profile is determined by `DATABRICKS_CONFIG_PROFILE` environment
variable, or `DEFAULT` if not set.

Example `~/.databrickscfg`:

```ini
[DEFAULT]
host = https://your-workspace.cloud.databricks.com
token = dapi...
cluster_id = 0123-456789-abcdef12
```

### 5.2. Sync settings

You can configure file synchronization in `pyproject.toml`:

```toml
[tool.jupyter-databricks-kernel.sync]
enabled = true
source = "."
exclude = ["*.log", "data/"]
max_size_mb = 100.0
max_file_size_mb = 10.0
compression_level = 1
use_gitignore = true
```

| Option                       | Description                              | Default       |
| ---------------------------- | ---------------------------------------- | ------------- |
| `sync.enabled`               | Enable file synchronization              | `true`        |
| `sync.source`                | Source directory to sync                 | `"."`         |
| `sync.exclude`               | Additional exclude patterns              | `[]`          |
| `sync.max_size_mb`           | Maximum total project size in MB         | No limit      |
| `sync.max_file_size_mb`      | Maximum individual file size in MB       | No limit      |
| `sync.use_gitignore`         | Respect .gitignore patterns              | `true`        |
| `sync.workspace_extract_dir` | Custom driver-local extraction directory | `null` (auto) |

The extraction directory can also be set via the
`JUPYTER_DATABRICKS_KERNEL_EXTRACT_DIR` environment variable, which takes
priority over `pyproject.toml`.

Extraction runs on the cluster driver under `/tmp` by default. Legacy
Databricks Workspace mount paths such as `/Workspace/...` are not used as a
fallback and are rejected when configured explicitly.

The driver's `/tmp` can be shared with other local users. Before deleting or
writing, the kernel checks the extraction directory and its direct parent on
the driver. Later setup steps recheck the extraction directory before writing
to it; they do not recheck its parent. The sync fails with an error and deletes
nothing if the initial check finds:

- the extraction directory is a symlink, is not a directory, or is owned by a
  different user,
- the extraction directory has no `.jupyter_databricks_kernel` marker file.
  The kernel creates that file right after it creates the directory, and only a
  directory that holds it is ever deleted and recreated, or
- its direct parent directory is a symlink, is owned by a user other than you
  or root, or is writable by group or others. A root-owned sticky directory
  such as `/tmp` is accepted.

A missing parent is created with mode `0700`, and the extraction directory is
created with mode `0700`, marked and checked again. Only the extraction
directory and its direct parent are checked, not higher ancestors. The checks
compare user IDs on the driver, so they cannot tell users apart where every
process runs as `root`. If a refusal names a leftover path owned by another
user ID, set a different `sync.workspace_extract_dir`: a non-root user cannot
remove another user's entry under a sticky directory such as `/tmp`.

A configured `sync.workspace_extract_dir` must be an absolute path without
`..` components or control characters, and at least two levels deep: `/`,
`/tmp`, `/usr` and `/home` are refused. It is deleted and recreated on every
sync, so give it a dedicated directory. A directory the kernel did not create,
such as `/home/<user>`, is refused for lack of the marker and nothing is
deleted. If the refusal names a directory left by an earlier kernel version
(it has no marker), remove or rename it yourself, or choose a new directory.

By default, files are extracted to
`/tmp/jupyter_databricks_kernel-<uid>/<project>-<hash>/` on the cluster driver
node, where `<uid>` is the user ID of the driver process, `<project>` is
derived from the local project root directory name and `<hash>` is derived from
the project root path. The driver UID selects a separate parent path.
Extraction setup stops if the direct parent fails the ownership or permission
checks. The path works for user accounts and service principals and avoids
collisions between different projects with the same directory name.
Kernels running as the same user against the same project root share this
extraction directory. The marker identifies a kernel-created directory, not a
particular kernel session, so run those kernels sequentially when they sync.

Set `sync.compression_level` to choose the ZIP compression level from 0 (fast)
through 9 (small). If unset, Python's `zipfile` default is used.

[sdk-auth]: https://docs.databricks.com/en/dev-tools/sdk-python.html#authentication
[vscode-jupyter]: https://marketplace.visualstudio.com/items?itemName=ms-toolsai.jupyter
[serverless-port-forwarding]: https://docs.databricks.com/aws/en/admin/workspace-settings/port-forwarding-serverless
[pandas-table-output]: https://github.com/i9wa4/jupyter-databricks-kernel/issues/575

## 6. CLI execution

You can execute notebooks from the command line using `jupyter execute`:

```bash
jupyter execute notebook.ipynb --kernel_name=databricks --inplace
```

To save the output to a different file:

```bash
jupyter execute notebook.ipynb --kernel_name=databricks --output=output.ipynb
```

### 6.1. Options

| Option              | Description                                       |
| ------------------- | ------------------------------------------------- |
| `--kernel_name`     | Kernel name (use `databricks`)                    |
| `--output`          | Output file name                                  |
| `--inplace`         | Overwrite input file with results                 |
| `--timeout`         | Cell execution timeout in seconds                 |
| `--startup_timeout` | Kernel startup timeout in seconds (default: 60)   |
| `--allow-errors`    | Continue execution even if a cell raises an error |

### 6.2. Notes

If the cluster is stopped, kernel startup may take 5-6 minutes. Increase
`--startup_timeout` to avoid timeout errors:

```bash
jupyter execute notebook.ipynb --kernel_name=databricks --startup_timeout=600
```

### 6.3. Runner CLI (`databricks-run`)

Execute scripts and notebooks directly without launching Jupyter:

```bash
uv run databricks-run path/to/script.py
uv run databricks-run path/to/notebook.db.py
uv run databricks-run path/to/notebook.ipynb
```

The unified `databricks-run` command dispatches by file extension. Use
`--format` to override detection:

```bash
uv run databricks-run --format db-py path/to/notebook.py
```

The previous entry points remain available as compatibility aliases:

```bash
uv run run path/to/script.py
uv run run-py path/to/script.py
uv run run-db-py path/to/notebook.py
uv run run-ipynb path/to/notebook.ipynb
```

Output is written to `.cache/outputs/<stem>.<YYYYMMDDTHHMMSS>.output.md`
relative to the current working directory. Use `--output-dir` to override the
directory. The `--serverless` flag is recognized but currently fails fast
because the implemented runner backend uses the Databricks Command Execution API
on classic all-purpose clusters. See
[serverless execution backend investigation](./docs/serverless-execution-backend.md)
for the required separate backend design.

#### 6.3.1. Behavior notes

| Behavior                      | Details                                                               |
| ----------------------------- | --------------------------------------------------------------------- |
| Default output dir            | `.cache/outputs/` (override with `--output-dir DIR`)                  |
| Output filename               | `<stem>.<YYYYMMDDTHHMMSS>.output.md` — timestamped, never overwritten |
| Default timeout               | 10 minutes per command/cell                                           |
| Timeout handling              | Cluster command is cancelled; error written to output file            |
| Exit code                     | Exits with code 1 on error or timeout; code 0 on success              |
| `run-ipynb --inplace`         | Writes cell outputs back into the notebook; backup at `<path>.bak`    |
| `databricks-run --serverless` | Recognized, but exits with an unsupported-backend error               |

## 7. Papermill integration

[papermill](https://papermill.readthedocs.io/) supports parameter injection for
notebook pipelines. Use it with this kernel for parameterized remote execution
on Databricks clusters.

Install papermill:

```bash
uv add papermill
```

Run a notebook with parameter injection:

```bash
papermill input.ipynb output.ipynb --kernel databricks \
  -p param1 value1 -p param2 value2
```

Do NOT use the `--inplace` flag with papermill. Papermill is designed to
produce a new output notebook with injected parameters and captured cell
outputs; `--inplace` overwrites the source notebook and defeats this purpose.

If the cluster is stopped, increase the startup timeout:

```bash
papermill input.ipynb output.ipynb --kernel databricks \
  --start_timeout 600 -p param1 value1
```

## 8. MCP server usage pattern

`jupyter-databricks-kernel` can be used by an external MCP (Model Context
Protocol) server as its Databricks execution dependency. This repository does
not ship an MCP server, Databricks App, HTTP adapter, or MCP tool definition.

### 8.1. External server responsibilities

A companion MCP server can be deployed once per Databricks workspace. That
server owns:

- Workspace authentication and Service Principal credentials
- MCP transport and tool definitions
- HTTP routing, if the server exposes an HTTP adapter
- Session storage and timeout policy
- Any output file persistence outside the command result returned by this
  package

The server can import `DatabricksExecutor` from this package to run code on a
configured all-purpose cluster. It should keep one executor per active client
session when isolated command contexts are required.

### 8.2. Project routing

If a companion server supports multiple workspaces, keep workspace routing in
the companion server configuration. This package can also read a project-local
`.databricks/jupyter-databricks-kernel.json` file as local routing metadata for
`mcp_profile` and `cluster_id`.

The `.databricks/` directory is also used by the Databricks CLI for local sync
snapshots, bundle state, variable overrides, and generated artifacts. Keep this
package-owned file limited to the top-level routing shape below, do not store
companion-server state under CLI-managed subdirectories such as
`.databricks/bundle/`, and do not rely on `.databricks/` for files that must be
synchronized to the cluster. This package's file synchronization excludes
`.databricks/` to match Databricks CLI behavior.

Generic `.databricks/config.json` is not read. The package-owned filename avoids
treating generic `config.json` as this package's claim inside the Databricks CLI
local namespace.

Databricks CLI authentication remains in the normal Databricks configuration
locations, such as `~/.databrickscfg` or the CLI token cache, not in this
project routing file.

Example external routing file at `.databricks/jupyter-databricks-kernel.json`:

```json
{
  "mcp_profile": "databricks-prod",
  "cluster_id": "0123-456789-abcdef12"
}
```

Only two routing fields are read:

| Field         | Effect                                                                                                                                            |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cluster_id`  | Sets `Config.cluster_id`; the Jupyter kernel, runner CLI, or companion server uses it as the target all-purpose cluster for `DatabricksExecutor`. |
| `mcp_profile` | Sets `Config.mcp_profile`; the AI agent or companion adapter can use it to select the named MCP server/workspace profile.                         |

Configuration precedence is field-by-field:

1. Environment variables: `DATABRICKS_CLUSTER_ID` and
   `DATABRICKS_MCP_PROFILE`
2. `~/.databrickscfg` from the active Databricks profile
3. `.databricks/jupyter-databricks-kernel.json`

If the JSON above is present and no higher-priority value is set,
`Config.load()` selects cluster `0123-456789-abcdef12` and profile
`databricks-prod`. The runner commands and Jupyter kernel execute on that
cluster, and an MCP-aware agent can call the companion server identified by
`databricks-prod`.

If the JSON is absent, the same fields fall back to environment variables and
then `~/.databrickscfg`. If no source provides `cluster_id`, execution cannot
choose a Databricks cluster until `cluster_id` is configured. If
`DATABRICKS_CLUSTER_ID=dev-cluster` is set while the JSON contains
`0123-456789-abcdef12`, the environment value wins and `dev-cluster` is used.

This routing file does not configure authentication, store tokens, set
`workspace_url`, create an MCP server, configure the Databricks CLI, configure
Asset Bundles, or add files to cluster sync. Authentication remains in the
normal Databricks SDK locations, such as environment variables,
`~/.databrickscfg`, or the CLI token cache. Bundle state remains under
CLI-managed paths such as `.databricks/bundle/`, and this package excludes
`.databricks/` from synchronization.

In this pattern, `mcp_profile` maps to a named companion server entry in the AI
agent's global config. This makes a project directory self-routing for the
intended MCP/Jupyter workflow: switching projects can switch the companion MCP
profile and cluster without changing local credentials or editing notebook code.
Avoid duplicating workspace identity in both `mcp_profile` and `workspace_url`;
choose one source of truth in the companion server.

### 8.3. Execution flow

1. The AI agent reads project routing from
   `.databricks/jupyter-databricks-kernel.json`.
2. The AI agent calls the companion MCP server identified by `mcp_profile`.
3. The companion server maps the request to a Databricks cluster.
4. The companion server calls `DatabricksExecutor` from this package.
5. `DatabricksExecutor` executes code through the Databricks Command Execution
   API and returns the result.
6. The companion server or AI agent decides whether and where to persist the
   returned output.

## 9. Known limitations

- Serverless compute is not supported by the Classic Command Execution backend
  (Command Execution API limitation). That backend serves the `databricks`
  kernel and the `databricks-run` runner, so `databricks-run --serverless` still
  fails fast. The opt-in [Serverless SSH kernel](#13-serverless-ssh-kernel) is a
  separate kernelspec and does not change the runner. See the
  [serverless execution backend investigation](./docs/serverless-execution-backend.md)
  for the current recommendation and possible complementary backend paths.
- `input()` and interactive prompts do not work
- Interactive widgets (ipywidgets) are not supported

## 10. Troubleshooting

### 10.1. Kernel feels slow

File sync may be uploading unnecessary files. Check your sync settings:

1. Ensure `.gitignore` includes large/unnecessary files:

   ```text
   .venv/
   __pycache__/
   *.pyc
   data/
   *.parquet
   node_modules/
   ```

2. Add exclude patterns in `pyproject.toml`:

   ```toml
   [tool.jupyter-databricks-kernel.sync]
   exclude = ["data/", "models/", "*.csv"]
   ```

3. Set size limits to catch unexpected large files:

   ```toml
   [tool.jupyter-databricks-kernel.sync]
   max_size_mb = 50.0
   max_file_size_mb = 10.0
   ```

4. Disable sync entirely if not needed:

   ```toml
   [tool.jupyter-databricks-kernel.sync]
   enabled = false
   ```

## 11. Development

See [Contributing](CONTRIBUTING.md) and [Releasing](RELEASING.md).

## 12. License

Apache License 2.0

## 13. Serverless SSH kernel

Use Databricks CLI v1.30.0 and an existing workspace OAuth profile in a
workspace that supports
[Serverless SSH](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel).
From your local Jupyter environment, run:

```bash
python -m jupyter_databricks_kernel.install --serverless-ssh --profile NAME
```

Confirm the workspace and user in the terminal, then select **Databricks
Serverless SSH** in Jupyter. The installer saves the profile, workspace and
principal in an owner-only local preference. The kernel uses that binding
and checks it again when it opens an SSH connection. If your CLI login is
missing or expired, sign in from your terminal and rerun setup.

```bash
databricks auth login --host https://your-workspace-url --profile NAME
```

Selected local setup messages:

| Message                                                            | What to do                                                                                                 |
| ------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------- |
| Install Databricks CLI v1.30.0 and rerun Serverless SSH setup      | Make Databricks CLI v1.30.0 available on `PATH`, then rerun the install command.                           |
| Run `databricks auth login ...` in your terminal, then rerun setup | Run the printed command, then rerun the install command.                                                   |
| Use an existing direct workspace CLI OAuth profile                 | Use a named profile for a direct workspace: OAuth user sign-in and an HTTPS workspace host.                |
| Run the install command in a terminal to confirm this profile      | Rerun it in an interactive terminal and answer `y` only after the workspace and user it shows are correct. |
| Run the install command to configure the Serverless SSH kernel     | The saved binding is missing or invalid; rerun setup.                                                      |

The kernel can report `Serverless SSH failed before cell dispatch` when a
failure prevents the cell from being sent. The SSH CLI's stderr is suppressed,
so this message may omit the provider's reason. If the tunnel cannot open, ask
whether account and workspace policy allow port forwarding. To use Classic
instead, select the **Databricks** kernel yourself; the kernel never falls back
to Classic.

If the cell may have been sent and no definitive reply arrived, the kernel can
report `Cell outcome is UNKNOWN after dispatch; restart the kernel`. It never
replays the cell. Check its effects before retrying and restart the
interactive kernel to get a new worker.

Open the notebook from a project directory approved for transfer. The first
code cell opens the connection and may take a few minutes. Each subsequent
cell uses the same Python worker and Spark session. The kernel copies selected
project files with their relative paths and verifies the remote snapshot
before each cell. Python modules keep their state until reloaded. The
**Databricks** kernelspec continues to use Classic Command Execution.

Each kernel uses its own named Serverless SSH session. Its first cell can start
one bootstrap job and incur compute charges. The CLI may retain workspace files
and key metadata for each name. Shutdown closes this kernel's connection
and leaves server idle termination to the CLI. The kernel requests a
one-hour server lifetime and a 30-second shutdown delay after the last
client disconnects.

This release supports one ordinary notebook shell and one cell at a time.
Plain Python cells return text, Python errors and printed output. Very large
output, result representations and tracebacks are truncated. Interactive input
and IPython magics are outside this release's scope.
If a cell is interrupted after possible dispatch, its outcome is unknown.
Restart the kernel to create a new worker. Cells are never replayed.
