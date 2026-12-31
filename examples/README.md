# Examples

This directory contains sample projects using jupyter-databricks-kernel.

## 1. table-exporter

Use the [table-exporter example](./table-exporter/README.md) to export a
Databricks table from a local Jupyter notebook. It also includes a separate
notebook for Databricks Jobs.

## 2. serverless-ssh-file-sync

[file-sync.ipynb](./serverless-ssh-file-sync/file-sync.ipynb) imports
two local modules after the kernel syncs them to Databricks serverless compute.
The second cell checks that the Python worker retained the imported value and
that Spark is available.

### 2.1. Run the notebook

1. Follow the [SSH setup](../docs/choose-a-workflow.md#11-serverless-ssh)
   and confirm `databricks-serverless-ssh` is available.

2. From the checkout root, copy the notebook and its `src/` tree into a fresh
   directory outside the checkout. Use a location with no ancestor
   `pyproject.toml` so the kernel uses the copied folder as the project root.
   The kernel looks for that file in parent directories.

   ```bash
   sample_dir=$(mktemp -d)
   cp examples/serverless-ssh-file-sync/file-sync.ipynb "$sample_dir/"
   cp -R examples/serverless-ssh-file-sync/src "$sample_dir/"
   printf '%s\n' "$sample_dir"
   ```

3. With the Jupyter extension installed in VS Code, use **File > Open Folder**
   to open the printed directory. Open `file-sync.ipynb`, select
   **Databricks Serverless SSH** in the kernel picker, and run the two cells
   in order. The first cell can
   take a few minutes while the server starts.

### 2.2. Expected output

The following output was observed with the published 1.5.0 kernel over the
Jupyter protocol.

First cell

```text
imported_value=42
metrics_origin=src/candidate/metrics.py
values_origin=src/candidate/inputs/values.py
```

Second cell

```text
worker_reused=true
retained_value=42
spark_rows=5
spark_sum=15
```

<!-- rumdl-disable-next-line MD033 -->
<a name="local-first"></a>

## 3. local-first

[analysis.ipynb](./local-first/analysis.ipynb) is a notebook you edit locally
and run on Databricks Serverless. It imports one module from
`src/candidate/inputs/transform.py`, checks that the Python worker keeps that
value between cells, and runs a small Spark query. The data is synthetic.

See [Choose a notebook workflow for Databricks](../docs/choose-a-workflow.md).

<!-- rumdl-disable-next-line MD033 -->
<a name="set-up-serverless-ssh-once"></a>

### 3.1. Set up Serverless SSH once

Follow the [Serverless setup](../docs/choose-a-workflow.md#11-serverless-ssh)
and [kernel discovery](../docs/choose-a-workflow.md#13-find-your-kernel). Use
`databricks-serverless-ssh` for the commands below.

### 3.2. Run the notebook from the standard Jupyter CLI

Run these commands in a dedicated shell from the repository checkout root.

1. Create a clean project directory and a separate directory for results. The
   kernel looks for a `pyproject.toml` in the notebook's folder, then in each
   parent folder. The folder of the nearest one becomes the project root, and
   the kernel sends the files in it. A `pyproject.toml` in a parent folder
   would therefore also upload the parent's other files. The sample's own
   `pyproject.toml` holds only a comment. It makes the search stop in the
   project folder, so copy it beside the notebook and keep it there. The kernel
   then sends three files: the notebook, the module and this file. Keep the
   output directory beside the project, not inside it, so a result is never
   sent to the next run. Choose an existing writable temporary parent outside
   any project. The setup stops if the parent or any ancestor has a
   `pyproject.toml`, or if allocation or copying fails.

   ```bash
   tmp_parent=$(cd "${TMPDIR:-/tmp}" && pwd -P) || exit 1
   ancestor="$tmp_parent"
   while :; do
     if [ -e "$ancestor/pyproject.toml" ] ||
      [ -L "$ancestor/pyproject.toml" ]; then
       printf '%s\n' "Choose a temporary parent outside any Python project." >&2
       exit 1
     fi
     [ "$ancestor" = / ] && break
     ancestor=$(dirname "$ancestor") || exit 1
   done
   work=$(mktemp -d "$tmp_parent/jdk-local-first.XXXXXXXX") || exit 1
   mkdir "$work/project" "$work/outputs" || exit 1
   cp examples/local-first/analysis.ipynb "$work/project/" || exit 1
   cp examples/local-first/pyproject.toml "$work/project/" || exit 1
   cp -R examples/local-first/src "$work/project/" || exit 1
   cd "$work/project" || exit 1
   ```

2. Run it with an explicit kernel and a new output name. Install `nbclient` in
   the environment that provides `jupyter execute`.

   ```bash
   output=../outputs/executed
   [ ! -e "$output.ipynb" ] && [ ! -L "$output.ipynb" ] || exit 1
   jupyter execute analysis.ipynb \
     --kernel_name=databricks-serverless-ssh \
     --timeout=600 --startup_timeout=60 \
     --output="$output" || exit 1
   test -f "$output.ipynb" || exit 1
   ```

   A relative `--output` is resolved from the notebook's directory and gets the
   `.ipynb` suffix, so this writes `../outputs/executed.ipynb`. The first cell
   can take a few minutes. nbclient 0.10.4 sets no default time limit for a
   cell, and `--startup_timeout` limits only the start of the local Jupyter
   kernel. The kernel 1.6.0 source gives a cell 300 seconds after the kernel
   sends it, even if `--timeout` is larger or not set. Connecting (up to 360
   seconds) and file synchronization (up to 60 seconds) have separate limits.
   `--timeout` also counts connecting and synchronizing, so it can end the run
   first, even when it is larger than 300. These points are found in the kernel
   and nbclient source, not reproduced. If the 300-second limit or `--timeout`
   ends the run, the cell may already have been sent, so its outcome is
   unknown. The kernel never replays it.

3. Open the result only after the command exits 0 and the fresh file exists.
   Check stderr and choose an unused output name for each run.

### 3.3. Change the module and run again

```bash
printf 'VALUE = 43\n' > src/candidate/inputs/transform.py || exit 1
output=../outputs/executed-43
[ ! -e "$output.ipynb" ] && [ ! -L "$output.ipynb" ] || exit 1
jupyter execute analysis.ipynb \
  --kernel_name=databricks-serverless-ssh \
  --timeout=600 --startup_timeout=60 \
  --output="$output" || exit 1
test -f "$output.ipynb" || exit 1
```

Each `jupyter execute` call starts a new Python worker, so the second run sees
the edited file. After both runs exit with 0, open `executed.ipynb` and
`executed-43.ipynb` and compare them: the first shows `imported_value=42` and
`retained_value=42`, the second shows `43` for both, and both show
`spark_rows=5` and `spark_sum=15`.

### 3.4. When a run fails

Run without `--allow-errors` when you are checking for a failure. Three cases
differ:

- **A Python error in a cell** comes back from the worker as a definite
  result. The run exits non-zero. The failing cell or earlier cells may have
  had effects before the error. Check those effects before fixing the source
  and retrying with a new output name.
- **A failure before a cell is sent**, such as a synchronization failure, does
  not run that cell. The run exits non-zero. The kernel synchronizes before
  every cell, so earlier cells may already have run, and a new run starts again
  from the first cell. After fixing the cause, retry only if the earlier cells
  are safe to repeat.
- **An unknown outcome** means a cell may have been sent and no definite reply
  came back, for example when the connection drops, a cell runs longer than its
  limit, or `--timeout` ends the run. The kernel never replays a cell. Check
  what the cell did before you retry on purpose, and restart an interactive
  kernel to get a new worker.

`jupyter execute` may not show why a run failed. The Serverless kernel reports
its own failures, such as a synchronization failure or an unknown outcome, with
a message but no traceback. For such an error nbclient 0.10.4 prints the cell
source, but neither the error name nor the message. A Python error raised by
your own code normally appears after the cell source. If none does, treat the
outcome as unknown, because the output does not say whether the cell was sent.
Check what that cell and the cells before it did before you run anything again.

Two ways can show the message if the failure happens again. Both run the
notebook again from the first cell:

- Add `--NbClientApp.log_level=DEBUG` to the command. The log then also holds
  the cell source and outputs. If cells must not run twice, add this option to
  the first run.
- Open the notebook interactively (see below).

The #584 test saw the message of a synchronization failure the first way, with
stand-ins only. The rest comes from reading the kernel 1.6.0 and nbclient 0.10.4
source, not from a run on a real workspace. How an editor shows the message has
not been checked.

A new `jupyter execute` call already starts fresh. With nbclient 0.10.4 and a
fresh destination, the Python-error and failed-synchronization cases (checked
separately in #581 against synthetic stand-ins) wrote no output file, and an
older file at the same path is not a result. The unknown-outcome case has not
been exercised.

### 3.5. Use the same notebook interactively

Open `analysis.ipynb` from the project folder of step 1 in Jupyter with the
**Databricks Serverless SSH** kernel and run the two cells in order; they share
one Python worker. Python keeps an imported module until you reload it, so
replacing the source file does not change a module that is already imported.
After you edit the module, a new cell can load the edit:

```python
import importlib
from candidate.inputs import transform

importlib.reload(transform)
print(transform.VALUE)
```

Read the value as `transform.VALUE`; a name you imported earlier with
`from candidate.inputs.transform import VALUE` keeps the old value until you
import it again. The second cell of the notebook compares its retained value
with the current one, so to run the notebook cells again after an edit, restart
the kernel and run both cells. Reload behavior was checked only in separate
local synthetic tests (#570), not through this notebook or on a real workspace.

### 3.6. Prompt for a coding agent

Run the agent on your local machine, not in a container. Databricks documents
that the SSH tunnel cannot be launched from another remote environment or a
Docker container
([docs](https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel)). The kernel
starts the same tunnel with `databricks ssh connect`, so the limit applies to
it. Running the kernel from a container has not been tested.

```text
Work in this project directory only. Edit src/candidate/inputs/transform.py
or analysis.ipynb. Do not change, move or delete pyproject.toml. Then run, from
the project directory:
jupyter execute analysis.ipynb \
  --kernel_name=databricks-serverless-ssh \
  --timeout=600 --startup_timeout=60 --output=../outputs/agent-run-1
For each later run, choose an unused output path such as agent-run-2 or agent-run-3.
Before running, confirm the selected .ipynb path does not exist. Never use
--allow-errors. Require exit 0 and the new .ipynb file at that path. Check stderr.
If a run times out, or fails and stderr
shows no Python error after the cell source, do not run it again: report the
outcome as unknown and check what the cells did.
Do not write results inside the project.
```

### 3.7. When to choose something else

See [alternatives](../docs/choose-a-workflow.md#4-compare-the-alternatives)
and [Classic routing](../docs/choose-a-workflow.md#5-classic-routing).
This example's workspace evidence is for Serverless SSH.

### 3.8. What has been checked

The notebook has been run twice on a real Serverless workspace, with the
published kernel 1.6.0 and Databricks CLI v1.30.0, each time through the
standard `jupyter execute` command from a clean project directory:

```bash
jupyter execute analysis.ipynb \
  --kernel_name=databricks-serverless-ssh \
  --output=../outputs/executed \
  --timeout=240 --startup_timeout=60
```

The first run used `VALUE = 42`. The second run used a new kernel, a fresh copy
of the project with the same notebook bytes and only the module changed to
`VALUE = 43`, and `--output=../outputs/executed-43`. Both runs exited normally
with 0 and wrote a new notebook, `executed.ipynb` and `executed-43.ipynb`. The
saved notebooks held the expected output of both cells in each run
(`imported_value=42` then `43`, `worker_reused=true`, `retained_value=42` then
`43`, and in both runs `spark_rows=5` and `spark_sum=15`), and the input files
were unchanged. The notebook code does not change `sys.path`. Its first cell
asserts that the worker interpreter equals `DATABRICKS_VIRTUAL_ENV` and that the
module is imported from `src/candidate/inputs/transform.py`; both assertions
held in both runs. What happened to the remote server and its jobs afterwards
was not measured. The project folders in those runs held no `pyproject.toml`. By
the source, the kernel then sent two files, not the three of the sample as it is
now.

Separately, two synthetic nbclient 0.10.4 runs used identical notebook bytes,
the same module path (`src/candidate/inputs/transform.py`) and the same kernel
name, with the module at `VALUE = 42` in the first run and `VALUE = 43` in the
second, saved between them in the same project. They ran against stand-ins for
the Databricks CLI, SSH worker and Spark with
`--timeout=25 --startup_timeout=15`: both exited 0, the input notebook was
unchanged, and the outputs were written outside the project. These runs were
made before the sample had its own `pyproject.toml`. A test in
`tests/test_examples_local_first.py` checks that the kernel takes the sample
folder as the project, below a parent folder that has its own `pyproject.toml`;
it runs no notebook.

For v1.7.0, verification so far covers local kernelspec discovery. The example
still needs a real v1.7.0 run with its `pyproject.toml`. End-to-end installation
as written, a real in-place edit and rerun, reload in the same running session,
remote shutdown and job cleanup, editor UI, saved rich output and the Classic
route remain unverified for this example.

## 4. Run the local-first example with either backend

Use an authorized, configured kernelspec with project sync. Each fresh Classic
Command Execution Python context must already expose a usable `spark`. The
notebook uses that session without creating one.

Create a fresh project per backend using
[§3.2 step 1](#32-run-the-notebook-from-the-standard-jupyter-cli). Change only
the notebook copy source to
[examples/local-first-portable/analysis.ipynb](local-first-portable/analysis.ipynb).
Use the original `pyproject.toml` and `src/` from `examples/local-first` and
keep the output directory beside the copied project.

From the copied project, select one kernel:

```bash
kernel=databricks-serverless-ssh
# For a Classic project, set kernel=databricks instead.
output=../outputs/executed
[ ! -e "$output.ipynb" ] && [ ! -L "$output.ipynb" ] || exit 1
jupyter execute analysis.ipynb \
  --kernel_name="$kernel" --timeout=600 --startup_timeout=60 \
  --output="$output" || exit 1
test -f "$output.ipynb" || exit 1
```

Open `../outputs/executed.ipynb` and check `imported_value=42` and
`retained_value=42` before editing. Then change only the copied module and
save to a new file:

```bash
printf 'VALUE = 43\n' > src/candidate/inputs/transform.py || exit 1
output=../outputs/executed-43
[ ! -e "$output.ipynb" ] && [ ! -L "$output.ipynb" ] || exit 1
jupyter execute analysis.ipynb \
  --kernel_name="$kernel" --timeout=600 --startup_timeout=60 \
  --output="$output" || exit 1
test -f "$output.ipynb" || exit 1
```

Open `../outputs/executed-43.ipynb` and check both values are 43. Both
outputs should show `values_origin=src/candidate/inputs/transform.py`,
`worker_reused=true`, `spark_rows=5`, and `spark_sum=15`. The notebook
checks the process ID and resolved Python executable internally across the
two cells of each invocation.

The [verification history](../docs/verification-history.md) records the
historical v1.7.2 workspace runs and separate local synthetic evidence.
This portable example still needs its own workspace verification.

## 5. papermill

Use the [Papermill classifier example](./papermill/README.md) to compare
thresholds on fixed inputs and save the executed notebooks locally.
