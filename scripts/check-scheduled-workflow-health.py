#!/usr/bin/env python3
"""Check health, staleness, and consecutive failures across all scheduled workflows.

Discovers every workflow under `.github/workflows/` containing `on.schedule`
(excluding `scheduled-workflow-health.yml` itself), queries recent GitHub
Actions runs (or reads an offline fixture via `--runs-file`), classifies each
workflow as `healthy`, `failing`, `stale`, or `cancelled`, and optionally exits
with code 1 when any scheduled workflow is unhealthy so failures surface loudly.
Schedule runs are fetched explicitly when busy workflows push them out of the
recent all-event window, and a cancelled scheduled run that predates the latest
commit to its workflow file is treated as superseded stale residue.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any

import yaml

SCHEMA_VERSION = "datapan.scheduled-workflow-health.v1"
SELF_WORKFLOW = "scheduled-workflow-health.yml"
# GitHub Actions hourly schedules can be delayed or coalesced well beyond an
# hour (observed ~6h median and up to ~10h gaps recently). Keep a buffer so
# delay noise does not alert while a missed cycle is still caught promptly.
HOURLY_MAX_AGE_HOURS = 18
# Recovery has a tighter objective even when GitHub delays hourly schedules.
ACK_WORKFLOW = "canonical-update-publication-ack.yml"
ACK_MAX_AGE_HOURS = 6


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def classify_cadence(crons: list[str]) -> tuple[str, int]:
    """Classify cron schedule list into `(cadence_class, max_age_hours)`."""
    if not crons:
        return "unknown", 48

    # Inspect the most frequent cron expression.
    classes: list[tuple[int, str]] = []
    for expr in crons:
        parts = expr.split()
        if len(parts) != 5:
            classes.append((48, "daily"))
            continue
        _minute, hour, _dom, _month, dow = parts
        if dow != "*":
            classes.append((192, "weekly"))  # 8 days buffer
        elif hour == "*" or hour.startswith("*/"):
            classes.append((HOURLY_MAX_AGE_HOURS, "hourly"))
        elif len(crons) > 1 or "," in hour:
            classes.append((16, "multi_daily"))
        else:
            classes.append((36, "daily"))

    max_age_hours, cadence_class = min(classes, key=lambda item: item[0])
    return cadence_class, max_age_hours


def discover_scheduled_workflows(workflows_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Return sorted list of scheduled workflow descriptors."""
    discovered: list[dict[str, Any]] = []
    for path in sorted(workflows_dir.iterdir()):
        if not path.is_file() or path.suffix not in {".yml", ".yaml"}:
            continue
        if path.name == SELF_WORKFLOW:
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(doc, dict):
            continue
        # PyYAML parses bare `on:` as boolean True unless quoted.
        on_block = doc.get("on") if "on" in doc else doc.get(True)
        crons: list[str] = []
        if isinstance(on_block, dict) and "schedule" in on_block:
            for item in on_block.get("schedule") or []:
                if isinstance(item, dict) and isinstance(item.get("cron"), str):
                    crons.append(item["cron"].strip())
        if not crons:
            continue
        cadence_class, max_age_hours = classify_cadence(crons)
        # ACK has a six-hour recovery objective; detection waits for the next monitor poll.
        if path.name == ACK_WORKFLOW:
            max_age_hours = ACK_MAX_AGE_HOURS
        discovered.append(
            {
                "workflow_file": path.name,
                "workflow_name": str(doc.get("name") or path.name),
                "crons": crons,
                "cadence_class": cadence_class,
                "max_age_hours": max_age_hours,
            }
        )
    return discovered


def _fetch_workflow_run_page(
    repo: str,
    workflow_file: str,
    *,
    limit: int = 10,
    event: str | None = None,
) -> list[dict[str, Any]]:
    query = f"per_page={limit}"
    if event is not None:
        query += f"&event={event}"
    endpoint = f"repos/{repo}/actions/workflows/{workflow_file}/runs?{query}"
    out = subprocess.check_output(["gh", "api", endpoint], text=True, timeout=30)
    payload = json.loads(out)
    runs = payload.get("workflow_runs") or []
    return [
        {
            "id": r.get("id"),
            "event": r.get("event"),
            "status": r.get("status"),
            "conclusion": r.get("conclusion"),
            "created_at": r.get("created_at"),
            "updated_at": r.get("updated_at"),
            "head_branch": r.get("head_branch"),
            "html_url": r.get("html_url"),
        }
        for r in runs
        if isinstance(r, dict)
    ]


