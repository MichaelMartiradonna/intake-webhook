"""End-to-end unit tests for pipeline/onboarding_runner.py using real Cutover validate.py."""

from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import onboarding_runner as runner


class OnboardingPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cutover_dir = runner.discover_cutover_dir()

    def test_pass_reviewed_csv_runs_cutover_hubspot_dry_run_and_writes_email(self):
        filename, csv_text = runner.load_sample_csv(self.cutover_dir, "reviewed")
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp)
            code, result = runner.run_onboarding_pipeline(
                customer_name="Lakeside Property Group",
                customer_email="ops@example.com",
                dataset_name=filename,
                csv_text=csv_text,
                cutover_dir=self.cutover_dir,
                runs_root=runs_root,
                hubspot_dry_run=True,
                zendesk_local_only=True,
            )
            self.assertEqual(code, 201)
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(result["cutover_exit_code"], 0)
            self.assertEqual(result["reject_count"], 0)
            self.assertEqual(result["hubspot"]["expected_total"], 200)
            self.assertEqual(result["hubspot"]["verdict"], "DRY-RUN PASS")
            self.assertEqual(
                result["hubspot"]["expected_statuses"],
                {"active": 109, "notice": 44, "vacant": 47},
            )
            # Returned artifact paths must be relative (no C:/Users/... leak)
            self.assertNotIn(":/", result["email_artifact"])
            email_file = runs_root / result["run_id"] / "emails" / "onboarding_complete_email.md"
            self.assertTrue(email_file.is_file())
            self.assertIn("200 records verified", email_file.read_text(encoding="utf-8"))
            if runner.validate_supports_html_report(
                runner.discover_cutover_python(self.cutover_dir), self.cutover_dir
            ):
                self.assertIsNotNone(result["scorecard_html"])
                scorecard = runs_root / result["run_id"] / "stage1" / "scorecard.html"
                self.assertTrue(scorecard.is_file())
                self.assertIn("Ready for mapping", scorecard.read_text(encoding="utf-8"))

    def test_reject_messy_csv_blocks_hubspot_creates_json_fallback_ticket_and_fix_email(self):
        filename, csv_text = runner.load_sample_csv(self.cutover_dir, "messy")
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp)
            code, result = runner.run_onboarding_pipeline(
                customer_name="Lakeside Property Group",
                customer_email="ops@example.com",
                dataset_name=filename,
                csv_text=csv_text,
                cutover_dir=self.cutover_dir,
                runs_root=runs_root,
                hubspot_dry_run=True,
                zendesk_local_only=True,
            )
            self.assertEqual(code, 422)
            self.assertEqual(result["status"], "rejected")
            self.assertEqual(result["cutover_exit_code"], 1)
            self.assertEqual(result["reject_count"], 12)
            self.assertFalse(result["hubspot"]["pushed"])
            self.assertEqual(result["ticket"]["mode"], "local_json_fallback")
            self.assertNotIn(":/", result["ticket"]["fallback_file"])

            fallback_file = runs_root / result["run_id"] / "zendesk_fallback" / f"ticket_{result['run_id']}.json"
            self.assertTrue(fallback_file.is_file())
            ticket_doc = json.loads(fallback_file.read_text(encoding="utf-8"))
            self.assertEqual(ticket_doc["reject_count"], 12)
            self.assertIn("No records were pushed to HubSpot", ticket_doc["ticket"]["comment"]["body"])

            email_file = runs_root / result["run_id"] / "emails" / "fix_request_email.md"
            self.assertTrue(email_file.is_file())
            email_text = email_file.read_text(encoding="utf-8")
            self.assertIn("12 Data Issue(s)", email_text)
            for rejection in result["rejections"]:
                self.assertIn(rejection["rule"], email_text)
            if runner.validate_supports_html_report(
                runner.discover_cutover_python(self.cutover_dir), self.cutover_dir
            ):
                self.assertIsNotNone(result["scorecard_html"])
                scorecard = runs_root / result["run_id"] / "stage1" / "scorecard.html"
                self.assertTrue(scorecard.is_file())
                self.assertIn("Not ready", scorecard.read_text(encoding="utf-8"))

    def test_reject_uses_live_zendesk_creator_when_env_configured(self):
        filename, csv_text = runner.load_sample_csv(self.cutover_dir, "messy")
        captured: list[dict] = []

        def fake_zendesk(subdomain: str, email: str, token: str, payload: dict) -> dict:
            captured.append({"subdomain": subdomain, "email": email, "payload": payload})
            return {"mode": "zendesk_live", "ticket_id": 42, "status": "new", "subject": payload["subject"]}

        old_env = {k: os.environ.get(k) for k in ("ZENDESK_SUBDOMAIN", "ZENDESK_EMAIL", "ZENDESK_API_TOKEN")}
        os.environ["ZENDESK_SUBDOMAIN"] = "example-sandbox"
        os.environ["ZENDESK_EMAIL"] = "agent@example.com"
        os.environ["ZENDESK_API_TOKEN"] = "fake-token"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                code, result = runner.run_onboarding_pipeline(
                    customer_name="Acme PM",
                    customer_email="ops@example.com",
                    dataset_name=filename,
                    csv_text=csv_text,
                    cutover_dir=self.cutover_dir,
                    runs_root=Path(tmp),
                    hubspot_dry_run=True,
                    zendesk_local_only=False,
                    zendesk_creator=fake_zendesk,
                )
                self.assertEqual(code, 422)
                self.assertEqual(result["ticket"]["mode"], "zendesk_live")
                self.assertEqual(result["ticket"]["ticket_id"], 42)
                self.assertEqual(len(captured), 1)
                self.assertIn("Total blocking faults: 12", captured[0]["payload"]["comment"]["body"])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_refuses_non_loopback_bind_without_runner_token(self):
        old_tok = os.environ.pop("ONBOARDING_RUNNER_TOKEN", None)
        try:
            code = runner.main(["--serve", "--host", "0.0.0.0", "--port", "0"])
            self.assertEqual(code, 2)
        finally:
            if old_tok is not None:
                os.environ["ONBOARDING_RUNNER_TOKEN"] = old_tok

    def test_runner_token_enforced_on_http_run_endpoint(self):
        handler = runner.make_handler(self.cutover_dir, "http://127.0.0.1:5678/webhook/onboarding", True, runner_token="secret-xyz")
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/run",
                data=json.dumps({"customer_name": "A", "customer_email": "a@example.com", "sample": "messy"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            try:
                self.assertEqual(ctx.exception.code, 401)
            finally:
                ctx.exception.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
