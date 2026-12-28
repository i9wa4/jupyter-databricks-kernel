# table-exporter

Example project demonstrating the Skinny Notebook Wrapper + Pure Python pattern
with `jupyter-databricks-kernel`. It exports an existing Databricks table to
DBFS or S3 without creating, replacing, or dropping the source table.

## 1. Project Structure

```text
table-exporter/
├── pyproject.toml       # Comment-only project root marker
├── development.ipynb    # Local Jupyter notebook
├── launcher.ipynb       # Databricks Jobs notebook
├── main.py              # Entry point
├── common/
│   ├── __init__.py
│   ├── params.py        # Parameter handling utilities
│   └── validator.py     # Validation utilities
└── processors/
    ├── __init__.py
    └── exporter.py      # Business logic (uses Spark)
```

## 2. Databricks Jobs notebook

`launcher.ipynb` has exactly 3 cells:

1. **Widget definitions** — `dbutils.widgets.text()` calls that declare each
   parameter with a default. Databricks Jobs override these via
   `base_parameters` at runtime. In the Databricks UI, you can fill in the
   widgets.
2. **Widget reads** — assigns Python variables from `dbutils.widgets.get()`.
3. **Execute** — calls `main.run(table_name=..., output_path=...,
   file_format=..., where_clause=...)`.

## 3. Development

Set up the [Databricks kernel](../../README.md#quick-start) and install
`nbclient` in the Python environment that runs `jupyter execute`. Choose
Serverless SSH when it can read your source table and write to your approved
destination. Use Classic if the table or destination requires features
unavailable on Serverless, such as legacy DBFS access. Select the kernel
explicitly for either route.

From the repository root, copy the example to a fresh directory with a sibling
for local results. Keep the included `pyproject.toml` so the kernel syncs only
the copied project.

```bash
scratch=$(mktemp -d) || exit 1
mkdir "$scratch/table-exporter" "$scratch/outputs" || exit 1
git archive HEAD examples/table-exporter |
  tar -x --strip-components=2 -C "$scratch/table-exporter" || exit 1
cd "$scratch/table-exporter" || exit 1
```

Open `development.ipynb` and set `table_name` and `output_path` in the first
code cell. Set `file_format` and fill in `where_clause` if you need a filter.
Use a supported `dbfs:/...` or `s3://...` destination you are authorized to
overwrite. Spark overwrites the remote destination. The executed notebook is
a separate local file and contains the cell outputs.

Open the same `development.ipynb` in JupyterLab or Jupyter Notebook and
select **Databricks Serverless SSH**. The command below selects that same
kernel. For Classic, pick **Databricks** in your editor or use `databricks`
as the kernel name in the command.

```bash
kernel=databricks-serverless-ssh
output=../outputs/executed
[ ! -e "$output.ipynb" ] && [ ! -L "$output.ipynb" ] || exit 1
jupyter execute development.ipynb \
  --kernel_name="$kernel" \
  --timeout=600 --startup_timeout=60 \
  --output="$output" || exit 1
test -f "$output.ipynb" || exit 1
```

<!-- rumdl-disable-next-line MD033 -->
<a name="migrate-existing-files-to-jupyter"></a>

### 3.1. Migrate existing files to Jupyter

- Use `jupyter execute` directly on a local `.ipynb`. Give each run a new
  output filename outside the synced project.
- For a plain `.py`, use a notebook cell to import the module and call its
  entry point with explicit inputs. If you need the script's `__main__`
  block, use `runpy.run_path("script.py", run_name="__main__")` in a cell
  and adapt any command-line arguments or working-directory assumptions.
- For a Databricks `.db.py`, convert the source to `.ipynb` and review the
  resulting cell boundaries, magics and Databricks-only APIs before running
  it. The Jobs notebook above uses widgets. The local development notebook
  passes parameters and the kernel's Spark session directly.
- To export a saved notebook as Markdown, install `nbconvert` and use
  `jupyter nbconvert --to markdown` on the executed file. Use the
  `jupyter execute` exit status and notebook outputs to check the run.
  This workflow has its own filenames, output format and failure behavior.

## 4. Running as a Databricks Job

Configure the notebook task to point at `launcher` with base parameters.
Each key maps to the widget name defined in cell 1:

```json
{
  "notebook_task": {
    "notebook_path": "/Workspace/project/launcher",
    "base_parameters": {
      "table_name": "`catalog`.schema.table",
      "output_path": "s3://bucket/path/",
      "file_format": "parquet",
      "where_clause": ""
    }
  }
}
```
