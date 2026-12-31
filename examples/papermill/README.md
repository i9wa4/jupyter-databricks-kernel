# Compare classifier thresholds with Papermill

Run the same notebook twice as you build a classifier's alert rule. The six
synthetic scores and labels stay fixed. Each run saves an executed notebook
with its input and metrics.

From the repository root, run `uv sync --locked --group dev` to install
Papermill and the local Python kernel. Use a fresh output directory for the
saved notebooks.

```sh
output_dir=$(mktemp -d)
uv run --locked --group dev python -m papermill \
  examples/papermill/classifier-local.ipynb \
  "$output_dir/threshold-050.ipynb" -r threshold 0.50
uv run --locked --group dev python -m papermill \
  examples/papermill/classifier-local.ipynb \
  "$output_dir/threshold-075.ipynb" -r threshold 0.75
```

Papermill passes each threshold as a string with `-r`. The notebook converts
it to a number and alerts on scores at or above the threshold. Omitting the
threshold keeps all six rows.

Open the two saved notebooks and check the final cell in each.

| Threshold | Alerts | Precision | Recall |
| --------- | ------ | --------- | ------ |
| `0.50`    | 5      | `3/5`     | `3/4`  |
| `0.75`    | 3      | `2/3`     | `2/4`  |

This example runs in the local Python kernel.
