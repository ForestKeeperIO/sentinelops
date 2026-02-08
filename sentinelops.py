#!/usr/bin/env python3
"""SentinelOps — self-healing ops checks for an OpenClaw workspace.

Goals (MVP):
- Disk guardrail: detect high usage
- Log growth guardrail: find largest files in common log/cache dirs
- Cron verifier: report whether expected entries exist (best-effort)
- Generate a markdown ops report (submission artifact)

Safety:
- Default is *read-only*.
- "Healing" only applies to paths under the OpenClaw workspace, and only to
  known log-like files (e.g., *.log, *.trace, *.jsonl) and __pycache__/.

No external services. No browser automation.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

HERE = Path(__file__).resolve().parent

DEFAULT_WORKSPACE = Path.home() / ".openclaw" / "workspace"

LOG_EXTS = {".log", ".trace", ".jsonl", ".txt"}


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def fmt_bytes(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    f = float(n)
    for u in units:
        if f < 1024.0 or u == units[-1]:
            return f"{f:.2f} {u}"
        f /= 1024.0
    return f"{n} B"


@dataclass
class Finding:
    path: Path
    size: int


def walk_files(root: Path) -> Iterable[Path]:
    for p in root.rglob("*"):
        try:
            if p.is_file():
                yield p
        except OSError:
            continue


def biggest_files(root: Path, limit: int = 20) -> List[Finding]:
    items: List[Finding] = []
    for p in walk_files(root):
        try:
            st = p.stat()
        except OSError:
            continue
        items.append(Finding(p, st.st_size))
    items.sort(key=lambda f: f.size, reverse=True)
    return items[:limit]


def disk_usage(path: Path) -> Tuple[int, int, int, float]:
    du = shutil.disk_usage(str(path))
    used_pct = (du.used / du.total) * 100.0 if du.total else 0.0
    return du.total, du.used, du.free, used_pct


def is_safe_heal_target(p: Path, workspace: Path) -> bool:
    try:
        p = p.resolve()
        workspace = workspace.resolve()
    except Exception:
        return False

    if workspace not in p.parents and p != workspace:
        return False

    if p.suffix.lower() in LOG_EXTS:
        return True

    # Nuke python caches safely
    if p.name == "__pycache__":
        return True

    return False


def heal(findings: List[Finding], workspace: Path, max_targets: int, dry_run: bool) -> List[str]:
    actions: List[str] = []
    healed = 0
    for f in findings:
        if healed >= max_targets:
            break
        p = f.path
        if not is_safe_heal_target(p, workspace):
            continue

        # If it's a directory cache, delete it. If it's a file, truncate.
        if p.is_dir() and p.name == "__pycache__":
            actions.append(f"DELETE_DIR {p} ({fmt_bytes(f.size)})")
            if not dry_run:
                shutil.rmtree(p, ignore_errors=True)
            healed += 1
        elif p.is_file() and p.suffix.lower() in LOG_EXTS:
            actions.append(f"TRUNCATE {p} ({fmt_bytes(f.size)})")
            if not dry_run:
                try:
                    p.write_text("", encoding="utf-8")
                except UnicodeError:
                    # binary-ish log: truncate with open
                    with open(p, "wb") as fp:
                        fp.truncate(0)
            healed += 1

    return actions


def get_crontab() -> Tuple[Optional[str], Optional[str]]:
    """Returns (crontab_text, error_text)."""
    try:
        cp = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    except FileNotFoundError:
        return None, "crontab binary not found"

    if cp.returncode != 0:
        err = (cp.stderr or cp.stdout or "").strip()
        return None, err or f"crontab -l failed with code {cp.returncode}"
    return cp.stdout, None


def contains_expected_cron(crontab_text: str, needles: List[str]) -> List[Tuple[str, bool]]:
    out = []
    for n in needles:
        out.append((n, n in crontab_text))
    return out


def write_report(
    out_path: Path,
    workspace: Path,
    used_pct: float,
    top: List[Finding],
    cron_status: List[Tuple[str, bool]],
    cron_err: Optional[str],
    heal_actions: List[str],
    dry_run: bool,
) -> None:
    lines: List[str] = []
    lines.append("# SentinelOps — Daily Ops Report")
    lines.append("")
    lines.append(f"- Generated: {now()}")
    lines.append(f"- Workspace: `{workspace}`")
    lines.append(f"- Mode: {'DRY-RUN' if dry_run else 'LIVE'}")
    lines.append("")

    lines.append("## Disk")
    total, used, free, pct = disk_usage(workspace)
    lines.append("")
    lines.append(f"- Total: {fmt_bytes(total)}")
    lines.append(f"- Used: {fmt_bytes(used)} ({pct:.2f}%)")
    lines.append(f"- Free: {fmt_bytes(free)}")
    lines.append(f"- Guardrail threshold: {used_pct:.2f}%")
    lines.append("")

    lines.append("## Largest files under workspace")
    lines.append("")
    lines.append("| Rank | Size | Path |")
    lines.append("|---:|---:|---|")
    for i, f in enumerate(top, start=1):
        rel = str(f.path.relative_to(workspace)) if workspace in f.path.parents else str(f.path)
        lines.append(f"| {i} | {fmt_bytes(f.size)} | `{rel}` |")
    lines.append("")

    lines.append("## Cron verifier (best-effort)")
    lines.append("")
    if cron_err:
        lines.append(f"- Could not read crontab: `{cron_err}`")
    if cron_status:
        lines.append("| Expected substring | Present? |")
        lines.append("|---|---|")
        for needle, ok in cron_status:
            lines.append(f"| `{needle}` | {'✅' if ok else '❌'} |")
    else:
        lines.append("- No expectations provided.")
    lines.append("")

    lines.append("## Self-heal actions")
    lines.append("")
    if heal_actions:
        for a in heal_actions:
            lines.append(f"- {a}")
    else:
        lines.append("- None")
    lines.append("")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", default=str(DEFAULT_WORKSPACE))
    ap.add_argument("--threshold", type=float, default=85.0, help="disk used %% threshold")
    ap.add_argument("--top", type=int, default=20, help="number of largest files to list")
    ap.add_argument("--heal", action="store_true", help="attempt safe healing if above threshold")
    ap.add_argument("--max-heal", type=int, default=5, help="max number of heal targets")
    ap.add_argument("--dry-run", action="store_true", help="print/write report but do not mutate")
    ap.add_argument(
        "--expect-cron",
        default="",
        help="comma-separated substrings expected to appear in crontab -l",
    )
    args = ap.parse_args()

    workspace = Path(args.workspace).expanduser().resolve()
    if not workspace.exists():
        raise SystemExit(f"Workspace not found: {workspace}")

    _, _, _, pct = disk_usage(workspace)
    top = biggest_files(workspace, limit=args.top)

    cron_text, cron_err = get_crontab()
    needles = [s.strip() for s in args.expect_cron.split(",") if s.strip()]
    cron_status = contains_expected_cron(cron_text or "", needles) if needles else []

    heal_actions: List[str] = []
    if args.heal and pct >= args.threshold:
        heal_actions = heal(top, workspace, max_targets=args.max_heal, dry_run=args.dry_run)

    out_path = HERE / "ops-report.md"
    write_report(out_path, workspace, args.threshold, top, cron_status, cron_err, heal_actions, args.dry_run)
    print("OK")


if __name__ == "__main__":
    main()
