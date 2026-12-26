# Examples

This directory contains sample projects using jupyter-databricks-kernel.

## 1. table-exporter

Basic project structure for exporting Databricks tables to DBFS or S3.

**Features:**

- Skinny notebook wrapper (3 cells)
- Pure Python business logic
- Code quality with Ruff/mypy
- Local development → Databricks Job execution

See: [table-exporter/README.md](./table-exporter/README.md)

## 2. Usage

1. Copy the sample:

   ```bash
   cp -r examples/table-exporter my-project
   cd my-project
   ```

2. Set parameters:

   ```bash
   export TABLE_NAME='`catalog`.schema.table'
   export OUTPUT_PATH='dbfs:/tmp/table-exporter/output'
   ```

3. Run:

   ```bash
   jupyter lab launcher.ipynb        # interactive (with widget UI)
   uv run databricks-run launcher.ipynb   # CLI (no kernel startup needed)
   ```

   `run-ipynb` remains available as a compatibility alias.

## 3. serverless-ssh-file-sync

[file-sync.ipynb](./serverless-ssh-file-sync/file-sync.ipynb) imports
two local modules after the kernel syncs them to Databricks serverless compute.
The second cell checks that the Python worker retained the imported value and
that Spark is available.

### 3.1. Run the notebook

1. Use Databricks CLI v1.30.0 and an existing named workspace OAuth
   user-to-machine (U2M) profile for a workspace that supports Serverless SSH.
   See [Serverless SSH kernel setup](../README.md#13-serverless-ssh-kernel).

2. In your local Jupyter Python environment, install the published kernel and
   confirm the workspace and user in the terminal. Replace `NAME` with your
   CLI profile name.

   ```bash
   python -m pip install 'jupyter-databricks-kernel==1.5.0'
   python -m jupyter_databricks_kernel.install --serverless-ssh --profile NAME
   ```

3. From the checkout root, copy the notebook and its `src/` tree into a fresh
   directory outside the checkout. Use a location with no ancestor
   `pyproject.toml` so the kernel uses the copied folder as the project root.
   The kernel looks for that file in parent directories.

   ```bash
   sample_dir=$(mktemp -d)
   cp examples/serverless-ssh-file-sync/file-sync.ipynb "$sample_dir/"
   cp -R examples/serverless-ssh-file-sync/src "$sample_dir/"
   printf '%s\n' "$sample_dir"
   ```

4. With the Jupyter extension installed in VS Code, use **File > Open Folder**
   to open the printed directory. Open `file-sync.ipynb`, select
   **Databricks Serverless SSH** in the kernel picker, and run the two cells
   in order. The first cell can
   take a few minutes while the server starts.

### 3.2. Expected output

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
