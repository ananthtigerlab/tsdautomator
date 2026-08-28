#!/usr/bin/env python3
"""Active work dashboard — scans tasks/*/status.yaml and prints health."""

import glob
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except ImportError:
    print("pyyaml required: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

STALE_SECONDS = 3600


def run(cmd, cwd=None):
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    return r.returncode, r.stdout.strip()


def branch_exists(branch, repo_path=None):
    cmd = ["git"]
    if repo_path:
        cmd += ["-C", repo_path]
    cmd += ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
    code, _ = run(cmd)
    return code == 0


def worktree_dirty_count(path):
    code, out = run(["git", "-C", path, "status", "--porcelain"])
    if code != 0:
        return -1
    return len(out.splitlines()) if out else 0


def check_entry(entry, tasks_root):
    warnings = []
    eid = entry.get("id", "?")

    plan = entry.get("plan")
    if plan:
        if not Path(tasks_root, plan).exists():
            warnings.append(f"plan file missing: {plan}")

    context = entry.get("context")
    if context:
        if not Path(tasks_root, context).exists():
            warnings.append(f"context file missing: {context}")

    fb = entry.get("feature_branch")
    if fb and not branch_exists(fb):
        warnings.append(f"feature branch not found: {fb}")

    wt = entry.get("worktree_path")
    if wt:
        wt_abs = Path(wt) if Path(wt).is_absolute() else Path(tasks_root, wt)
        cwd = Path.cwd().resolve()
        if wt_abs.resolve() != cwd:
            if not wt_abs.is_dir():
                warnings.append(f"worktree missing: {wt}")
            else:
                dirty = worktree_dirty_count(str(wt_abs))
                if dirty > 0:
                    warnings.append(f"worktree dirty: {wt} ({dirty} uncommitted files)")

    status = entry.get("status")
    if status == "coding":
        lu = entry.get("last_updated")
        if lu:
            try:
                if isinstance(lu, str):
                    ts = datetime.fromisoformat(lu.replace("Z", "+00:00"))
                elif isinstance(lu, datetime):
                    ts = lu if lu.tzinfo else lu.replace(tzinfo=timezone.utc)
                else:
                    ts = None
                if ts:
                    now = datetime.now(timezone.utc)
                    elapsed = (now - ts).total_seconds()
                    if elapsed > STALE_SECONDS:
                        hrs = int(elapsed // 3600)
                        mins = int((elapsed % 3600) // 60)
                        warnings.append(f"stale: last_updated {hrs}h{mins}m ago (possibly crashed)")
            except (ValueError, TypeError):
                pass

    if status == "pending_merge":
        blockers = entry.get("blockers") or []
        for b in blockers:
            br = b.get("branch") if isinstance(b, dict) else None
            if not br:
                continue
            repo = b.get("repo") if isinstance(b, dict) else None
            repo_path = None
            if repo:
                ctx_path = entry.get("context")
                if ctx_path:
                    try:
                        with open(Path(tasks_root, ctx_path)) as f:
                            ctx = yaml.safe_load(f) or {}
                        for r in ctx.get("repos", []):
                            if r.get("name") == repo:
                                repo_path = r.get("path")
                                break
                    except (FileNotFoundError, yaml.YAMLError):
                        pass
            if not branch_exists(br, repo_path):
                loc = f" (in {repo})" if repo else ""
                warnings.append(f"blocker branch missing: {br}{loc}")

    return warnings


def fmt_blockers(entry):
    blockers = entry.get("blockers") or []
    if not blockers:
        return "none"
    return f"{len(blockers)} tasks"


def print_table(entries):
    rows = []
    for e, w in entries:
        rows.append((
            e.get("id", "?"),
            e.get("kind", "?"),
            e.get("status", "?"),
            e.get("feature_branch", "-"),
            fmt_blockers(e),
            "ok" if not w else f"{len(w)} warnings",
        ))

    headers = ("ID", "Kind", "Status", "Branch", "Blockers", "Health")
    widths = [len(h) for h in headers]
    for r in rows:
        for i, v in enumerate(r):
            widths[i] = max(widths[i], len(str(v)))

    def fmt_row(vals):
        return "| " + " | ".join(str(v).ljust(widths[i]) for i, v in enumerate(vals)) + " |"

    print(fmt_row(headers))
    print("|" + "|".join("-" * (w + 2) for w in widths) + "|")
    for r in rows:
        print(fmt_row(r))
    print()


def print_details(entries):
    for entry, warnings in entries:
        eid = entry.get("id", "?")
        status = entry.get("status", "?")
        print(f"### {eid} -- {status}")
        print()

        if status == "pending_merge":
            blockers = entry.get("blockers") or []
            if blockers:
                print("Blocked tasks:")
                for b in blockers:
                    if isinstance(b, dict):
                        task = b.get("task", "?")
                        br = b.get("branch") or "no branch"
                        reason = b.get("reason") or "awaiting merge"
                        print(f"  - {task} ({br}): {reason}")
                print()
            print(f"Recovery: fix the issues above, then run `/merge-agents {eid}`")
            print(f"To abandon: run `/task-reset {eid}`")

        elif status == "awaiting_approval":
            print(f"Plan: tasks/{eid}/plan.md")
            print(f"Action: review the plan, then `/spawn-agents {eid}` to start coding")

        elif status == "coding":
            print("Subagents are running. Wait for `/spawn-agents` to finish, or check")
            print("the worktree directories for progress.")
            stale = [w for w in warnings if w.startswith("stale:")]
            if stale:
                print()
                print(f"WARNING: {stale[0].removeprefix('stale: ')}")
                print(f"  To resume: run `/spawn-agents {eid}` (it handles re-entry)")
                print(f"  To abandon: run `/task-reset {eid}`")

        elif status == "ready_for_pr":
            print(f"Branch: {entry.get('feature_branch', '?')}")
            print(f"Base: {entry.get('base_branch', '?')}")
            print("Action: push and open a PR")
            print(f"To clean up after PR merge: run `/task-reset {eid}` (hard reset)")

        non_stale = [w for w in warnings if not w.startswith("stale:")]
        if non_stale:
            print()
            print("Warnings:")
            for w in non_stale:
                print(f"  - {w}")

        print()


def main():
    tasks_root = os.getcwd()
    files = sorted(glob.glob(os.path.join(tasks_root, "tasks", "*", "status.yaml")))

    if not files:
        print("No active work tracked. Run `/jira-ticket` or `/task-plan` to start.")
        return

    entries = []
    for f in files:
        try:
            with open(f) as fh:
                data = yaml.safe_load(fh)
            if not data or not isinstance(data, dict):
                continue
            warnings = check_entry(data, tasks_root)
            entries.append((data, warnings))
        except (yaml.YAMLError, FileNotFoundError) as e:
            print(f"warning: failed to parse {f}: {e}", file=sys.stderr)

    if not entries:
        print("No active work tracked. Run `/jira-ticket` or `/task-plan` to start.")
        return

    print_table(entries)
    print_details(entries)

    counts = {}
    for e, _ in entries:
        s = e.get("status", "unknown")
        counts[s] = counts.get(s, 0) + 1

    labels = {
        "awaiting_approval": "awaiting approval",
        "coding": "coding",
        "pending_merge": "pending merge",
        "ready_for_pr": "ready for PR",
    }
    parts = []
    for k, label in labels.items():
        if counts.get(k):
            parts.append(f"{counts[k]} {label}")
    for k, v in counts.items():
        if k not in labels:
            parts.append(f"{v} {k}")

    total = len(entries)
    print(f"{total} active entries: {', '.join(parts)}")

    total_warnings = sum(len(w) for _, w in entries)
    entries_with_warnings = sum(1 for _, w in entries if w)
    if total_warnings:
        print(f"({total_warnings} total warnings across {entries_with_warnings} entries)")


if __name__ == "__main__":
    main()
