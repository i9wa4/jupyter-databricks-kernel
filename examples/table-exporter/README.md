# table-exporter

Example project demonstrating the Skinny Notebook Wrapper + Pure Python pattern
with `jupyter-databricks-kernel`. It exports an existing Databricks table to
DBFS or S3 without creating, replacing, or dropping the source table.

## 1. Project Structure

```text
table-exporter/
├── .ruff.toml           # Ruff configuration
├── pyproject.toml       # Project metadata and tool config
├── launcher.ipynb       # Skinny wrapper (3 cells only)
├── main.py              # Entry point
├── common/
│   ├── __init__.py
│   ├── params.py        # Parameter handling utilities
│   └── validator.py     # Validation utilities
└── processors/
    ├── __init__.py
    └── exporter.py      # Business logic (uses Spark)
```

## 2. How the Notebook Works

`launcher.ipynb` has exactly 3 cells:

1. **Widget definitions** — `dbutils.widgets.text()` calls that declare each
   parameter with a default. Databricks Jobs override these via
   `base_parameters` at runtime; locally you can fill them in the widget UI.
2. **Widget reads** — assigns Python variables from `dbutils.widgets.get()`.
3. **Execute** — calls `main.run(table_name=..., output_path=...,
   file_format=..., where_clause=...)`.

## 3. Development

```bash
# Interactive: launch Jupyter with Databricks kernel.
# Fill widget values in the UI.
jupyter lab launcher.ipynb

# CLI: run without starting Jupyter.
# Files sync automatically; output is written to .cache/outputs/.
uv run databricks-run launcher.ipynb
```

`run-ipynb` remains available as a compatibility alias.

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
