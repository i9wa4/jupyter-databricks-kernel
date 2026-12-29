---
okf_version: "0.3"
description: Standard Jupyter usage, design decisions, and verification for running local notebooks on Databricks.
license: Apache-2.0
---

# Jupyter Databricks Kernel documentation

Start with [Choose a notebook workflow](choose-a-workflow.md) to install a
kernel, select a compute route, run a notebook, and inspect the result.

- [Local projects and file sync](local-projects-and-sync.md) explains how the
  kernel chooses and synchronizes files.
- [Compute routes and identity](compute-routes-and-identity.md) compares
  Serverless SSH and Classic and records their authentication constraints.
- [Execution, output, and lifecycle](execution-output-and-lifecycle.md) explains
  retained state, errors, restart, and cleanup evidence.
- [Verification history](verification-history.md) distinguishes recorded
  Databricks workspace runs from local synthetic checks.
- [Serverless backend investigation](serverless-execution-backend.md) records
  the earlier exploration.
- [SSH file sync proof of concept](serverless-ssh-file-sync-poc.md) and
  [sync benchmark](sync-benchmark.md) retain the experimental evidence.
