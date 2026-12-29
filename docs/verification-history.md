---
type: reference
description: Evidence for actual Databricks workspace runs and local synthetic checks.
sources:
  - id: workspace
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/issues/581#issuecomment-8154725038
    "title": Published v1.7.2 workspace results
  - id: release
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/releases/tag/v1.8.0
    "title": v1.8.0 release and migration
  - id: guide
    resource: https://github.com/i9wa4/jupyter-databricks-kernel/pull/585
    "title": Local-first example workspace evidence
  - id: aws-ssh
    resource: https://docs.databricks.com/aws/en/dev-tools/ssh-tunnel
    "title": AWS Databricks SSH guide
---

# Verification history

Databricks documents SSH support and workspace prerequisites for AWS.[^aws-ssh]
The workspace receipts below establish the execution and exit observations
listed here. They do not establish a cloud label or broader cloud
compatibility where the receipt did not record it.

## 1. Databricks workspace

| Package | Kernel         | Evidence                                                                                                                                                                                                                                                                                                                            |
| ------- | -------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| v1.6.0  | Serverless SSH | With Databricks CLI v1.30.0, two fresh project copies ran from standard Jupyter with separate saved outputs. Editing the nested import from 42 to 43 changed the value in the later run. Both instances retained their own value across two cells. Spark returned five rows and sum 15.[^guide]                                     |
| v1.7.2  | Serverless SSH | On December 28, 2026, the published wheel ran two cells from standard Jupyter. The nested module returned 42, the worker retained it, and Spark returned five rows and sum 15. The notebook was unchanged, the result was saved separately, and local cleanup was observed. Provider termination was unverified.[^workspace]        |
| v1.7.2  | Classic        | On December 28, 2026, the same published wheel ran two cells with the same results on approved Classic compute. The source was unchanged and a separate result was saved. A matching destroy acknowledgement was observed for an owned execution context. Total context coverage and redirect behavior were unverified.[^workspace] |

## 2. Local and synthetic

The published v1.8.0 migration check uses standard Jupyter with a local
synthetic transport and Spark fixture. The same raw values in a synthetic
run verify the protocol and saved output. They do not add workspace or cloud
provider evidence.[^release] See the
[example commands and synthetic verification summary](../examples/README.md#local-first).

Current open checks include editor rendering in a workspace, real recovery
after an ambiguous outcome, provider termination and cost, and comparable
transfer or timing measurements. Revisit this page after a verified run of a
published wheel changes one of those claims.

[^aws-ssh]: Upstream AWS prerequisites.
[^guide]: Earlier editable-module iteration and guide criteria.
[^workspace]: Exact saved notebook and terminal evidence.
[^release]: Published iteration and synthetic migration boundary.
