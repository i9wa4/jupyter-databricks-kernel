---
type: decision
description: State and output boundaries for Jupyter clients and evidence of cleanup.
sources:
  - id: protocol
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/pull/612
    "title": Local recovery and graceful worker teardown test
  - id: reload
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/pull/613
    "title": Local example in one kernel
  - id: output
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/issues/571
    "title": Jupyter output support and limits
  - id: owned
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/issues/568#issuecomment-8173258982
    "title": Scope of SSH lifecycle evidence
---

# Execution, output, and lifecycle

Cells in one kernel can reuse Python state. Separate executions can start
fresh workers. Editing a backing file does not replace the object already
imported into Python. Reload the module and re-import any names that need to
change.[^reload]

Use Jupyter's execution and display messages for output, errors and results.
Whether an output displays as rich HTML or graphics depends on the backend
and client. The output issue records the proven formats and remaining editor
checks.[^output]

After a disconnect following possible dispatch, the outcome is unknown.
Check for side effects before a manual retry. An explicit restart can
return the client to a fresh worker. A local synthetic regression checks
no replay and verifies that the restarted worker's directory disappears on
graceful shutdown.[^protocol]

Local worker shutdown is distinct from the SSH service's provider-side
terminal state and billable usage. Standard Jupyter SSH keeps its existing
execution behavior. A separately authorized smoke test can require a
supported run identity, exact ownership, an enforced usage limit and
same-resource terminal and usage readback before making a claim about
provider cleanup.[^owned]

Revisit this design when Databricks provides a supported ownership and
termination interface, or when direct workspace evidence exposes a recovery
or output behavior the local tests do not cover.

[^reload]: Installed-kernel interactive test of the shipped example.
[^output]: Table and image output tracking.
[^protocol]: Local synthetic recovery and teardown behavior.
[^owned]: Test admission and provider observability limits.
