"""Zero-to-Live Onboarding Pipeline Runner (Cutover validation -> HubSpot API / Zendesk + JSON fallback).

Runs real Cutover `validate.py` on an incoming onboarding CSV export:
- Exit 0 (PASS): runs `destinations/hubspot/push_hubspot.py` (live if HUBSPOT_ACCESS_TOKEN is set,
  otherwise `--dry-run`), attaches Cutover's HTML readiness scorecard if available, and writes
  a local customer confirmation email artifact (no SMTP server).
- Exit 1 (REJECT): parses every failed row/rule from `rejects.csv`, creates a live Zendesk ticket
  when Zendesk credentials are configured OR writes a structured local JSON fallback ticket
  (so the repo stays 100% runnable after the Zendesk trial ends), and writes a local fix-request
  email artifact listing every failed field.
- Any other exit code or timeout: fails closed (HTTP 500/504) and never pushes to HubSpot.

Security:
- Defaults to binding on `127.0.0.1` (loopback only).
- Refuses to bind on a non-loopback address unless `ONBOARDING_RUNNER_TOKEN` is set; when set,
  `POST /run` requires a matching `X-Runner-Token` header.
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import hmac
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable


REPO_ROOT = Path(__file__).resolve().parent.parent
RUNS_DIR = REPO_ROOT / "runs"
FORM_PATH = Path(__file__).resolve().parent / "intake-form.html"
MAX_REQUEST_BYTES = 5 * 1024 * 1024  # 5 MiB cap on incoming JSON/CSV payloads
SUBPROCESS_TIMEOUT_SECONDS = 45      # 2 subprocesses max <= 90s (well under n8n's 120s)


def _display_path(path: Path | None, runs_root: Path) -> str | None:
    """Return a repo-relative POSIX path so local machine paths (e.g. C:/Users/...) are never leaked."""
    if path is None:
        return None
    for base in (REPO_ROOT, runs_root.parent, runs_root):
        try:
            return path.resolve().relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
    return path.name


def discover_cutover_dir(explicit: str | None = None) -> Path:
    """Locate the sibling Cutover directory (prefers explicit arg / env var, then Cutover-ag, then Cutover)."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_dir = os.environ.get("CUTOVER_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    desktop = REPO_ROOT.parent
    # Prefer a Cutover checkout that already supports --report-html when auto-discovering
    candidates.extend(
        [
            desktop / "Project Cutover",
            desktop / "Project Cutover-ag",
            desktop / "cutover",
        ]
    )
    for path in candidates:
        if (path / "validate.py").is_file():
            return path.resolve()
    raise FileNotFoundError(
        "Could not locate Cutover (validate.py). Set CUTOVER_DIR or pass --cutover-dir."
    )


