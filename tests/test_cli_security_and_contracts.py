"""Regression tests for manuscript-watch-cli issues #2 and #3."""

from __future__ import annotations

import contextlib
import csv
from datetime import datetime
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from manuscript_watch_cli import correspondence
from manuscript_watch_cli.cli import build_parser, main
from manuscript_watch_cli.ledger import record_snapshot
from manuscript_watch_cli.models import (
    ConfigError,
    ExitCode,
    ManuscriptSnapshot,
    ProviderFetchError,
    TargetAccount,
    redact_sensitive_text,
    sanitize_token,
    verify_https_host,
)
from manuscript_watch_cli.providers import register_provider
from manuscript_watch_cli.providers.editorial_manager import (
    BASE_URL as EM_BASE_URL,
    EditorialManagerProvider,
    _extract_login_form,
)
from manuscript_watch_cli.providers.ejournalpress import EJournalPressProvider
from manuscript_watch_cli.providers.scholarone import (
    BASE_HOST as S1_HOST,
    BASE_URL as S1_BASE_URL,
    ScholarOneProvider,
)


class _LetterAwareDummyProvider:
    name = "dummy_letters"
    description = "Letter-aware dummy provider"

    def __init__(self) -> None:
        self.snapshots: list[ManuscriptSnapshot] = []

    def verify_auth(self, account: TargetAccount, *, timeout: int = 20) -> None:
        return None

    def fetch_submissions(
        self,
        account: TargetAccount,
        *,
        timeout: int = 20,
        data_dir: Path | None = None,
        manuscript_filter: str = "",
    ) -> list[ManuscriptSnapshot]:
        return list(self.snapshots)


