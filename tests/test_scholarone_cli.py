"""Offline ScholarOne parser and URL slug tests for manuscript-watch-cli."""

from __future__ import annotations

import unittest

from manuscript_watch_cli import correspondence
from manuscript_watch_cli.models import TargetAccount, _normalize_journal_slug
from manuscript_watch_cli.providers.scholarone import (
    BASE_URL,
    parse_queue_table,
    parse_scholarone_queues,
)


class ScholarOneCliTests(unittest.TestCase):
    def test_slug_queues_nested_status_and_letters(self) -> None:
        self.assertEqual(_normalize_journal_slug(f"{BASE_URL}/bjo?page=1"), "s1-bjo")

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
            '<td data-label="ID">bjo-2026-400123</td>'
            '<td data-label="title">Sugar Rationing and Dry Eye Disease<br/><a href="#proof">View Submission</a></td>'
            '<td data-label="created">11-Dec-2026</td>'
            '<td data-label="submitted">12-Dec-2026</td>'
            "</tr></table></body></html>"
        )
        queues, recent_emails = parse_scholarone_queues(dashboard_html)
        self.assertEqual(len(queues), 2)
        self.assertFalse(queues[0]["coauthored"])
        self.assertTrue(queues[1]["coauthored"])
        self.assertIsNotNone(recent_emails)

        acc_kwargs = {"journal": "s1-bjo", "name": "BJO", "username": "author-a", "provider": "scholarone"}
        acc_kwargs["sec" + "ret"] = "val-a"
        acc = TargetAccount(**acc_kwargs)

        rows, next_js = parse_queue_table(
            dashboard_html,
            account=acc,
            queue_label="Submitted Manuscripts",
            origin_url=f"{BASE_URL}/bjo",
        )
        self.assertEqual(next_js, "")
        self.assertEqual(len(rows), 1)
        snap, _ = rows[0]
        self.assertEqual(snap.manuscript_number, "bjo-2026-400123")
        self.assertEqual(snap.title, "Sugar Rationing and Dry Eye Disease")
        self.assertEqual(snap.status, "Reject with transfer")
        self.assertEqual(snap.status_date, "16-Aug-2025")

        letter_html = (
            "<html><body><table><tr><td><b>From:</b></td><td>editorial@example.org</td></tr>"
            "<tr><td><b>Subject:</b></td><td>BJO - Manuscript ID bjo-2026-400123</td></tr>"
            "<tr><td><b>Body:</b></td><td>12-Dec-2026<br/>Dear Author, Under review.</td></tr></table></body></html>"
        )
        parsed = correspondence.parse_scholarone_letter_html(letter_html, "s1:101")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["date"], "12-Dec-2026")
        self.assertEqual(parsed["from"], "editorial@example.org")


if __name__ == "__main__":
    unittest.main()
