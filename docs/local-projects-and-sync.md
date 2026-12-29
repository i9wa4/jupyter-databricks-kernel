---
type: decision
description: Why the notebook remains local and which files the kernel copies.
sources:
  - id: sample
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/pull/606
    "title": Portable project roots and shared example tooling
  - id: sync
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/issues/570
    "title": Serverless transfers and reload
  - id: extraction
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/issues/428
    "title": Classic extraction safety
---

# Local projects and file sync

A notebook and its imported modules should move together when copied to a new
directory. The nearest `pyproject.toml` marks the project root. The
local-first sample includes a comment-only marker so a parent project does
not pick up the copied example's files.[^sample]

Serverless SSH selects file bytes before each cell. An unchanged snapshot can
use a digest-only request once the worker verifies its copy. The kernel sends
file contents again when the worker needs them.[^sync] Classic uses its own
file planning and a driver-local extraction directory. Its extraction checks
protect the kernel's dedicated paths. They do not isolate different kernels
running under the same driver identity.[^extraction]

Keep credentials and generated output outside the sync root. A saved notebook
can contain remote output, so store it with the same care as the data it holds.
See the [usage guide](choose-a-workflow.md#6-file-sync-configuration) for file
selection and the [benchmark](sync-benchmark.md) for the comparison method.

Revisit the sync design if multiple kernels share a mutable project, a case
shows stale source after verification, or comparable workspace measurements
show that transfer, hashing or extraction dominates the time per cell.

[^sample]: Portable example root.
[^sync]: Transfer and reload tracking.
[^extraction]: Classic extraction constraints.
