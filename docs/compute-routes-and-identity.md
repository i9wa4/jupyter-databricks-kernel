---
type: decision
description: Why Serverless SSH is the first option and how Classic remains available.
sources:
  - id: default-guide
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/issues/580
    "title": Serverless-first workflow guidance
  - id: ssh
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/issues/388
    "title": Native Databricks SSH tunnel
  - id: kernel
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/blob/v1.8.0/src/jupyter_databricks_kernel/serverless_profile.py
    "title": Released Serverless profile binding
---

# Compute routes and identity

Both routes use standard Jupyter. Serverless SSH is the first route in the
guide where the workspace supports it. The default installer registers the
Classic kernel. The kernelspec explicitly selected in the editor or CLI
determines the route for that session.[^default-guide]

Serverless SSH uses the official SSH connection and a named workspace OAuth
profile. The kernel records the workspace and principal during setup and
rechecks them when it connects. The CLI profile projection is limited to the
settings needed for that route.[^ssh][^kernel]

Classic uses a selected all-purpose cluster and the Databricks Command
Execution API. Keep the profile in the launcher's environment and verify the
cluster before dispatch. See [routing](choose-a-workflow.md#5-classic-routing)
and the [historical backend investigation](serverless-execution-backend.md).

Revisit routing if the workspace access contract changes, there is comparable
verification of both routes, or a proposed default change can be evaluated
against the reported installation, execution and cleanup evidence.

[^default-guide]: Scope of the Serverless-first guide.
[^ssh]: Native SSH history.
[^kernel]: Released profile binding implementation.
