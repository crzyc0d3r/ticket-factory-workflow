"""Local ticket delivery with real worktrees, revision-bound checks and a merge queue."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent


def now():
    return datetime.now(timezone.utc).isoformat()


def command(args, cwd):
    """Run a trusted local argv vector; never pass ticket text to a shell."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", GIT_TERMINAL_PROMPT="0")
    process = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, timeout=60)
    return {"argv": args, "code": process.returncode, "stdout": process.stdout, "stderr": process.stderr}


def git(root, *args, allow_failure=False):
    result = command(["git", "-c", "core.autocrlf=false", *args], root)
    if result["code"] and not allow_failure:
        raise RuntimeError(result["stderr"].strip() or result["stdout"].strip())
    return result


def revision(root, ref="HEAD"):
    return git(root, "rev-parse", "--verify", ref)["stdout"].strip()


def tracked_digest(root):
    """Hash tracked paths and bytes to detect checks that write product files."""
    paths = git(root, "ls-files", "-z")["stdout"].split("\0")
    digest = hashlib.sha256()
    for name in sorted(filter(None, paths)):
        digest.update(name.encode())
        path = Path(root, name)
        digest.update(path.read_bytes() if path.is_file() else b"<missing>")
    return digest.hexdigest()


@contextmanager
def exclusive(path):
    """A cross-process gate: a second merger must wait and retry explicitly."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as error:
        raise RuntimeError("Merge queue busy; retry after the active merger finishes") from error
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        Path(path).unlink()


class Factory:
    """Supervisor-owned ledger. Builders edit only their detached worktrees."""

    def __init__(self, root, ledger, config):
        self.root, self.ledger = Path(root), Path(ledger)
        self.config = config
        self.ledger.mkdir(parents=True, exist_ok=True)

    def record(self, ticket, stage, **data):
        if not re.fullmatch(r"T-[0-9]{3,}", ticket):
            raise ValueError("Ticket IDs must have the form T-001")
        path = self.ledger / f"{ticket}.json"
        with exclusive(self.ledger / f".{ticket}.lock"):
            events = json.loads(path.read_text()) if path.exists() else []
            event = {"stage": stage, "at": now(), **data}
            events.append(event)
            staged = path.with_suffix(".json.tmp")
            staged.write_text(json.dumps(events, indent=2), encoding="utf-8")
            os.replace(staged, path)
        return event

    def intake(self, markdown):
        text = Path(markdown).read_text(encoding="utf-8")
        match = re.match(r"---\s*\nid: (T-[0-9]{3,})\ntitle: ([^\n]+)\nstatus: ready\n---", text)
        if not match:
            raise ValueError("Expected id/title/status: ready Markdown frontmatter")
        ticket, title = match.groups()
        if (self.ledger / f"{ticket}.json").exists():
            raise ValueError("Ticket already exists")
        self.record(ticket, "intake", title=title, status="ready", request=text)
        return ticket

    def spec(self, ticket, criteria):
        if not criteria or len(set(criteria)) != len(criteria) or set(criteria) - self.config["criteria"].keys():
            raise ValueError("Every acceptance criterion must name one configured test")
        return self.record(ticket, "spec", status="building", criteria=criteria,
                           checks={key: self.config["criteria"][key] for key in criteria})

    def station(self, ticket, branch, base="main"):
        if not re.fullmatch(r"build/[a-z0-9-]+", branch):
            raise ValueError("Builder branch must use build/<lowercase-topic>")
        path = self.root.parent / branch.replace("/", "-")
        git(self.root, "worktree", "add", "-b", branch, str(path), base)
        self.record(ticket, "station", branch=branch, base=revision(self.root, base), path=str(path))
        return path

    def inspect(self, ticket, worktree, criteria):
        """Fresh check subprocesses collect evidence; builder success claims are unused."""
        if not criteria or set(criteria) - self.config["criteria"].keys():
            raise ValueError("Unknown or empty acceptance criteria")
        history = json.loads((self.ledger / f"{ticket}.json").read_text())
        specs = [event for event in history if event["stage"] == "spec"]
        if not specs or criteria != specs[-1]["criteria"]:
            raise ValueError("Inspection must cover every criterion in the latest spec, in order")
        stations = [event for event in history if event["stage"] == "station"]
        if not stations or Path(worktree).resolve() != Path(stations[-1]["path"]).resolve():
            raise ValueError("Inspection must use this ticket's latest recorded worktree")
        branch = git(worktree, "branch", "--show-current")["stdout"].strip()
        if branch != stations[-1]["branch"]:
            raise ValueError("Inspection must use this ticket's recorded builder branch")
        if git(worktree, "status", "--porcelain")["stdout"].strip():
            raise ValueError("Builder must hand over a clean committed revision")
        sha = revision(worktree)
        before = tracked_digest(worktree)
        evidence = {}
        for criterion in criteria:
            evidence[criterion] = command([sys.executable, "-B", "-m", "unittest", "-v",
                                           self.config["criteria"][criterion]], worktree)
        check = command([part.replace("{python}", sys.executable) for part in self.config["check"]], worktree)
        unchanged = before == tracked_digest(worktree) and sha == revision(worktree)
        clean = not git(worktree, "status", "--porcelain")["stdout"].strip()
        passed = unchanged and clean and check["code"] == 0 and all(item["code"] == 0 for item in evidence.values())
        return self.record(ticket, "inspection", status="approved" if passed else "rework", revision=sha,
                           branch=branch,
                           verdict="PASS" if passed else "FAIL", source_unchanged=unchanged and clean,
                           criteria=evidence, integration=check)

    def gate(self, branch, candidate=None):
        if not re.fullmatch(r"build/[a-z0-9-]+", branch):
            raise ValueError("Builder branch must use build/<lowercase-topic>")
        candidate = revision(self.root, branch) if candidate is None else candidate
        if not re.fullmatch(r"[0-9a-f]{40}", candidate):
            raise ValueError("Expected a full immutable candidate revision")
        base = self.config["default_branch"]
        diff = git(self.root, "diff", "--name-status", f"{base}...{candidate}")["stdout"].splitlines()
        numstat = git(self.root, "diff", "--numstat", f"{base}...{candidate}")["stdout"].splitlines()
        reasons, changed = [], []
        lines = 0
        for entry in diff:
            status, *names = entry.split("\t")
            changed.extend(names)
            if status.startswith("D"):
                reasons.append("A tracked file was deleted")
            for name in names:
                if any(name == prefix.rstrip("/") or name.startswith(prefix.rstrip("/") + "/")
                       for prefix in self.config["protected_paths"]):
                    reasons.append(f"Protected path: {name}")
        for item in numstat:
            added, removed, _ = item.split("\t", 2)
            if added == "-" or removed == "-":
                reasons.append("Binary changes require a person")
            else:
                lines += int(added) + int(removed)
        if lines > self.config["max_diff_lines"]:
            reasons.append(f"Diff has {lines} changed lines; maximum is {self.config['max_diff_lines']}")
        return {"must_escalate": bool(reasons), "reasons": sorted(set(reasons)), "changed": changed, "lines": lines}

    def merge(self, ticket, branch, inspection):
        """One merger holds the queue lock through merge, combined checks and commit."""
        with exclusive(self.ledger / ".merge.lock"):
            if git(self.root, "branch", "--show-current")["stdout"].strip() != self.config["default_branch"]:
                raise ValueError("Merge checkout must be on the configured default branch")
            if git(self.root, "status", "--porcelain")["stdout"].strip():
                raise ValueError("Merge checkout must be clean")
            if inspection.get("verdict") != "PASS" or inspection.get("revision") != revision(self.root, branch):
                raise ValueError("Inspection must pass and match the exact candidate revision")
            history = json.loads((self.ledger / f"{ticket}.json").read_text())
            if inspection not in history or inspection.get("stage") != "inspection":
                raise ValueError("Inspection must be recorded by this ticket's supervisor")
            inspections = [event for event in history if event["stage"] == "inspection"]
            stations = [event for event in history if event["stage"] == "station"]
            if inspections[-1] != inspection:
                raise ValueError("Only this ticket's most recent inspection may authorize a merge")
            if not stations or inspection.get("branch") != branch or stations[-1]["branch"] != branch:
                raise ValueError("Inspection must match this ticket's current recorded station branch")
            specs = [event for event in history if event["stage"] == "spec"]
            if not specs or set(inspection["criteria"]) != set(specs[-1]["criteria"]):
                raise ValueError("Inspection does not cover the latest spec")
            if history.index(specs[-1]) > history.index(inspection):
                raise ValueError("A new spec requires a new inspection")
            candidate = inspection["revision"]
            rules = self.gate(branch, candidate)
            self.record(ticket, "gate", **rules)
            if rules["must_escalate"]:
                return self.record(ticket, "escalation", status="needs-human", reasons=rules["reasons"])
            base = revision(self.root)
            if git(self.root, "merge-base", "--is-ancestor", candidate, "HEAD", allow_failure=True)["code"] == 0:
                raise ValueError("Candidate is already included in the default branch")
            merged = git(self.root, "merge", "--no-ff", "--no-commit", candidate, allow_failure=True)
            if merged["code"]:
                git(self.root, "merge", "--abort", allow_failure=True)
                return self.record(ticket, "merge-conflict", status="rework", base=base, output=merged)
            merged_tree = None

            def rollback():
                mutation_path = None
                if merged_tree is not None:
                    patch = git(self.root, "diff", "--binary", merged_tree)["stdout"]
                    if patch:
                        mutation_path = self.ledger / f"{ticket}-integration-mutations.patch"
                        mutation_path.write_text(patch, encoding="utf-8")
                    # Preserve unexpected check writes, restore the pending merge's
                    # captured tree/index, then let Git abort that merge normally.
                    git(self.root, "restore", f"--source={merged_tree}", "--staged", "--worktree", "--", ".")
                git(self.root, "merge", "--abort")
                return str(mutation_path) if mutation_path else None

            try:
                merged_tree = git(self.root, "write-tree")["stdout"].strip()
                before_check = tracked_digest(self.root)
                check = command([part.replace("{python}", sys.executable) for part in self.config["check"]], self.root)
                unchanged = (before_check == tracked_digest(self.root)
                             and git(self.root, "write-tree")["stdout"].strip() == merged_tree
                             and revision(self.root) == base)
                if check["code"] or not unchanged:
                    mutation_path = rollback()
                    return self.record(ticket, "integration-failed", status="rework", base=base, check=check,
                                       source_unchanged=unchanged, mutation_patch=mutation_path)
                git(self.root, "commit", "-m", f"Merge {ticket}")
                return self.record(ticket, "merged", status="merged", base=base, candidate=candidate,
                                   revision=revision(self.root), check=check)
            except BaseException:
                if git(self.root, "rev-parse", "--verify", "MERGE_HEAD", allow_failure=True)["code"] == 0:
                    rollback()
                raise


def commit_fixture(path, message):
    git(path, "add", ".")
    git(path, "commit", "-m", message)


def make_demo():
    """Use a new Temp sandbox; no user's repository or remote is ever edited."""
    sandbox = Path(tempfile.mkdtemp(prefix="ticket-factory-"))
    root = sandbox / "repository"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Local Workflow Fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    baseline = (HERE / "workpiece.py").read_text()
    broken = baseline.replace('needle = query.strip().casefold()', 'needle = query.strip()').replace(
        '(paper["title"] + " " + paper["authors"]).casefold()', 'paper["title"]')
    (root / "workpiece.py").write_text(broken)
    shutil.copyfile(HERE / "workpiece_checks.py", root / "workpiece_checks.py")
    (root / "security").mkdir()
    (root / "security" / "policy.txt").write_text("Human review required for security policy changes.\n")
    commit_fixture(root, "Seed paper workpiece")
    config = json.loads((HERE / "factory_config.json").read_text())
    factory = Factory(root, sandbox / "ledger", config)
    ticket = factory.intake(HERE / "examples" / "T-001.md")
    criteria = ["title_case", "authors", "empty_query", "filtered_count"]
    factory.spec(ticket, criteria)
    station = factory.station(ticket, "build/search")
    failed = factory.inspect(ticket, station, criteria)
    (station / "workpiece.py").write_text(baseline)
    commit_fixture(station, "Implement paper search")
    passed = factory.inspect(ticket, station, criteria)
    result = factory.merge(ticket, "build/search", passed)
    protected_ticket = "T-002"
    factory.record(protected_ticket, "intake", status="ready", title="Change protected policy")
    factory.spec(protected_ticket, criteria)
    protected = factory.station(protected_ticket, "build/protected")
    (protected / "security" / "policy.txt").write_text("Changed policy\n")
    commit_fixture(protected, "Propose protected policy change")
    protected_inspection = factory.inspect(protected_ticket, protected, criteria)
    escalation = factory.merge(protected_ticket, "build/protected", protected_inspection)
    runs = {path.stem: json.loads(path.read_text()) for path in sorted(factory.ledger.glob("T-*.json"))}
    return {"generated_at": now(), "sandbox": str(sandbox), "repository": str(root),
            "real_git_worktrees": git(root, "worktree", "list", "--porcelain")["stdout"],
            "failed_first_inspection": failed["verdict"], "search_result": result["status"],
            "protected_result": escalation["status"], "runs": runs}


