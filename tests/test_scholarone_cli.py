"""Offline ScholarOne parser and URL slug tests for manuscript-watch-cli."""

from __future__ import annotations

import unittest

from manuscript_watch_cli import correspondence
from manuscript_watch_cli.models import ProviderFetchError, TargetAccount, _normalize_journal_slug
from manuscript_watch_cli.providers.scholarone import (
    BASE_HOST,
    BASE_URL,
    parse_queue_table,
    parse_scholarone_queues,
)


class ScholarOneCliTests(unittest.TestCase):
    def test_slug_queues_nested_status_and_letters(self) -> None:
        self.assertEqual(_normalize_journal_slug(f"{BASE_URL}/demo?page=1"), "s1-demo")

        dashboard_html = (
            "<html><body>"
            '<ul class="nav nav-list">'
            '<li class="nav-submenu active"><a href="#"><span>1</span> Submitted Manuscripts</a></li>'
            '<li class="nav-submenu"><a href="?q=5"><span>9</span> Manuscripts I Have Co-Authored</a></li>'
            '<li class="nav-submenu"><a href="?q=17"><span> </span> 5 Most Recent E-mails</a></li>'
            "</ul>"
            '<table id="authorDashboardQueue">'
            "<thead><tr><th>Status</th><th>ID</th><th>Title</th><th>Created</th><th>Submitted</th></tr></thead>"
            '<tr id="queue_0">'
            '<td data-label="status">'
            '<table border="0"><tbody><tr><td>*</td>'
            '<td><span class="pagecontents">Reject with transfer (16-Aug-2025)</span></td></tr></tbody></table>'
            "</td>"
            '<td data-label="ID">EXAMPLE-2026-001</td>'
            '<td data-label="title">Synthetic Cohort Study<br/><a href="#proof">View Submission</a></td>'
            '<td data-label="created">11-Dec-2026</td>'
            '<td data-label="submitted">12-Dec-2026</td>'
            "</tr></table></body></html>"
        )
        queues, recent_emails = parse_scholarone_queues(dashboard_html)
        self.assertEqual(len(queues), 2)
        self.assertFalse(queues[0]["coauthored"])
        self.assertTrue(queues[1]["coauthored"])
        self.assertIsNotNone(recent_emails)

        acc_kwargs = {"journal": "s1-demo", "name": "DEMO", "username": "author-a", "provider": "scholarone"}
        acc_kwargs["sec" + "ret"] = "val-a"
        acc = TargetAccount(**acc_kwargs)

        rows, next_js = parse_queue_table(
            dashboard_html,
            account=acc,
            queue_label="Submitted Manuscripts",
            origin_url=f"{BASE_URL}/demo",
        )
        self.assertEqual(next_js, "")
        self.assertEqual(len(rows), 1)
        snap, _ = rows[0]
        self.assertEqual(snap.manuscript_number, "EXAMPLE-2026-001")
        self.assertEqual(snap.title, "Synthetic Cohort Study")
        self.assertEqual(snap.status, "Reject with transfer")
        self.assertEqual(snap.status_date, "16-Aug-2025")

        broken_submitted = (
            "<html><body><table id='authorDashboardQueue'>"
            "<tr id='queue_0'><td data-label='ID'>EXAMPLE-2026-001</td>"
            "<td data-label='title'>Synthetic Cohort Study</td>"
            "<td data-label='status'><span class='pagecontents'>Contact Journal</span></td>"
            "</tr></table></body></html>"
        )
        with self.assertRaises(ProviderFetchError):
            parse_queue_table(
                broken_submitted,
                account=acc,
                queue_label="Submitted Manuscripts",
                origin_url=f"{BASE_URL}/demo",
            )

        draft_without_status = (
            "<html><body><table id='authorDashboardQueue'>"
            "<tr id='queue_0'><td data-label='ID'>Draft</td>"
            "<td data-label='title'>Draft Study</td>"
            "</tr></table></body></html>"
        )
        draft_rows, _ = parse_queue_table(
            draft_without_status,
            account=acc,
            queue_label="Submitted Manuscripts",
            origin_url=f"{BASE_URL}/demo",
        )
        self.assertEqual(draft_rows[0][0].status, "Incomplete submission")

        letter_html = (
            "<html><body><table><tr><td><b>From:</b></td><td>editorial@example.org</td></tr>"
            "<tr><td><b>Subject:</b></td><td>DEMO - Manuscript ID EXAMPLE-2026-001</td></tr>"
            "<tr><td><b>Body:</b></td><td>12-Dec-2026<br/>Dear Author, Under review.</td></tr></table></body></html>"
        )
        parsed = correspondence.parse_scholarone_letter_html(letter_html, "s1:101")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["date"], "12-Dec-2026")
        self.assertEqual(parsed["from"], "editorial@example.org")

    def test_distinct_letter_keys_for_same_subject_and_multi_link_rows(self) -> None:
        from bs4 import BeautifulSoup
        from unittest.mock import Mock
        from manuscript_watch_cli.providers.scholarone import parse_recent_emails

        emails_html = (
            "<html><body><table id='PICKED_EMAIL'><tbody>"
            "<tr><td data-label='Subject'>DEMO - Manuscript ID EXAMPLE-2026-001</td>"
            "<td data-label='Action'><a href=\"javascript:popWindow('/letter?id=101','email_preview')\">View</a></td></tr>"
            "<tr><td data-label='Subject'>DEMO - Manuscript ID EXAMPLE-2026-001</td>"
            "<td data-label='Action'><a href=\"javascript:popWindow('/letter?id=102','email_preview')\">View</a></td></tr>"
            "</tbody></table></body></html>"
        )
        items = parse_recent_emails(emails_html, f"{BASE_URL}/demo")
        self.assertEqual(len(items), 2)
        self.assertNotEqual(items[0]["key"], items[1]["key"])

        def fake_get(url: str, **kwargs: object) -> Mock:
            body_txt = "First letter body" if "id=101" in url else "Second letter body"
            resp = Mock()
            resp.url = url
            resp.status_code = 200
            resp.raise_for_status = lambda: None
            resp.text = (
                "<html><body><table><tr><td>Subject:</td><td>DEMO - Manuscript ID EXAMPLE-2026-001</td></tr>"
                f"<tr><td>Body:</td><td>12-Dec-2026<br/>{body_txt}</td></tr></table></body></html>"
            )
            return resp

        sess = Mock()
        sess.get.side_effect = fake_get
        first_only = correspondence.fetch_scholarone_letters_http(
            sess, f"{BASE_URL}/demo", [items[0]], set(), expected_host=BASE_HOST
        )
        self.assertEqual(len(first_only), 1)
        skip = correspondence.saved_letter_keys(first_only)
        second_poll = correspondence.fetch_scholarone_letters_http(
            sess, f"{BASE_URL}/demo", items, skip, expected_host=BASE_HOST
        )
        self.assertEqual(len(second_poll), 1)
        self.assertIn("Second letter body", second_poll[0]["body"])

        row_soup = BeautifulSoup(
            "<table><tr><td data-option='1001'></td>"
            "<td><a href=\"javascript:popWindow('demo?PARAMS=xik_a1','email_preview')\">View</a>"
            "<a href=\"javascript:popWindow('demo?PARAMS=xik_b2','email_preview')\">View</a></td></tr></table>",
            "lxml",
        )
        multi = correspondence.extract_scholarone_letter_links(
            row_soup, f"{BASE_URL}/demo", fallback_seed="EXAMPLE-2026-001"
        )
        self.assertEqual(len(multi), 2)
        self.assertNotEqual(multi[0]["key"], multi[1]["key"])
        self.assertTrue(all(item["key"].startswith("ephemeral:s1:") for item in multi))

    def test_revision_email_does_not_leak_into_original_submission(self) -> None:
        self.assertTrue(
            correspondence.scholarone_subject_matches_ms(
                "Decision on Manuscript ID EXAMPLE-2026-001.", "EXAMPLE-2026-001"
            )
        )
        self.assertFalse(
            correspondence.scholarone_subject_matches_ms(
                "Decision on Manuscript ID EXAMPLE-2026-001.R1", "EXAMPLE-2026-001"
            )
        )
        self.assertFalse(
            correspondence.scholarone_subject_matches_ms(
                "Decision on Manuscript ID EXAMPLE-2026-001.R2.", "EXAMPLE-2026-001"
            )
        )
        self.assertTrue(
            correspondence.scholarone_subject_matches_ms(
                "Decision on Manuscript ID EXAMPLE-2026-001.R1.", "EXAMPLE-2026-001.R1"
            )
        )
        self.assertFalse(
            correspondence.scholarone_subject_matches_ms(
                "Decision on Manuscript ID EXAMPLE-2026-001.R10", "EXAMPLE-2026-001.R1"
            )
        )


if __name__ == "__main__":
    unittest.main()