def fetch_workflow_runs(repo: str, workflow_file: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """Fetch recent runs, backfilling schedule runs when busy workflows hide them."""
    runs = _fetch_workflow_run_page(repo, workflow_file, limit=limit)
    if not any(run.get("event") == "schedule" for run in runs):
        scheduled = _fetch_workflow_run_page(repo, workflow_file, limit=limit, event="schedule")
        seen = {run.get("id") for run in runs if run.get("id") is not None}
        runs.extend(run for run in scheduled if run.get("id") not in seen)
        runs.sort(key=lambda run: str(run.get("created_at") or ""), reverse=True)
    return runs


def fetch_workflow_last_modified(repo: str, workflow_file: str) -> str | None:
    """Return the latest default-branch commit timestamp for a workflow file."""
    endpoint = f"repos/{repo}/commits?path=.github/workflows/{workflow_file}&per_page=1"
    try:
        out = subprocess.check_output(["gh", "api", endpoint], text=True, timeout=30)
        commits = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(commits, list) or not commits or not isinstance(commits[0], dict):
        return None
    commit = commits[0].get("commit")
    if not isinstance(commit, dict):
        return None
    committer = commit.get("committer")
    author = commit.get("author")
    if isinstance(committer, dict) and isinstance(committer.get("date"), str):
        return committer["date"]
    if isinstance(author, dict) and isinstance(author.get("date"), str):
        return author["date"]
    return None


def evaluate_workflow(
    meta: dict[str, Any],
    runs: list[dict[str, Any]],
    *,
    now: datetime,
    workflow_last_modified_at: str | None = None,
) -> dict[str, Any]:
    """Compute health, staleness, and consecutive failure count for one workflow."""
    ordered = sorted(
        runs,
        key=lambda r: str(r.get("created_at") or ""),
        reverse=True,
    )
    latest_any = ordered[0] if ordered else None
    sched_runs = [r for r in ordered if r.get("event") == "schedule"]
    latest_sched = sched_runs[0] if sched_runs else None

    completed_sched = [r for r in sched_runs if r.get("status") == "completed"]
    consecutive_failures = 0
    for r in completed_sched:
        if r.get("conclusion") == "failure":
            consecutive_failures += 1
        else:
            break

    last_run_at = latest_any.get("created_at") if latest_any else None
    last_sched_at = latest_sched.get("created_at") if latest_sched else None
    last_sched_dt = _parse_iso_utc(last_sched_at)
    max_age_hours = int(meta["max_age_hours"])

    if last_sched_dt is None:
        age_hours: float | None = None
        stale = True
    else:
        elapsed = (now - last_sched_dt).total_seconds()
        if meta["workflow_file"] == ACK_WORKFLOW:
            age_hours = round(elapsed / 3600.0, 4)
            stale = elapsed > max_age_hours * 3600
        else:
            age_hours = round(elapsed / 3600.0, 2)
            stale = age_hours > max_age_hours

    latest_sched_conclusion = (
        latest_sched.get("conclusion") or latest_sched.get("status")
        if latest_sched
        else None
    )
    latest_any_conclusion = (
        latest_any.get("conclusion") or latest_any.get("status")
        if latest_any
        else None
    )

    workflow_modified_dt = _parse_iso_utc(workflow_last_modified_at)
    superseded_cancelled_run = bool(
        latest_sched_conclusion == "cancelled"
        and last_sched_dt is not None
        and workflow_modified_dt is not None
        and last_sched_dt < workflow_modified_dt
    )

    reasons: list[str] = []
    if consecutive_failures > 0 or latest_sched_conclusion == "failure":
        health = "failing"
        reasons.append(f"consecutive_failures={consecutive_failures}")
    elif latest_sched_conclusion == "cancelled" and not superseded_cancelled_run:
        health = "cancelled"
        reasons.append("latest_schedule_cancelled")
    elif stale:
        health = "stale"
        if age_hours is None:
            reasons.append("no_schedule_run_found")
        else:
            reasons.append(f"age_hours={age_hours}>{max_age_hours}")
    else:
        health = "healthy"
        if superseded_cancelled_run:
            reasons.append("cancelled_run_predates_workflow_update")

    return {
        "workflow_file": meta["workflow_file"],
        "workflow_name": meta["workflow_name"],
        "crons": meta["crons"],
        "cadence_class": meta["cadence_class"],
        "max_age_hours": max_age_hours,
        "last_run_at": last_run_at,
        "last_run_event": latest_any.get("event") if latest_any else None,
        "last_run_status": latest_any.get("status") if latest_any else None,
        "last_run_conclusion": latest_any_conclusion,
        "last_schedule_run_at": last_sched_at,
        "last_schedule_conclusion": latest_sched_conclusion,
        "last_schedule_url": latest_sched.get("html_url") if latest_sched else None,
        "workflow_last_modified_at": workflow_last_modified_at,
        "superseded_cancelled_run": superseded_cancelled_run,
        "age_hours": age_hours,
        "consecutive_failures": consecutive_failures,
        "stale": stale,
        "health": health,
        "reasons": reasons,
    }


def render_markdown(report: dict[str, Any]) -> str:
    """Render concise Markdown status table suitable for step summaries and alert issues."""
    s = report["summary"]
    lines = [
        f"## Scheduled Workflow Health ({report['generated_at']})",
        "",
        (
            f"- Total: `{s['total']}` | Healthy: `{s['healthy']}` | "
            f"Failing: `{s['failing']}` | Cancelled: `{s['cancelled']}` | Stale: `{s['stale']}`"
        ),
        "",
        "| Workflow | Cadence | Last schedule (UTC) | Result | Consec. fail | Age (h) | Health |",
        "| --- | --- | --- | --- | ---: | ---: | --- |",
    ]
    for row in report["workflows"]:
        age_str = f"{row['age_hours']:.1f}" if row["age_hours"] is not None else "n/a"
        last_sched = row["last_schedule_run_at"] or "none"
        result = row["last_schedule_conclusion"] or "none"
        crons = ", ".join(f"`{c}`" for c in row["crons"])
        reason_suffix = f" ({', '.join(row['reasons'])})" if row["reasons"] else ""
        lines.append(
            f"| {row['workflow_name']} (`{row['workflow_file']}`) | {row['cadence_class']} {crons} | "
            f"{last_sched} | {result} | {row['consecutive_failures']} | {age_str} | "
            f"**{row['health']}**{reason_suffix} |"
        )
    lines.append("")
    return "\n".join(lines)


def build_report(
    *,
    workflows_dir: pathlib.Path,
    repo: str,
    runs_by_file: dict[str, list[dict[str, Any]]] | None = None,
    workflow_last_modified_by_file: dict[str, str | None] | None = None,
    limit: int = 10,
    now: datetime | None = None,
) -> dict[str, Any]:
    checked_at = now or _utc_now()
    workflows = discover_scheduled_workflows(workflows_dir)
    results: list[dict[str, Any]] = []
    for meta in workflows:
        wf_file = meta["workflow_file"]
        if runs_by_file is not None:
            runs = runs_by_file.get(wf_file, [])
            workflow_last_modified_at = (
                workflow_last_modified_by_file.get(wf_file)
                if workflow_last_modified_by_file is not None
                else None
            )
        else:
            runs = fetch_workflow_runs(repo, wf_file, limit=limit)
            if workflow_last_modified_by_file is not None:
                workflow_last_modified_at = workflow_last_modified_by_file.get(wf_file)
            else:
                scheduled = [run for run in runs if run.get("event") == "schedule"]
                latest_sched = max(
                    scheduled,
                    key=lambda run: str(run.get("created_at") or ""),
                    default=None,
                )
                latest_conclusion = (
                    latest_sched.get("conclusion") or latest_sched.get("status")
                    if latest_sched
                    else None
                )
                workflow_last_modified_at = (
                    fetch_workflow_last_modified(repo, wf_file)
                    if latest_conclusion == "cancelled"
                    else None
                )
        results.append(
            evaluate_workflow(
                meta,
                runs,
                now=checked_at,
                workflow_last_modified_at=workflow_last_modified_at,
            )
        )

    counts = {"healthy": 0, "failing": 0, "cancelled": 0, "stale": 0}
    for row in results:
        counts[row["health"]] = counts.get(row["health"], 0) + 1

    unhealthy = [row["workflow_file"] for row in results if row["health"] != "healthy"]
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": repo,
        "generated_at": checked_at.isoformat().replace("+00:00", "Z"),
        "all_healthy": len(unhealthy) == 0,
        "unhealthy_workflows": unhealthy,
        "summary": {
            "total": len(results),
            **counts,
        },
        "workflows": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflows-dir", type=pathlib.Path, default=pathlib.Path(".github/workflows"))
    parser.add_argument("--repo", default="StatPan/datapan-registry")
    parser.add_argument("--runs-file", type=pathlib.Path, default=None, help="Offline JSON map of workflow_file -> runs[]")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--now", default=None, help="Override UTC ISO timestamp for deterministic testing")
    parser.add_argument("--output-json", type=pathlib.Path, default=None)
    parser.add_argument("--output-md", type=pathlib.Path, default=None)
    parser.add_argument("--fail-on-unhealthy", action="store_true")
    args = parser.parse_args(argv)

    runs_by_file = None
    if args.runs_file is not None:
        runs_by_file = json.loads(args.runs_file.read_text(encoding="utf-8"))

    now = _parse_iso_utc(args.now) if args.now else _utc_now()
    report = build_report(
        workflows_dir=args.workflows_dir,
        repo=args.repo,
        runs_by_file=runs_by_file,
        limit=args.limit,
        now=now,
    )
    md = render_markdown(report)

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(md, encoding="utf-8")

    print(json.dumps({"all_healthy": report["all_healthy"], "summary": report["summary"], "unhealthy_workflows": report["unhealthy_workflows"]}, ensure_ascii=False))
    if args.fail_on_unhealthy and not report["all_healthy"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