def render(result, query=""):
    from workpiece import PAPERS, describe, search
    rows = search(PAPERS, query)
    cards = "".join(f'<li><strong>{html.escape(row["title"])}</strong> — {html.escape(row["authors"])}</li>' for row in rows)
    timeline = "".join(f'<h3>{ticket}</h3><ol>' + "".join(
        f'<li><b>{html.escape(event["stage"])}</b> {html.escape(str(event.get("status", event.get("verdict", ""))))}</li>'
        for event in events) + "</ol>" for ticket, events in result["runs"].items())
    return f'''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ticket factory workflow</title><style>body{{font:17px/1.6 system-ui;background:#f3f5f8;color:#172638;margin:0}}main{{max-width:1000px;margin:35px auto;padding:30px;background:white}}input,button{{font:inherit;padding:8px}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;background:#edf2f6;padding:16px}}.status{{background:#e9f5ed;padding:16px}}a{{color:#155ca3}}</style><main>
<p>Local workflow evidence · {html.escape(result["generated_at"])}</p><h1>Ticket factory workflow</h1>
<p>Scripted builders in real isolated git worktrees. Fresh Python subprocesses inspect committed revisions; the serial queue reruns combined checks before its fixture merge.</p>
<p class="status">First inspection: <b>{result["failed_first_inspection"]}</b> → corrected search: <b>{result["search_result"]}</b> · Protected change: <b>{result["protected_result"]}</b></p>
<h2>Paper-search workpiece</h2><form><label for="q">Search titles or authors</label><br><input id="q" name="q" value="{html.escape(query, quote=True)}"><button>Search</button></form>
<p>{describe(rows)}</p><ul>{cards}</ul><h2>Supervisor ledger</h2>{timeline}
<p><a href="/api/evidence">Full revision-bound evidence JSON</a> · <a href="/health">Health</a></p>
<details><summary>Git worktree evidence</summary><pre>{html.escape(result["real_git_worktrees"])}</pre></details>
<p>Offline demonstration: no language models, agent sessions, deployment or remote push. The inspector checks tracked-file mutations; operating-system read-only sandboxing is not implemented.</p></main></html>'''


def serve(port, result):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/":
                body, kind = render(result, parse_qs(parsed.query).get("q", [""])[0]).encode(), "text/html; charset=utf-8"
            elif parsed.path == "/api/evidence":
                body, kind = json.dumps(result, indent=2).encode(), "application/json"
            elif parsed.path == "/health":
                body, kind = b'{"status":"ok"}', "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Preview http://127.0.0.1:{port}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["demo", "serve"])
    parser.add_argument("--port", type=int, default=8901)
    args = parser.parse_args()
    evidence = make_demo()
    if args.mode == "serve":
        serve(args.port, evidence)
    else:
        print(json.dumps(evidence, indent=2))
