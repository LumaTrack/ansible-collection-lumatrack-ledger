"""Unit tests for the reporting logic behind the LumaTrack callback plugin.

These import no Ansible: the callback plugin is a thin shell over
`lumatrack_reporter`, so slug resolution, payload construction and the HTTP
call are testable with the standard library alone. Run them with any Python
3.9+:

    python3 -m unittest discover -s integrations/ansible/tests -v

The HTTP tests run against a real stub server on a loopback port rather than
a mocked urlopen, so the request line, headers and body are asserted as they
go over the socket.
"""

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "module_utils"))

import lumatrack_reporter as reporter  # noqa: E402


class StubHandler(BaseHTTPRequestHandler):
    """Records what it received; answers with whatever the test queued."""

    def do_POST(self):  # noqa: N802 (BaseHTTPRequestHandler's interface)
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode("utf-8")
        self.server.requests.append(
            {
                "path": self.path,
                "headers": dict(self.headers),
                "body": json.loads(body) if body else None,
            }
        )
        code, payload = self.server.reply
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


class StubServerMixin:
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), StubHandler)
        self.server.requests = []
        self.server.reply = (201, {"run": {"id": "run_abc", "held": False}})
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class ParseMappingTests(unittest.TestCase):
    def test_parses_comma_separated_pairs(self):
        self.assertEqual(
            reporter.parse_mapping("site.yml=os-patching,backup.yml=nightly-backup"),
            {"site.yml": "os-patching", "backup.yml": "nightly-backup"},
        )

    def test_tolerates_whitespace_and_blank_entries(self):
        self.assertEqual(
            reporter.parse_mapping(" site.yml = os-patching , , backup.yml=nightly "),
            {"site.yml": "os-patching", "backup.yml": "nightly"},
        )

    def test_empty_input_is_an_empty_mapping(self):
        self.assertEqual(reporter.parse_mapping(""), {})
        self.assertEqual(reporter.parse_mapping(None), {})

    def test_entry_without_an_equals_sign_is_skipped(self):
        self.assertEqual(reporter.parse_mapping("nonsense,a=b"), {"a": "b"})

    def test_parses_a_wrapped_ansible_cfg_value(self):
        """configparser joins indented continuation lines with newlines, so a
        wrapped `automation_map` arrives with a leading newline and embedded
        ones. The README documents that form; this is what it produces."""
        wrapped = "\nsite.yml=os-patching,\nbackup.yml=nightly-backup,\ncis.yml=cis-hardening"
        self.assertEqual(
            reporter.parse_mapping(wrapped),
            {
                "site.yml": "os-patching",
                "backup.yml": "nightly-backup",
                "cis.yml": "cis-hardening",
            },
        )


class ResolveSlugTests(unittest.TestCase):
    def test_explicit_slug_wins_over_everything(self):
        slug = reporter.resolve_slug(
            "/etc/ansible/site.yml",
            explicit="forced-slug",
            mapping={"site.yml": "mapped-slug"},
        )
        self.assertEqual(slug, "forced-slug")

    def test_mapping_matches_on_the_file_name(self):
        slug = reporter.resolve_slug("/opt/playbooks/site.yml", mapping={"site.yml": "os-patching"})
        self.assertEqual(slug, "os-patching")

    def test_mapping_also_matches_on_the_stem(self):
        slug = reporter.resolve_slug("/opt/playbooks/site.yml", mapping={"site": "os-patching"})
        self.assertEqual(slug, "os-patching")

    def test_mapping_also_matches_the_full_path(self):
        slug = reporter.resolve_slug(
            "/opt/playbooks/site.yml", mapping={"/opt/playbooks/site.yml": "os-patching"}
        )
        self.assertEqual(slug, "os-patching")

    def test_falls_back_to_the_slugified_file_stem(self):
        self.assertEqual(reporter.resolve_slug("/opt/playbooks/Patch Windows.yml"), "patch-windows")
        self.assertEqual(reporter.resolve_slug("nightly_backup.yaml"), "nightly-backup")

    def test_unknown_playbook_yields_an_empty_slug(self):
        self.assertEqual(reporter.resolve_slug(""), "")
        self.assertEqual(reporter.resolve_slug(None), "")


class StatusTests(unittest.TestCase):
    def test_clean_run_is_success(self):
        self.assertEqual(reporter.status_from_counts(failures=0, unreachable=0), "success")

    def test_failed_task_is_failure(self):
        self.assertEqual(reporter.status_from_counts(failures=2, unreachable=0), "failure")

    def test_unreachable_host_is_failure(self):
        """A host Ansible could not reach did not do the work, so the run did
        not save what it claims to save."""
        self.assertEqual(reporter.status_from_counts(failures=0, unreachable=1), "failure")


