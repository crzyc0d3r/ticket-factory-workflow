# Ticket Factory Workflow

A small software-delivery line that turns a Markdown ticket into a tested,
merged change. Builders work in real isolated Git worktrees. An inspector
reruns acceptance tests in fresh processes, records the exact candidate
revision, and checks for product-file mutation. A protected-path gate and a
serial merge queue decide what can land. The queue tests the combined tree
before making its local merge commit.

The workpiece is a four-paper library with case-insensitive title/author
search and a count computed from filtered rows. The demonstration first
rejects a broken search, inspects its correction, merges it, then escalates a
passing change that touches a protected security policy.

## Run

Use Python 3.11 or later and Git 2.31 or later on PATH. No Python packages,
API keys, external model calls or network access are needed.

```powershell
python -B -m unittest -v test_factory workpiece_checks
python -B factory.py demo
python -B factory.py serve --port 8901
```

Open <http://127.0.0.1:8901/>. The HTML search form exercises the paper
workpiece; `/api/evidence` exposes the real subprocess outputs, candidate
revisions and supervisor history, and `/health` returns a health response.
Each command creates a fresh synthetic repository in the system temporary
directory. Fixture commits stay there. Nothing is pushed and no preexisting
repository is changed. The evidence gives the exact directory so you can
inspect the worktrees. Temporary directories are intentionally retained.

## How the pieces fit

```mermaid
flowchart LR
    T[Markdown ticket] --> S[Spec with named acceptance tests]
    S --> W[Builder Git worktree]
    W --> I[Fresh inspection subprocesses]
    I -->|FAIL| W
    I -->|PASS + exact revision| G[Protected path and diff gate]
    G -->|Escalate| H[Needs human]
    G --> Q[Exclusive serial merge queue]
    Q --> C[Test combined tree]
    C -->|Pass| M[Local merge commit]
    C -->|Fail or conflict| R[Rework; main unchanged]
    T & S & I & G & Q --> L[Supervisor JSON ledger]
```

## Code map

| File | Responsibility and connections |
| --- | --- |
| `factory.py` | `Factory` implements ticket intake, specs, real worktree stations, inspection evidence, gates and transactional merges. `make_demo` creates only synthetic fixtures; `serve` exposes their evidence and the workpiece through loopback HTTP. |
| `factory_config.json` | Trusted local commands, criterion-to-test mapping, default branch, protected paths and maximum changed lines. Read by the supervisor. |
| `workpiece.py` | Complete paper data, order-preserving search and filtered-count formatting; used by both fixture builders and the review form. |
| `workpiece_checks.py` | Independent acceptance checks for case handling, author matching, blank/missing queries and result counts; copied unchanged into fixture worktrees. The gate protects this file against builder edits. |
| `test_factory.py` | Real Git integration tests for failed/corrected inspection, stale revisions/specs, incomplete criteria, wrong stations, superseded verdicts, protected tests, branch races, merge conflicts, failed or mutating combined checks, queue exclusion and timeout rollback. |
| `examples/T-001.md` | Example intake ticket with frontmatter and acceptance request. |
| `requirements.txt` | States the standard-library-only runtime and Git prerequisite. |
| `.gitignore` | Excludes bytecode, virtual environments and generated artifacts. |

## Evidence and boundaries

The pipeline uses scripted fixture builders. It does **not** start AI agents,
install a plugin, run an autonomous agent supervisor, capture browser
screenshots, listen to hosted issues or deploy an application. The offline
sample recreates the deterministic parts around the agents and makes the
inspection/merge evidence visible. The paper library is a deliberately small
independent workpiece; it does not claim full feature parity with a research
inbox application.

The inspector is a separate check process that cannot approve a changed
revision or omit a spec criterion. It detects tracked-file changes and a
dirty worktree. This is not an operating-system read-only sandbox, and the
configuration, tests and supervisor ledger are trusted local inputs. Do not
use the check-command interface to run untrusted code on a production host.
The implementation does not claim that passing tests prove arbitrary code is
safe. Binary changes, deleted files, protected paths and oversized diffs
require a person. A lock file blocks concurrent merges; an interrupted
process can leave a stale lock that an operator must inspect before removal.

The queue freezes the inspected commit SHA before evaluating gates or merging,
so a concurrent builder commit cannot replace the inspected candidate. It
performs a real non-fast-forward merge, reruns configured checks on
the merged tree and aborts on failure/conflict. It checks for source mutation
during those tests, including index/tree changes. Unexpected tracked writes
are preserved as a patch in the temporary ledger before restoring the captured
pending-merge tree and aborting. There is no remote or release operation. Tests explicitly
verify that rejected integrations leave the fixture main revision unchanged.

## Upstream integration

The broader agent-driven design is available in the public
[AI software factory project](https://github.com/patchy631/ai-software-factory),
reviewed at revision `e7a7b67ea83b9aafd26537d243637f4b65628ef2`.
That source includes a Claude Code plugin with a spec writer, builder,
evaluator, approver, hooks and a TypeScript CLI. Its README documents native
installation and account requirements. This project is an independent
standard-library reconstruction of the delivery mechanics. It does not
install, bundle or impersonate that plugin, and live model-driven execution
has not been verified here.
