# Serverless SSH file-sync PoC

Status: design and acceptance criteria for
[issue #388](https://github.com/i9wa4/jupyter-databricks-kernel/issues/388).
No serverless backend or live result is claimed. The CLI behavior cited below
was read from the v1.28.0 source tag, matching the locally observed CLI
version on 2026-12-02; it has not been verified against a workspace.
[Issue #374](https://github.com/i9wa4/jupyter-databricks-kernel/issues/374)
explores a different transport: a remote `ipykernel` with five forwarded
Jupyter channels. Its Phase 0 is transport-first; #388 is sync-first.
This document specifies file-sync acceptance and does not change #374's
transport spike sequence.

## 1. Proposed boundary

Keep the frontend and Jupyter kernel adapter local. For one notebook session,
use one Databricks CLI SSH connection to a persistent Python process on
serverless compute. Before each cell, sync selected local project files into a
dedicated Workspace Files directory, wait for completion and remote readback,
then send the cell to that process. Start remote Python with its working
directory and project import root set to the canonical remote Workspace path;
check both before dispatch and check imported project modules' origins. Use
the same ordinary user identity for SSH and Workspace writes; this design
does not require a service principal.

```mermaid
flowchart LR
    Frontend["Jupyter frontend"] -->|Jupyter messages| Kernel["Local kernel adapter"]
    Project["Selected local files"] -->|before each cell| Sync["Owned-path sync"]
    Kernel -->|request sync and wait| Sync
    Sync -->|write and verify| Workspace["Dedicated Workspace Files directory"]
    Kernel -->|execute after sync| SSH["One CLI SSH stream"]
    SSH --> Python["Persistent serverless Python"]
    Workspace -->|open / import| Python
```

The Databricks CLI v1.28.0 `sync` command uses the Workspace Files API to
write files; it does not go through the SSH connection. A CLI `sync` run
therefore does not exercise SSH execution, and its results say nothing about
running cells over SSH. This PoC covers file visibility only; SSH execution
is covered by the later acceptance tests.

A CLI `sync` run can test transport behavior but is not sufficient as a safe
production mirror. The v1.28.0 CLI
[diff](https://github.com/databricks/cli/blob/v1.28.0/libs/sync/diff.go),
[sync](https://github.com/databricks/cli/blob/v1.28.0/libs/sync/sync.go),
and
[watchdog](https://github.com/databricks/cli/blob/v1.28.0/libs/sync/watchdog.go)
source uses a local snapshot: removing or excluding a tracked file can schedule
remote deletion; `--full` discards the prior snapshot and can leave stale remote
files; and a same-size change with unchanged mtime can be missed. These are
source-level predictions, not observed serverless results.

## 2. Live-run gate

A live PoC needs separate approval of a nonproduction workspace host and CLI
profile authenticated as an ordinary user, effective SSH and Workspace
identities, a unique connection name, and a dedicated canonical Workspace API
destination `/Users/<user>/...` (visible to remote Python as
`/Workspace/Users/<user>/...`). It also needs one session of at most 30 minutes
and a numeric money or DBU cap supplied by Daiki. Check that the user can use
serverless Jobs, manage the needed secret scope, write to their Workspace home,
and use serverless port forwarding. Stop if SSH and Workspace resolve to
different users or destinations. Do not log credentials or tokens.

The [CLI SSH source](https://github.com/databricks/cli/blob/v1.28.0/experimental/ssh/internal/client/client.go) <!-- rumdl-disable-line MD013 -->
can create or reuse a user-named secret scope and keys, local key and known-host
files, versioned Workspace binaries, a per-session bootstrap notebook and
metadata, and a serverless Jobs run. Inventory these paths and permissions
before connecting. Use a fresh connection name and explicit `--server-timeout`
and `--shutdown-delay` within the approved window; an existing named server may
retain its earlier timeout. Record the run ID. Afterward, cancel the owned run
and verify termination. Remove only newly created, exclusively owned artifacts.
Retain any pre-existing or shared scope, binary, or file. Before approval,
estimate the selected serverless workload's maximum usage over the window
using the target workspace's applicable rate or DBU policy. Do not start
if a conservative projection for the approved window exceeds the cap or cannot
be made. During the run,
record elapsed time and available usage; stop new work and cancel the owned
run when the projected cap is reached, the approved time expires, or usage
cannot be observed well enough to enforce the agreed rule. Verify terminal
state and report any lagging final bill separately. A timeout ends compute
but does not prove artifact cleanup or cap billed usage.

## 3. File-sync fixture and observations

Use a disposable local project outside this repository. Apply the existing
kernel's `.gitignore`, exclude, and size selection rules; always exclude
`.databricks/` and generated caches. Seed `sentinel.keep` inside the dedicated
remote destination but outside sync ownership. Its exact bytes must remain
unchanged. Fixture values below denote exact UTF-8 bytes, including the final
LF: `A0 = b"VALUE = 'A0'\n"`, `A1 = b"VALUE = 'A1'\n"`,
`A2 = b"VALUE = 'A2'\n"`, `C0 = b"FLAG = 'C0'\n"`,
`B0 = b"note=B0\n"`, `T = b"stale=T\n"`, and `S = b"sentinel:S\n"`.
`A0`, `A1`, and `A2` are distinct, equal-length importable Python source.

Before upload, freeze the selected source into a stable snapshot and record
relative paths, sizes, bytes/hashes, and a snapshot ID. Reject credential
files and any unreviewed candidate that appears to contain credentials. Reject
symlinks for this fixture, paths escaping the source root after resolution,
`..` segments, duplicate or case-colliding destination paths, and any mapping
to the reserved sentinel. Canonicalize the Workspace API root and every
destination path; assert that each remains inside the dedicated root, maps to
the expected `/Workspace/Users/<user>/...` remote path, and does not already
overlap an unowned remote object. Confirm that the initial destination
contains only the sentinel before the first sync. Stop before upload on any
mismatch.

After each completed sync, verify the exact remote inventory and use `open()`
in the next cell to check bytes and required absence:

| Step | Local change                                    | Required remote state                                           |
| ---- | ----------------------------------------------- | --------------------------------------------------------------- |
| 1    | `a.py=A0`, `b.txt=B0`                           | `a.py=A0`, `b.txt=B0`, `sentinel.keep=S`                        |
| 2    | Add `c.py=C0`; change `a.py=A1`                 | `a.py=A1`, `b.txt=B0`, `c.py=C0`, `sentinel.keep=S`             |
| 3    | Rename `c.py` to `d.py`; remove `b.txt`         | `a.py=A1`, `d.py=C0`, `sentinel.keep=S`; `b.txt`, `c.py` absent |
| 4    | Exclude previously owned `d.py`                 | `a.py=A1`, `sentinel.keep=S`; `d.py` absent                     |
| 5    | Change `a.py=A2` without changing size or mtime | `a.py=A2`, `sentinel.keep=S`                                    |
| 6    | Add and sync owned `stale.txt=T`                | `a.py=A2`, `stale.txt=T`, `sentinel.keep=S`                     |
| 7    | Remove local `stale.txt`, then run `--full`     | `a.py=A2`, `sentinel.keep=S`; `stale.txt` absent                |

A CLI-only miss at step 5 or 7 fails exact mirroring, not the SSH execution
hypothesis. Import or reload present modules separately to check code
execution. Judge removed paths by filesystem absence because `sys.modules` can
cache imports. Disable bytecode writes before the first fixture import, or
record `.pyc` behavior separately. Before apply, journal the snapshot ID,
last verified remote inventory, and intended writes/deletes. Record each
acknowledged operation as it completes. If sync fails, is interrupted, or
restarts, retain the journal and block the next cell. On retry, compare
the journal and remote inventory with the frozen snapshot, reconcile only
owned paths, and read back all expected bytes before clearing the block.
The journal records this PoC's attempted operations and aids recovery; it
does not prove ownership or authorize overwrite. A separate owned-path
manifest holds the last remotely verified hashes. Before any production
overwrite/delete, compare actual remote bytes against that manifest; stop on
drift or an unowned existing path. During recovery, accept only the last
verified or intended bytes for an owned path; otherwise require manual review.
Never infer success from a partial write or a local CLI snapshot alone.

## 4. Cell execution gate

For each cell, record the requested snapshot ID and start in `BLOCKED`.
Advance through `SYNCING` and `VERIFYING` only while the same canonical host,
profile, ordinary-user identity, root, and SSH session remain in force. Mark
`READY` only when no sync is active and remote inventory and hashes match that
snapshot, including the unchanged sentinel. Before dispatch, assert the
persistent Python process's resolved working directory and project import
root match the canonical remote path. A sync, identity, root, or tunnel failure
**before dispatch** returns a visible error and records zero remote command
submissions for that cell.

Dispatch once from `READY` and record the attempt. After dispatch, a lost
acknowledgment or tunnel makes execution outcome `UNKNOWN`: the command may
have run. Report that uncertainty, stop further cells, and never replay the
cell automatically. Resume only after the user explicitly chooses a fresh
session or resolves the outcome. A failed/partial-sync test must observe zero
submissions; a successful retry must observe one. A post-dispatch disconnect
test must observe `UNKNOWN` and no automatic second submission.

## 5. Backend acceptance after file visibility

Only after file visibility passes, observe these outcomes on the same
persistent Python process:

| Test         | Pass observation                                                                                               | Fail observation                                           |
| ------------ | -------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| State        | Cell 1 sets `x=41`; cell 2 returns `42` for `x+1` with the same process ID                                     | State missing or process changes between cells             |
| Project root | `cwd`, import root, `open("a.py")`, and a newly imported `a.__file__` resolve inside the canonical remote root | File or import resolves elsewhere                          |
| Outputs      | Distinct stdout, stderr, display, and exception cells produce the corresponding Jupyter output/error messages  | Missing, misrouted, or duplicate messages                  |
| Interrupt    | A running cell stops on interrupt and a later cell can execute                                                 | Cell continues or session cannot recover                   |
| Restart      | A new process ID starts, `x` is absent, and a new cell can import the synced fixture                           | Old state persists or import fails                         |
| Tunnel loss  | Before dispatch, zero submissions; after dispatch, `UNKNOWN` and no automatic replay                           | Cell silently retries or claims unobserved success/failure |

Record cell IDs, snapshot IDs, process IDs, command submissions, observed
messages, and terminal states. A lost remote process may report a dead kernel
rather than reconstructing state. Keep the classic Command Execution backend
as the default. A successful fixture does not establish production reliability
or compatibility with the five-port `ipykernel` design in #374.

For production, bind an owned-path/content-hash manifest to host, profile,
ordinary-user identity and canonical destination. Before overwrite or delete,
compare remote bytes with the last owned version and stop on drift or an unowned
path. Advance the manifest only after remote readback. Fixture cleanup is
limited to PoC-owned `a.py`, `b.txt`, `c.py`, `d.py`, `stale.txt`, and exact
fixture-created cache entries; verify the sentinel again and leave the
destination and its parent in place.

## 6. Local contract harness

`serverless_poc.py` is a transport-injected, local-only implementation of the
sync-before-dispatch gate. It freezes selected bytes using the existing file
selection and size rules, reconciles owned files, verifies inventory and byte
readback, and submits each cell once to an injected persistent Python session.
The session must expose its identity, session ID, working directory, and import
root. A sync or identity failure blocks dispatch; a lost response after dispatch
marks the session `UNKNOWN` and blocks later cells. Run its in-memory fixture
with `uv run pytest tests/test_serverless_poc.py`.

This harness has no Databricks Workspace Files or CLI SSH adapter and is not
selected by the Jupyter kernel. Its ownership manifest and retry journal are
in memory, so they do not survive a local process restart. The local tests do
not establish remote file visibility, SSH transport, outputs, interrupt,
restart, or live serverless behavior. Those remain subject to the live-run gate
and backend acceptance tests above.

An adapter must enforce relative-path mapping inside the dedicated Workspace
root and verify that uploaded `.py` files remain files rather than being
converted to notebooks. It must verify module origins inside the remote root.
The current credential scan catches only obvious candidates; it is not a
general secret detector. The fixture rejects symlinks anywhere in the source
tree, including excluded directories. It prevents overwriting a newly created
file that appears after the inventory check, but an owned overwrite or delete
can still race another writer between readback and mutation. A production
adapter needs conditional writes or a stricter ownership protocol.