def discover_cutover_python(cutover_dir: Path) -> str:
    """Find a Python interpreter that has PyYAML installed for running Cutover validate.py."""
    env_py = os.environ.get("CUTOVER_PYTHON", "").strip()
    candidates = []
    if env_py:
        candidates.append(Path(env_py))
    candidates.extend(
        [
            cutover_dir / ".venv" / "Scripts" / "python.exe",
            cutover_dir / ".venv" / "bin" / "python",
            cutover_dir.parent / "Project Cutover" / ".venv" / "Scripts" / "python.exe",
            cutover_dir.parent / "Project Cutover" / ".venv" / "bin" / "python",
            Path(sys.executable),
        ]
    )
    for py in candidates:
        if py.is_file():
            try:
                probe = subprocess.run(
                    [str(py), "-c", "import yaml"],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if probe.returncode == 0:
                    return str(py)
            except OSError:
                continue
    return sys.executable


def validate_supports_html_report(python_exe: str, cutover_dir: Path) -> bool:
    """Detect whether the `--report-html` flag is supported by validate.py."""
    try:
        proc = subprocess.run(
            [python_exe, str(cutover_dir / "validate.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return "--report-html" in (proc.stdout + proc.stderr)
    except OSError:
        return False


def parse_rejects_csv(rejects_path: Path) -> list[dict[str, str]]:
    if not rejects_path.is_file():
        return []
    with rejects_path.open("r", encoding="utf-8", newline="") as handle:
        return [
            {
                "row": str(row.get("row", "")),
                "rule": str(row.get("rule", "")),
                "why": str(row.get("why", "")),
            }
            for row in csv.DictReader(handle)
        ]


def read_sha256_sidecar(clean_csv: Path) -> str:
    sidecar = clean_csv.with_name(clean_csv.name + ".sha256")
    if not sidecar.is_file():
        return ""
    first = sidecar.read_text(encoding="ascii", errors="replace").strip().split()
    return first[0] if first else ""


def zendesk_http_create_ticket(
    subdomain: str,
    email: str,
    api_token: str,
    ticket_payload: dict,
) -> dict:
    url = f"https://{subdomain}.zendesk.com/api/v2/tickets.json"
    creds = base64.b64encode(f"{email}/token:{api_token}".encode("utf-8")).decode("ascii")
    headers = {
        "Authorization": f"Basic {creds}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    data = json.dumps({"ticket": ticket_payload}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError("Zendesk API returned a non-object JSON payload.")
        ticket = body.get("ticket") if isinstance(body.get("ticket"), dict) else {}
        ticket_id = ticket.get("id")
        return {
            "mode": "zendesk_live",
            "ticket_id": ticket_id,
            "status": ticket.get("status", "new"),
            "subject": ticket.get("subject", ticket_payload["subject"]),
        }


def create_reject_ticket(
    run_dir: Path,
    run_id: str,
    customer_name: str,
    customer_email: str,
    dataset_name: str,
    rejections: list[dict[str, str]],
    zendesk_local_only: bool = False,
    zendesk_creator: Callable[[str, str, str, dict], dict] = zendesk_http_create_ticket,
) -> dict:
    """Create a live Zendesk ticket if credentials are configured, else write a local JSON fallback ticket."""
    bullet_lines = [
        f"- Row {item['row']} [{item['rule']}]: {item['why']}" for item in rejections
    ]
    comment_body = "\n".join(
        [
            f"Cutover validation rejected onboarding export `{dataset_name}` for {customer_name} ({customer_email}).",
            f"Run ID: {run_id}",
            f"Total blocking faults: {len(rejections)}",
            "",
            "Failed rows and rules (fix every item and re-submit):",
            *bullet_lines,
            "",
            "No records were pushed to HubSpot (fail-closed).",
        ]
    )
    ticket_payload = {
        "subject": f"[Cutover Reject] {customer_name} — {len(rejections)} fault(s) in {dataset_name}",
        "priority": "high" if len(rejections) >= 5 else "normal",
        "type": "problem",
        "tags": ["cutover-reject", "onboarding", "data-migration"],
        "comment": {"body": comment_body},
    }

    subdomain = os.environ.get("ZENDESK_SUBDOMAIN", "").strip()
    zd_email = os.environ.get("ZENDESK_EMAIL", "").strip()
    zd_token = os.environ.get("ZENDESK_API_TOKEN", "").strip()

    live_error = None
    if not zendesk_local_only and subdomain and zd_email and zd_token:
        try:
            live_result = zendesk_creator(subdomain, zd_email, zd_token, ticket_payload)
            # Also save a sanitized local receipt (without subdomain/secrets) for audit traceability.
            receipt_dir = run_dir / "zendesk_fallback"
            receipt_dir.mkdir(parents=True, exist_ok=True)
            receipt_path = receipt_dir / f"ticket_{run_id}.json"
            receipt_path.write_text(
                json.dumps(
                    {
                        "mode": "zendesk_live",
                        "run_id": run_id,
                        "ticket_id": live_result.get("ticket_id"),
                        "ticket_payload": ticket_payload,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            live_result["receipt_file"] = receipt_path.as_posix()
            return live_result
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as err:
            live_error = str(err)

    fallback_dir = run_dir / "zendesk_fallback"
    fallback_dir.mkdir(parents=True, exist_ok=True)
    fallback_path = fallback_dir / f"ticket_{run_id}.json"
    fallback_doc = {
        "mode": "local_json_fallback",
        "fallback_reason": (
            f"Live Zendesk call failed ({live_error}); fell back to local JSON ticket."
            if live_error
            else "Zendesk credentials not set (or local-only mode); wrote offline JSON ticket artifact."
        ),
        "run_id": run_id,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "customer": {"name": customer_name, "email": customer_email},
        "dataset_name": dataset_name,
        "reject_count": len(rejections),
        "ticket": ticket_payload,
    }
    fallback_path.write_text(json.dumps(fallback_doc, indent=2) + "\n", encoding="utf-8")
    return {
        "mode": "local_json_fallback",
        "ticket_id": f"LOCAL-{run_id}",
        "subject": ticket_payload["subject"],
        "fallback_file": fallback_path.as_posix(),
        "fallback_reason": fallback_doc["fallback_reason"],
    }


def write_pass_email_file(
    run_dir: Path,
    run_id: str,
    customer_name: str,
    customer_email: str,
    dataset_name: str,
    sha256: str,
    hubspot_summary: dict,
    scorecard_path: Path | None,
) -> Path:
    emails_dir = run_dir / "emails"
    emails_dir.mkdir(parents=True, exist_ok=True)
    email_path = emails_dir / "onboarding_complete_email.md"
    scorecard_line = (
        f"- Readiness Scorecard (HTML): `{scorecard_path.name}`"
        if scorecard_path and scorecard_path.is_file()
        else "- Readiness Scorecard (HTML): not generated (Cutover `--report-html` not enabled)"
    )
    lines = [
        f"To: {customer_name} <{customer_email}>",
        f"Subject: Onboarding Import Complete — {dataset_name} ({hubspot_summary['expected_total']} records verified)",
        f"Run-ID: {run_id}",
        "",
        f"Hi {customer_name},",
        "",
        f"Your onboarding file `{dataset_name}` passed all Cutover validation checks (0 faults) and was processed for HubSpot.",
        "",
        "## Load Summary",
        f"- Verified SHA-256: `{sha256}`",
        f"- HubSpot Mode: `{hubspot_summary['mode']}`",
        f"- Source Rows: {hubspot_summary['expected_total']}",
        f"- Created: {hubspot_summary['created']} | Updated (idempotent): {hubspot_summary['updated']} | Failed: {hubspot_summary['failed']}",
        f"- Verified Landed in HubSpot: {hubspot_summary['verified_total'] if hubspot_summary['verified_total'] is not None else 'n/a (dry-run)'}",
        f"- Verdict: `{hubspot_summary['verdict']}`",
        scorecard_line,
        "",
        "No SMTP server is used in this local pipeline; this file is the generated email artifact.",
        "",
    ]
    email_path.write_text("\n".join(lines), encoding="utf-8")
    return email_path


def write_reject_email_file(
    run_dir: Path,
    run_id: str,
    customer_name: str,
    customer_email: str,
    dataset_name: str,
    rejections: list[dict[str, str]],
    ticket_info: dict,
    scorecard_path: Path | None,
) -> Path:
    emails_dir = run_dir / "emails"
    emails_dir.mkdir(parents=True, exist_ok=True)
    email_path = emails_dir / "fix_request_email.md"
    lines = [
        f"To: {customer_name} <{customer_email}>",
        f"Subject: Action Required — {len(rejections)} Data Issue(s) Found in {dataset_name}",
        f"Run-ID: {run_id}",
        f"Ticket-Ref: {ticket_info.get('ticket_id')} ({ticket_info.get('mode')})",
        "",
        f"Hi {customer_name},",
        "",
        f"Cutover checked `{dataset_name}` and stopped before loading to HubSpot because {len(rejections)} issue(s) need review:",
        "",
        "| Row | Rule | Why |",
        "|---:|---|---|",
    ]
    for item in rejections:
        safe_why = item["why"].replace("|", "\\|")
        lines.append(f"| {item['row']} | `{item['rule']}` | {safe_why} |")
    lines.extend(
        [
            "",
            "Please fix the rows listed above and resubmit the corrected CSV.",
        ]
    )
    if scorecard_path and scorecard_path.is_file():
        lines.append(f"Attached Readiness Scorecard: `{scorecard_path.as_posix()}`")
    lines.extend(
        [
            "",
            "No SMTP server is used in this local pipeline; this file is the generated email artifact.",
            "",
        ]
    )
    email_path.write_text("\n".join(lines), encoding="utf-8")
    return email_path


def run_onboarding_pipeline(
    *,
    customer_name: str,
    customer_email: str,
    dataset_name: str,
    csv_text: str,
    cutover_dir: Path | None = None,
    runs_root: Path = RUNS_DIR,
    hubspot_dry_run: bool | None = None,
    hubspot_setup_properties: bool = False,
    zendesk_local_only: bool = False,
    zendesk_creator: Callable[[str, str, str, dict], dict] = zendesk_http_create_ticket,
    source_tag: str | None = None,
) -> tuple[int, dict]:
    """Execute the end-to-end onboarding pipeline for one submitted CSV.

    Returns (http_status_code, structured_result_dict).
    """
    resolved_cutover = cutover_dir.resolve() if cutover_dir else discover_cutover_dir()
    cutover_python = discover_cutover_python(resolved_cutover)

    today_str = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    run_id = f"ONB-{today_str}-{secrets.token_hex(4)}"
    run_dir = runs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", dataset_name).strip("_") or "upload.csv"
    staged_csv = run_dir / safe_name
    staged_csv.write_bytes(csv_text.encode("utf-8"))

    stage1_dir = run_dir / "stage1"
    rules_path = resolved_cutover / "rules" / "tenants.yaml"

    cmd = [
        cutover_python,
        str(resolved_cutover / "validate.py"),
        str(staged_csv),
        "--rules",
        str(rules_path),
        "--out",
        str(stage1_dir),
    ]
    scorecard_target = stage1_dir / "scorecard.html"
    scorecard_path: Path | None = None
    if validate_supports_html_report(cutover_python, resolved_cutover):
        cmd.extend(["--report-html", str(scorecard_target)])

    try:
        val_proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT_SECONDS, check=False
        )
    except subprocess.TimeoutExpired:
        return 504, {
            "status": "error",
            "run_id": run_id,
            "cutover_exit_code": None,
            "message": f"Cutover validation timed out after {SUBPROCESS_TIMEOUT_SECONDS}s.",
            "run_dir": _display_path(run_dir, runs_root),
        }

    # Check if scorecard.html was generated (written on both exit 0 and exit 1 when --report-html is available)
    if scorecard_target.is_file():
        scorecard_path = scorecard_target
    elif stage1_dir.is_dir():
        html_candidates = sorted(stage1_dir.glob("*.html"))
        if html_candidates:
            scorecard_path = html_candidates[0]

    if val_proc.returncode == 1:
        rejections = parse_rejects_csv(stage1_dir / "rejects.csv")
        ticket_info = create_reject_ticket(
            run_dir=run_dir,
            run_id=run_id,
            customer_name=customer_name,
            customer_email=customer_email,
            dataset_name=dataset_name,
            rejections=rejections,
            zendesk_local_only=zendesk_local_only,
            zendesk_creator=zendesk_creator,
        )
        if ticket_info.get("fallback_file"):
            ticket_info["fallback_file"] = _display_path(Path(ticket_info["fallback_file"]), runs_root)
        if ticket_info.get("receipt_file"):
            ticket_info["receipt_file"] = _display_path(Path(ticket_info["receipt_file"]), runs_root)
        email_path = write_reject_email_file(
            run_dir=run_dir,
            run_id=run_id,
            customer_name=customer_name,
            customer_email=customer_email,
            dataset_name=dataset_name,
            rejections=rejections,
            ticket_info=ticket_info,
            scorecard_path=scorecard_path,
        )
        result = {
            "status": "rejected",
            "run_id": run_id,
            "customer_name": customer_name,
            "customer_email": customer_email,
            "dataset_name": dataset_name,
            "cutover_exit_code": 1,
            "reject_count": len(rejections),
            "rejections": rejections,
            "hubspot": {"pushed": False, "reason": "Blocked by Cutover fail-closed gate (exit 1)."},
            "ticket": ticket_info,
            "email_artifact": _display_path(email_path, runs_root),
            "scorecard_html": _display_path(scorecard_path, runs_root),
            "run_dir": _display_path(run_dir, runs_root),
        }
        (run_dir / "pipeline_result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return 422, result

    # Strictly require exit 0 before touching HubSpot (fail closed on exit 2 or any unexpected code)
    if val_proc.returncode != 0:
        return 500, {
            "status": "error",
            "run_id": run_id,
            "cutover_exit_code": val_proc.returncode,
            "message": f"Cutover exited unexpectedly with code {val_proc.returncode}; nothing pushed to HubSpot.",
            "stderr": val_proc.stderr.strip(),
            "run_dir": _display_path(run_dir, runs_root),
        }

    # Exit 0 -> PASS: push validated clean.csv via A2 HubSpot destination
    clean_csv = stage1_dir / "clean.csv"
    sha256 = read_sha256_sidecar(clean_csv)
    hubspot_script = resolved_cutover / "destinations" / "hubspot" / "push_hubspot.py"
    if not hubspot_script.is_file():
        # Fallback to sibling Project Cutover-ag if CUTOVER_DIR pointed at main tree without ag branch
        alt = resolved_cutover.parent / "Project Cutover-ag" / "destinations" / "hubspot" / "push_hubspot.py"
        if alt.is_file():
            hubspot_script = alt
        else:
            return 500, {
                "status": "error",
                "run_id": run_id,
                "cutover_exit_code": 0,
                "message": f"HubSpot destination script not found at {hubspot_script}.",
            }

    hs_out_dir = run_dir / "hubspot"
    has_token = bool(os.environ.get("HUBSPOT_ACCESS_TOKEN", "").strip())
    use_dry_run = (not has_token) if hubspot_dry_run is None else hubspot_dry_run

    hs_cmd = [
        sys.executable,
        str(hubspot_script),
        str(clean_csv),
        "--out",
        str(hs_out_dir),
        "--profile",
        "tenants",
        "--source-tag",
        source_tag or f"onboarding-{run_id.lower()}",
    ]
    if use_dry_run:
        hs_cmd.append("--dry-run")
    elif hubspot_setup_properties:
        hs_cmd.append("--setup-properties")

    try:
        hs_proc = subprocess.run(
            hs_cmd, capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT_SECONDS, check=False
        )
    except subprocess.TimeoutExpired:
        return 504, {
            "status": "hubspot_failed",
            "run_id": run_id,
            "cutover_exit_code": 0,
            "message": f"HubSpot destination push timed out after {SUBPROCESS_TIMEOUT_SECONDS}s.",
            "run_dir": _display_path(run_dir, runs_root),
        }

    hs_summary_path = hs_out_dir / "hubspot_summary.json"
    hs_summary = (
        json.loads(hs_summary_path.read_text(encoding="utf-8"))
        if hs_summary_path.is_file()
        else {
            "mode": "dry-run" if use_dry_run else "live",
            "expected_total": 0,
            "created": 0,
            "updated": 0,
            "failed": 0,
            "verified_total": None,
            "verdict": "ERROR",
            "stderr": hs_proc.stderr.strip(),
        }
    )
    if isinstance(hs_summary, dict) and hs_summary.get("source_csv"):
        hs_summary["source_csv"] = _display_path(Path(hs_summary["source_csv"]), runs_root)

    if hs_proc.returncode != 0:
        result = {
            "status": "hubspot_failed",
            "run_id": run_id,
            "customer_name": customer_name,
            "customer_email": customer_email,
            "dataset_name": dataset_name,
            "cutover_exit_code": 0,
            "hubspot_exit_code": hs_proc.returncode,
            "sha256": sha256,
            "hubspot": hs_summary,
            "stderr": hs_proc.stderr.strip(),
            "scorecard_html": _display_path(scorecard_path, runs_root),
            "run_dir": _display_path(run_dir, runs_root),
        }
        (run_dir / "pipeline_result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return 502, result

    email_path = write_pass_email_file(
        run_dir=run_dir,
        run_id=run_id,
        customer_name=customer_name,
        customer_email=customer_email,
        dataset_name=dataset_name,
        sha256=sha256,
        hubspot_summary=hs_summary,
        scorecard_path=scorecard_path,
    )
    result = {
        "status": "accepted",
        "run_id": run_id,
        "customer_name": customer_name,
        "customer_email": customer_email,
        "dataset_name": dataset_name,
        "cutover_exit_code": 0,
        "hubspot_exit_code": 0,
        "sha256": sha256,
        "reject_count": 0,
        "rejections": [],
        "hubspot": hs_summary,
        "email_artifact": _display_path(email_path, runs_root),
        "scorecard_html": _display_path(scorecard_path, runs_root),
        "run_dir": _display_path(run_dir, runs_root),
    }
    (run_dir / "pipeline_result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 201, result


def load_sample_csv(cutover_dir: Path, sample_key: str) -> tuple[str, str]:
    mapping = {
        "reviewed": ("tenants_appfolio_200_reviewed.csv", cutover_dir / "data" / "examples" / "tenants_appfolio_200_reviewed.csv"),
        "messy": ("tenants_appfolio_200.csv", cutover_dir / "data" / "examples" / "tenants_appfolio_200.csv"),
    }
    if sample_key not in mapping:
        raise ValueError(f"Unknown sample {sample_key!r}; expected 'reviewed' or 'messy'.")
    filename, path = mapping[sample_key]
    return filename, path.read_text(encoding="utf-8")


def make_handler(
    cutover_dir: Path,
    n8n_webhook_url: str,
    default_dry_run: bool | None,
    runner_token: str = "",
):
    class OnboardingHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            sys.stderr.write(f"[onboarding-runner] {format % args}\n")

        def _send_json(self, code: int, payload: dict) -> None:
            raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "runner_auth_enabled": bool(runner_token),
                        "hubspot_token_configured": bool(os.environ.get("HUBSPOT_ACCESS_TOKEN", "").strip()),
                        "zendesk_configured": all(
                            os.environ.get(k, "").strip()
                            for k in ("ZENDESK_SUBDOMAIN", "ZENDESK_EMAIL", "ZENDESK_API_TOKEN")
                        ),
                    },
                )
                return

            if self.path in ("/", "/index.html"):
                if not FORM_PATH.is_file():
                    self._send_json(404, {"error": "intake-form.html not found"})
                    return
                html = FORM_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if self.path in ("/sample/reviewed", "/sample/messy"):
                key = self.path.rsplit("/", 1)[-1]
                filename, csv_text = load_sample_csv(cutover_dir, key)
                self._send_json(200, {"dataset_name": filename, "csv_text": csv_text})
                return

            self._send_json(404, {"error": f"Not found: {self.path}"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"status": "error", "message": "Content-Length must be an integer."})
                return
            if length < 0 or length > MAX_REQUEST_BYTES:
                self._send_json(
                    413,
                    {"status": "error", "message": f"Payload size must be 0..{MAX_REQUEST_BYTES} bytes."},
                )
                return
            raw_body = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"status": "error", "message": "Request body must be valid JSON."})
                return
            if not isinstance(body, dict):
                self._send_json(400, {"status": "error", "message": "Request body must be a JSON object."})
                return

            if self.path == "/submit-via-n8n":
                # Proxy browser form POST to local n8n webhook so the browser stays same-origin.
                req = urllib.request.Request(
                    n8n_webhook_url,
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        self._send_json(resp.status, data)
                except urllib.error.HTTPError as err:
                    text = err.read().decode("utf-8", errors="replace")
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        parsed = {"status": "error", "message": text}
                    self._send_json(err.code, parsed)
                except urllib.error.URLError as err:
                    self._send_json(502, {"status": "error", "message": f"Cannot reach n8n webhook: {err}"})
                return

            if self.path != "/run":
                self._send_json(404, {"error": f"Not found: {self.path}"})
                return

            if runner_token:
                supplied = self.headers.get("X-Runner-Token", "")
                if not hmac.compare_digest(supplied, runner_token):
                    self._send_json(
                        401,
                        {"status": "unauthorized", "message": "Missing or invalid X-Runner-Token header."},
                    )
                    return

            customer_name = str(body.get("customer_name", "")).strip()
            customer_email = str(body.get("customer_email", "")).strip()
            dataset_name = str(body.get("dataset_name", "tenants.csv")).strip()
            csv_text = body.get("csv_text")
            sample = body.get("sample")

            if not csv_text and sample in ("reviewed", "messy"):
                dataset_name, csv_text = load_sample_csv(cutover_dir, sample)

            if not customer_name or not customer_email or not isinstance(csv_text, str) or not csv_text.strip():
                self._send_json(
                    400,
                    {
                        "status": "error",
                        "message": "customer_name, customer_email, and csv_text (or sample: 'reviewed'|'messy') are required.",
                    },
                )
                return

            dry_run_override = body.get("hubspot_dry_run", default_dry_run)
            source_tag = body.get("source_tag")
            code, result = run_onboarding_pipeline(
                customer_name=customer_name,
                customer_email=customer_email,
                dataset_name=dataset_name,
                csv_text=csv_text,
                cutover_dir=cutover_dir,
                hubspot_dry_run=dry_run_override,
                hubspot_setup_properties=bool(body.get("setup_properties", False)),
                zendesk_local_only=bool(body.get("zendesk_local_only", False)),
                source_tag=str(source_tag) if source_tag else None,
            )
            self._send_json(code, result)

    return OnboardingHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="Run HTTP bridge + local intake form server.")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for --serve (default: 127.0.0.1 loopback; non-loopback requires ONBOARDING_RUNNER_TOKEN).",
    )
    parser.add_argument("--port", type=int, default=8787, help="Port for --serve (default: 8787).")
    parser.add_argument("--n8n-webhook", default="http://127.0.0.1:5678/webhook/onboarding", help="n8n webhook URL used by the browser form.")
    parser.add_argument("--cutover-dir", help="Path to Cutover repository containing validate.py.")
    parser.add_argument("--csv", type=Path, help="CLI mode: path to CSV file to validate and route.")
    parser.add_argument("--customer-name", default="Demo Property Group", help="CLI mode: customer name.")
    parser.add_argument("--customer-email", default="onboarding@example.com", help="CLI mode: customer email.")
    parser.add_argument("--dry-run", action="store_true", help="Force HubSpot dry-run mode.")
    parser.add_argument("--setup-properties", action="store_true", help="Create HubSpot custom properties on live push.")
    parser.add_argument("--zendesk-local-only", action="store_true", help="Force local JSON fallback instead of live Zendesk.")
    args = parser.parse_args(argv)

    cutover_dir = discover_cutover_dir(args.cutover_dir)

    if args.serve:
        runner_token = os.environ.get("ONBOARDING_RUNNER_TOKEN", "").strip()
        if args.host not in ("127.0.0.1", "localhost", "::1") and not runner_token:
            print(
                "Refusing to bind non-loopback host without ONBOARDING_RUNNER_TOKEN set. "
                "Export ONBOARDING_RUNNER_TOKEN (and pass the same value to n8n) or bind to 127.0.0.1.",
                file=sys.stderr,
            )
            return 2
        handler_cls = make_handler(
            cutover_dir, args.n8n_webhook, True if args.dry_run else None, runner_token=runner_token
        )
        server = http.server.ThreadingHTTPServer((args.host, args.port), handler_cls)
        print(
            f"Onboarding runner listening on http://{args.host}:{args.port}/ "
            f"(auth={'enabled' if runner_token else 'loopback-only'}, n8n={args.n8n_webhook})",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.server_close()
        return 0

    if not args.csv:
        parser.error("Provide --serve or --csv <path>.")

    code, result = run_onboarding_pipeline(
        customer_name=args.customer_name,
        customer_email=args.customer_email,
        dataset_name=args.csv.name,
        csv_text=args.csv.read_text(encoding="utf-8"),
        cutover_dir=cutover_dir,
        hubspot_dry_run=True if args.dry_run else None,
        hubspot_setup_properties=args.setup_properties,
        zendesk_local_only=args.zendesk_local_only,
    )
    print(json.dumps(result, indent=2))
    return 0 if code == 201 else 1


if __name__ == "__main__":
    sys.exit(main())