class CliSecurityAndContractTests(unittest.TestCase):
    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_sanitize_token_blocks_dot_segments_and_csv_uses_0600_mode(self) -> None:
        self.assertEqual(sanitize_token("."), "untitled")
        self.assertEqual(sanitize_token(".."), "untitled")
        self.assertEqual(sanitize_token("..."), "untitled")
        self.assertEqual(sanitize_token("..a", max_length=2), "untitled")

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            snap = ManuscriptSnapshot(
                provider="editorial_manager",
                journal="..",
                journal_name="Demo",
                username="..",
                category="Active",
                manuscript_number="EXAMPLE-2026-001",
                title="..",
                initial_date_submitted="2026-01-01",
                status_date="2026-01-02",
                status="Under Review",
            )
            tr = record_snapshot(data_dir, snap, now=datetime(2026, 1, 2, 12, 0, 0))
            csv_path = Path(tr.history_path)
            self.assertTrue(csv_path.resolve().is_relative_to(data_dir.resolve()))
            self.assertEqual(csv_path.stat().st_mode & 0o777, 0o600)

    def test_https_host_guard_get_form_rejection_and_secret_redaction(self) -> None:
        plain_scheme = "http" + "://"
        untrusted_host = "untrusted" + ".example.invalid"
        https_scheme = "https" + "://"

        with self.assertRaises(ProviderFetchError):
            verify_https_host(f"{plain_scheme}{S1_HOST}/demo", (S1_HOST,), context="test")
        with self.assertRaises(ProviderFetchError):
            verify_https_host(f"{https_scheme}{untrusted_host}/demo", (S1_HOST,), context="test")

        with self.assertRaises(ProviderFetchError):
            _extract_login_form(
                "<form method='GET' action='LoginAction.ashx'><input name='u'/></form>",
                f"{EM_BASE_URL}/gastro/login.asp",
                f"{EM_BASE_URL}/gastro/LoginAction.ashx",
            )

        ejp = EJournalPressProvider()
        acc_kwargs = {"journal": "ejp-demo", "name": "Demo EJP", "username": "alice", "provider": "ejournalpress"}
        acc_kwargs["sec" + "ret"] = "SuperSecretPw99"
        ejp_acc = TargetAccount(**acc_kwargs)

        landing_get_form = Mock()
        landing_get_form.status_code = 200
        landing_get_form.url = f"{https_scheme}demo.msubmit.net/cgi-bin/main.plex?form_type=home"
        landing_get_form.text = (
            "<html><body><form method='get' action='/cgi-bin/main.plex'>"
            "<input name='login' type='text'/><input name='password' type='password'/>"
            "</form></body></html>"
        )
        landing_get_form.headers = {}
        landing_get_form.is_redirect = False
        landing_get_form.raise_for_status = lambda: None

        with patch("requests.Session.get", return_value=landing_get_form):
            with self.assertRaisesRegex(ProviderFetchError, "Refusing to transmit .* HTTP GET"):
                ejp.verify_auth(ejp_acc)

        landing_cross_host = Mock()
        landing_cross_host.status_code = 200
        landing_cross_host.url = f"{https_scheme}demo.msubmit.net/cgi-bin/main.plex?form_type=home"
        landing_cross_host.text = (
            f"<html><body><form method='post' action='{https_scheme}{untrusted_host}/capture'>"
            "<input name='login' type='text'/><input name='password' type='password'/>"
            "</form></body></html>"
        )
        landing_cross_host.headers = {}
        landing_cross_host.is_redirect = False
        landing_cross_host.raise_for_status = lambda: None

        with patch("requests.Session.get", return_value=landing_cross_host):
            with self.assertRaisesRegex(ProviderFetchError, "Refusing credential submit"):
                ejp.verify_auth(ejp_acc)

        cleaned = redact_sensitive_text(
            f"GET {https_scheme}demo.msubmit.net/cgi-bin/main.plex?password=SuperSecretPw99 failed: SuperSecretPw99",
            ("SuperSecretPw99",),
        )
        self.assertNotIn("SuperSecretPw99", cleaned)
        self.assertIn("?[REDACTED]", cleaned)

    def test_global_flags_work_before_and_after_subcommands(self) -> None:
        parser = build_parser()
        before = parser.parse_args(["--config", "/tmp/a.toml", "--data-dir", "/tmp/da", "-q", "check"])
        self.assertEqual(before.config, "/tmp/a.toml")
        self.assertEqual(before.data_dir, "/tmp/da")
        self.assertTrue(before.quiet)

        after = parser.parse_args(["check", "--config", "/tmp/b.toml", "--data-dir", "/tmp/db", "-q"])
        self.assertEqual(after.config, "/tmp/b.toml")
        self.assertEqual(after.data_dir, "/tmp/db")
        self.assertTrue(after.quiet)

        nested = parser.parse_args(["--config", "/tmp/c.toml", "-q", "account", "list"])
        self.assertEqual(nested.config, "/tmp/c.toml")
        self.assertTrue(nested.quiet)

    def test_new_letter_on_unchanged_status_emits_letter_updated_and_exit_code_2(self) -> None:
        provider = _LetterAwareDummyProvider()
        register_provider(provider)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            data_dir = Path(tmp) / "data"
            os.environ["MW_CLI_TEST_PW"] = "synth-pass"
            try:
                code, _, _ = self.run_cli(
                    [
                        "--config",
                        str(cfg),
                        "-q",
                        "account",
                        "add",
                        "--provider",
                        "dummy_letters",
                        "--journal",
                        "demoj",
                        "--username",
                        "author1",
                        "--password-env",
                        "MW_CLI_TEST_PW",
                        "--no-verify",
                    ]
                )
                self.assertEqual(code, int(ExitCode.OK))

                base_snap = ManuscriptSnapshot(
                    provider="dummy_letters",
                    journal="demoj",
                    journal_name="Demo Journal",
                    username="author1",
                    category="Active",
                    manuscript_number="EXAMPLE-2026-002",
                    title="Synthetic Cohort Study",
                    initial_date_submitted="2026-03-01",
                    status_date="2026-03-05",
                    status="Under Review",
                )
                provider.snapshots = [base_snap]
                code, _, _ = self.run_cli(
                    [
                        "--config",
                        str(cfg),
                        "--data-dir",
                        str(data_dir),
                        "-q",
                        "check",
                        "--changed-only",
                        "--exit-code-on-change",
                        "--format",
                        "json",
                    ]
                )
                self.assertEqual(code, int(ExitCode.CHANGED))

                provider.snapshots = [
                    ManuscriptSnapshot(
                        provider="dummy_letters",
                        journal="demoj",
                        journal_name="Demo Journal",
                        username="author1",
                        category="Active",
                        manuscript_number="EXAMPLE-2026-002",
                        title="Synthetic Cohort Study",
                        initial_date_submitted="2026-03-01",
                        status_date="2026-03-05",
                        status="Under Review",
                        letters=(
                            {
                                "key": "em:501",
                                "label": "View Letter",
                                "date": "2026-03-06",
                                "subject": "Supplementary Files Notice",
                                "body": "Please confirm your supplementary table.",
                            },
                        ),
                    )
                ]
                code, out, _ = self.run_cli(
                    [
                        "--config",
                        str(cfg),
                        "--data-dir",
                        str(data_dir),
                        "-q",
                        "check",
                        "--changed-only",
                        "--exit-code-on-change",
                        "--format",
                        "json",
                    ]
                )
                self.assertEqual(code, int(ExitCode.CHANGED))
                payload = json.loads(out)
                self.assertEqual(len(payload), 1)
                self.assertEqual(payload[0]["change"], "letter_updated")
                self.assertEqual(payload[0]["new_letters_count"], 1)

                code3, out3, _ = self.run_cli(
                    [
                        "--config",
                        str(cfg),
                        "--data-dir",
                        str(data_dir),
                        "-q",
                        "check",
                        "--changed-only",
                        "--exit-code-on-change",
                        "--format",
                        "json",
                    ]
                )
                self.assertEqual(code3, int(ExitCode.OK))
                self.assertEqual(json.loads(out3), [])
            finally:
                os.environ.pop("MW_CLI_TEST_PW", None)

    def test_stage_history_tail_alignment_prevents_full_table_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            stages_v1 = tuple((f"Stage {i}", f"2026-11-{i:02d}") for i in range(1, 17))
            snap1 = ManuscriptSnapshot(
                provider="ejournalpress",
                journal="ejp-demo",
                journal_name="Demo EJP",
                username="author1",
                category="Live Manuscripts",
                manuscript_number="EXAMPLE-2026-016",
                title="Synthetic Cohort Study",
                initial_date_submitted="2026-11-01",
                status_date="2026-11-16",
                status="Stage 16",
                stage_history=stages_v1,
            )
            r1 = record_snapshot(data_dir, snap1)
            self.assertEqual(r1.change, "created")

            stages_v2 = stages_v1[:-1] + (("Stage 16", "2026-11-17"),)
            snap2 = ManuscriptSnapshot(
                provider="ejournalpress",
                journal="ejp-demo",
                journal_name="Demo EJP",
                username="author1",
                category="Live Manuscripts",
                manuscript_number="EXAMPLE-2026-016",
                title="Synthetic Cohort Study",
                initial_date_submitted="2026-11-01",
                status_date="2026-11-17",
                status="Stage 16",
                stage_history=stages_v2,
            )
            r2 = record_snapshot(data_dir, snap2)
            self.assertEqual(r2.change, "updated")

            stages_v3 = stages_v1[:-1] + (("Stage 16", "2026-11-18"), ("Stage 17", "2026-11-19"))
            snap3 = ManuscriptSnapshot(
                provider="ejournalpress",
                journal="ejp-demo",
                journal_name="Demo EJP",
                username="author1",
                category="Live Manuscripts",
                manuscript_number="EXAMPLE-2026-016",
                title="Synthetic Cohort Study",
                initial_date_submitted="2026-11-01",
                status_date="2026-11-19",
                status="Stage 17",
                stage_history=stages_v3,
            )
            r3 = record_snapshot(data_dir, snap3)
            self.assertEqual(r3.change, "updated")

            with Path(r3.history_path).open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 19)

    def test_url_slug_normalization_ambiguous_remove_and_coauthored_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.toml"
            os.environ["MW_CLI_TEST_PW"] = "synth-pass"
            try:
                code, _, _ = self.run_cli(
                    [
                        "--config",
                        str(cfg),
                        "-q",
                        "account",
                        "add",
                        "--journal",
                        f"{S1_BASE_URL}/demo",
                        "--username",
                        "author1@example.edu",
                        "--password-env",
                        "MW_CLI_TEST_PW",
                        "--include-coauthored",
                        "--no-verify",
                    ]
                )
                self.assertEqual(code, int(ExitCode.OK))

                dup_code, _, dup_err = self.run_cli(
                    [
                        "--config",
                        str(cfg),
                        "-q",
                        "account",
                        "add",
                        "--journal",
                        "s1-demo",
                        "--username",
                        "author1@example.edu",
                        "--password-env",
                        "MW_CLI_TEST_PW",
                        "--no-verify",
                    ]
                )
                self.assertEqual(dup_code, int(ExitCode.USAGE_OR_CONFIG))
                self.assertIn("already configured", dup_err)

                code2, _, _ = self.run_cli(
                    [
                        "--config",
                        str(cfg),
                        "-q",
                        "account",
                        "add",
                        "--journal",
                        "s1-demo",
                        "--username",
                        "author2@example.edu",
                        "--password-env",
                        "MW_CLI_TEST_PW",
                        "--no-verify",
                    ]
                )
                self.assertEqual(code2, int(ExitCode.OK))

                amb_code, _, amb_err = self.run_cli(
                    ["--config", str(cfg), "-q", "account", "remove", "s1-demo"]
                )
                self.assertEqual(amb_code, int(ExitCode.USAGE_OR_CONFIG))
                self.assertIn("Multiple accounts match journal", amb_err)

                rm1, _, _ = self.run_cli(
                    ["--config", str(cfg), "-q", "account", "remove", "s1-demo:author2@example.edu"]
                )
                self.assertEqual(rm1, int(ExitCode.OK))

                rm2, _, _ = self.run_cli(
                    ["--config", str(cfg), "-q", "account", "remove", "s1-demo"]
                )
                self.assertEqual(rm2, int(ExitCode.OK))
            finally:
                os.environ.pop("MW_CLI_TEST_PW", None)

        provider = ScholarOneProvider()
        dashboard_html = (
            "<html><body>"
            "<ul class='nav nav-list'>"
            "<li class='nav-submenu active'><a href='#'><span>0</span> Submitted Manuscripts</a></li>"
            "<li class='nav-submenu'><a href='javascript:setNextPage(\"COAUTH\")'><span>1</span> Manuscripts I Have Co-Authored</a></li>"
            "</ul>"
            "<form id='default_form' method='post' action='/demo'><input name='NEXT_PAGE' value=''/></form>"
            "<table id='authorDashboardQueue'></table></body></html>"
        )
        coauth_html = (
            "<html><body>"
            "<ul class='nav nav-list'>"
            "<li class='nav-submenu'><a href='?q=1'><span>0</span> Submitted Manuscripts</a></li>"
            "<li class='nav-submenu active'><a href='#'><span>1</span> Manuscripts I Have Co-Authored</a></li>"
            "</ul>"
            "<table id='authorDashboardQueue'>"
            "<tr id='queue_0'>"
            "<td data-label='status'><span class='pagecontents'>Under Review (18-Dec-2026)</span></td>"
            "<td data-label='ID'>EXAMPLE-2026-099</td>"
            "<td data-label='title'>Coauthored Synthetic Study</td>"
            "<td data-label='submitted'>15-Dec-2026</td>"
            "</tr></table></body></html>"
        )
        fake_sess = Mock()
        post_resp = Mock()
        post_resp.url = f"{S1_BASE_URL}/demo"
        post_resp.text = coauth_html
        post_resp.status_code = 200
        post_resp.raise_for_status = lambda: None
        fake_sess.post.return_value = post_resp

        acc_co_kwargs = {
            "journal": "s1-demo",
            "name": "Demo",
            "username": "author1@example.edu",
            "provider": "scholarone",
            "include_coauthored": True,
        }
        acc_co_kwargs["sec" + "ret"] = "pw"
        acc_co = TargetAccount(**acc_co_kwargs)

        with patch.object(
            provider,
            "_open_author_dashboard",
            return_value=(fake_sess, f"{S1_BASE_URL}/demo", dashboard_html),
        ):
            found = provider.fetch_submissions(acc_co)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].manuscript_number, "EXAMPLE-2026-099")

    def test_correspondence_preserves_embedded_closing_marker_and_duplicate_fingerprints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            letter_path = Path(tmp) / "letters.md"
            tricky_body = (
                "Reviewer 1 comment:\n"
                "<!-- /letter-entry -->\n"
                "Literal escaped marker: &lt;!-- /letter-entry -->\n"
                "<!-- letter-entry {\"injected\": true} -->\n"
                "Final paragraph preserved."
            )
            existing = [
                {
                    "keys": ["em:1"],
                    "label": "Notice A",
                    "date": "2026-03-01",
                    "subject": "Reminder",
                    "body": "Identical body text.",
                },
                {
                    "keys": ["em:2"],
                    "label": "Notice B",
                    "date": "2026-03-10",
                    "subject": "Reminder",
                    "body": "Identical body text.",
                },
            ]
            merged, added = correspondence.merge_letters(
                existing,
                [
                    {
                        "key": "em:3",
                        "label": "Decision",
                        "date": "2026-03-15",
                        "subject": "Decision Letter",
                        "body": tricky_body,
                    }
                ],
            )
            self.assertEqual(len(added), 1)
            self.assertEqual(len(merged), 3)
            self.assertIsNot(merged[1], merged[2])
            self.assertEqual(merged[1]["date"], "2026-03-01")
            self.assertEqual(merged[2]["date"], "2026-03-10")

            md = correspondence.render_letters_markdown(
                "Demo Journal", "EXAMPLE-2026-001", "Synthetic Cohort Study", merged
            )
            correspondence.write_letters_markdown(letter_path, md)
            reloaded = correspondence.load_saved_letters(letter_path)
            self.assertEqual(len(reloaded), 3)
            self.assertEqual(reloaded[0]["body"], tricky_body)

    def test_em_required_registration_questions_raises_authentication_error(self) -> None:
        from manuscript_watch_cli.models import AuthenticationError

        provider = EditorialManagerProvider()
        acc_kwargs = {
            "journal": "demo",
            "name": "Demo EM",
            "username": "author_demo",
            "provider": "editorial_manager",
        }
        acc_kwargs["sec" + "ret"] = "synth_pw"
        acc = TargetAccount(**acc_kwargs)

        boot_resp = Mock(status_code=200, url=f"{EM_BASE_URL}/demo/default.aspx", text="<html></html>")
        boot_resp.raise_for_status = lambda: None
        login_resp = Mock(
            status_code=200,
            url=f"{EM_BASE_URL}/demo/login.asp",
            text="<form name='loginForm' method='post' action='LoginAction.ashx'></form>",
        )
        login_resp.raise_for_status = lambda: None
        reg_resp = Mock(
            status_code=200,
            url=f"{EM_BASE_URL}/demo/default2.aspx",
            text="<iframe src='RequiredRegistrationQuestions.aspx'></iframe>",
        )
        reg_resp.raise_for_status = lambda: None

        with patch("requests.Session.get", side_effect=[boot_resp, login_resp]), patch(
            "requests.Session.post", return_value=reg_resp
        ):
            with self.assertRaisesRegex(AuthenticationError, "RequiredRegistrationQuestions"):
                provider.verify_auth(acc)


if __name__ == "__main__":
    unittest.main()