class BuildPayloadTests(unittest.TestCase):
    def test_minimal_payload_carries_slug_status_and_source(self):
        payload = reporter.build_payload(slug="os-patching", status="success")
        self.assertEqual(payload["automation"], "os-patching")
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["source"], "ansible")

    def test_optional_fields_are_omitted_when_unset(self):
        payload = reporter.build_payload(slug="os-patching", status="success")
        for field in ["duration_seconds", "units", "external_id", "failure_reason", "metadata"]:
            self.assertNotIn(field, payload)

    def test_optional_fields_are_included_when_given(self):
        payload = reporter.build_payload(
            slug="os-patching",
            status="failure",
            duration_seconds=142,
            units=240,
            external_id="tower-job-99412",
            failure_reason="unreachable",
            metadata={"hosts": 240},
        )
        self.assertEqual(payload["duration_seconds"], 142)
        self.assertEqual(payload["units"], 240)
        self.assertEqual(payload["external_id"], "tower-job-99412")
        self.assertEqual(payload["failure_reason"], "unreachable")
        self.assertEqual(payload["metadata"], {"hosts": 240})

    def test_duration_is_rounded_to_a_whole_second(self):
        """The API's duration_seconds is an integer."""
        payload = reporter.build_payload(slug="a", status="success", duration_seconds=1.6)
        self.assertEqual(payload["duration_seconds"], 2)
        self.assertIsInstance(payload["duration_seconds"], int)

    def test_negative_duration_is_dropped_rather_than_sent(self):
        payload = reporter.build_payload(slug="a", status="success", duration_seconds=-1)
        self.assertNotIn("duration_seconds", payload)

    def test_failure_reason_is_truncated_to_the_api_limit(self):
        payload = reporter.build_payload(slug="a", status="failure", failure_reason="x" * 500)
        self.assertEqual(len(payload["failure_reason"]), 200)

    def test_external_id_is_truncated_to_the_api_limit(self):
        payload = reporter.build_payload(slug="a", status="success", external_id="y" * 500)
        self.assertEqual(len(payload["external_id"]), 200)


class PostRunTests(StubServerMixin, unittest.TestCase):
    def test_posts_to_the_runs_endpoint_with_bearer_auth(self):
        result = reporter.post_run(
            self.base_url, "lmt_testkey", {"automation": "os-patching", "status": "success"}
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.status_code, 201)
        sent = self.server.requests[0]
        self.assertEqual(sent["path"], "/api/v1/runs")
        self.assertEqual(sent["headers"]["Authorization"], "Bearer lmt_testkey")
        self.assertEqual(sent["headers"]["Content-Type"], "application/json")
        self.assertEqual(sent["body"], {"automation": "os-patching", "status": "success"})

    def test_trailing_slash_on_the_base_url_does_not_double_up(self):
        reporter.post_run(self.base_url + "/", "k", {"automation": "a"})
        self.assertEqual(self.server.requests[0]["path"], "/api/v1/runs")

    def test_a_failed_run_reports_as_status_failure(self):
        reporter.post_run(self.base_url, "k", {"automation": "a", "status": "failure"})
        self.assertEqual(self.server.requests[0]["body"]["status"], "failure")

    def test_replay_200_is_treated_as_success(self):
        """200 means this external_id was already recorded. Nothing was
        double-counted, so it is not an error worth warning about."""
        self.server.reply = (200, {"run": {"id": "run_abc"}, "deduplicated": True})
        result = reporter.post_run(self.base_url, "k", {"automation": "a"})
        self.assertTrue(result.ok)
        self.assertTrue(result.deduplicated)

    def test_held_202_is_success_but_flagged(self):
        self.server.reply = (202, {"run": {"id": "run_abc", "held": True}})
        result = reporter.post_run(self.base_url, "k", {"automation": "a"})
        self.assertTrue(result.ok)
        self.assertTrue(result.held)

    def test_404_unknown_slug_is_reported_not_raised(self):
        self.server.reply = (404, {"error": "No automation matches that slug."})
        result = reporter.post_run(self.base_url, "k", {"automation": "nope"})
        self.assertFalse(result.ok)
        self.assertEqual(result.status_code, 404)
        self.assertIn("No automation matches", result.message)

    def test_connection_error_never_raises(self):
        """Telemetry must never take down the play it measures."""
        result = reporter.post_run("http://127.0.0.1:1", "k", {"automation": "a"}, timeout=1)
        self.assertFalse(result.ok)
        self.assertIsNone(result.status_code)
        self.assertTrue(result.message)

    def test_a_missing_key_is_reported_without_a_request(self):
        result = reporter.post_run("", "", {"automation": "a"})
        self.assertFalse(result.ok)
        self.assertEqual(self.server.requests, [])


class ResolveBaseUrlTests(unittest.TestCase):
    """Nearly every install reports to lumatrack.io, so an unset url means
    that rather than a configuration error. A custom host stays possible for
    anyone running LumaTrack on their own domain."""

    def test_unset_url_falls_back_to_the_hosted_service(self):
        self.assertEqual(reporter.resolve_base_url(None), "https://lumatrack.io")
        self.assertEqual(reporter.resolve_base_url(""), "https://lumatrack.io")
        self.assertEqual(reporter.resolve_base_url("   "), "https://lumatrack.io")

    def test_an_explicit_host_wins(self):
        self.assertEqual(
            reporter.resolve_base_url("https://ledger.acme.example"),
            "https://ledger.acme.example",
        )

    def test_trailing_slashes_and_padding_are_trimmed(self):
        self.assertEqual(
            reporter.resolve_base_url("  https://ledger.acme.example//  "),
            "https://ledger.acme.example",
        )


class ExternalIdTests(unittest.TestCase):
    def test_prefers_an_explicit_id(self):
        env = {"LUMATRACK_EXTERNAL_ID": "explicit-1", "AWX_JOB_ID": "99412"}
        self.assertEqual(reporter.resolve_external_id(env), "explicit-1")

    def test_falls_back_to_an_awx_job_id(self):
        """Under AWX/AAP the job id is the natural idempotency key: a retried
        job reports the same id and dedupes instead of double-counting."""
        self.assertEqual(reporter.resolve_external_id({"AWX_JOB_ID": "99412"}), "awx-99412")
        self.assertEqual(reporter.resolve_external_id({"JOB_ID": "77"}), "awx-77")

    def test_generates_a_unique_id_when_nothing_else_is_available(self):
        first = reporter.resolve_external_id({})
        second = reporter.resolve_external_id({})
        self.assertTrue(first)
        self.assertNotEqual(first, second)


if __name__ == "__main__":
    unittest.main()
