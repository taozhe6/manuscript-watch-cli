"""Pure-HTTP Clarivate ScholarOne Manuscripts provider."""

from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup, NavigableString
import requests

from manuscript_watch_cli import correspondence
from manuscript_watch_cli.ledger import existing_letter_keys_for_snapshot
from manuscript_watch_cli.models import (
    AuthenticationError,
    ManuscriptSnapshot,
    ProviderFetchError,
    TargetAccount,
    install_same_host_redirect_guard,
    redact_sensitive_text,
    verify_https_host,
)

BASE_HOST = "mc.manuscriptcentral.com"
BASE_URL = f"https://{BASE_HOST}"
DEFAULT_RETRIES = 3
RETRY_DELAY_SECONDS = 3.0
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

PARENTHESIZED_DATE_RE = re.compile(r"^(.*?)\s*\((\d{1,2}-[A-Za-z]{3}-\d{4})\)\s*$")
ACTION_TRAILING_RE = re.compile(
    r"^(?:view\s+submission|cover\s+letter|files\s+archived|submitting\s+author\s*:|continue|delete)\b",
    re.I,
)


def _compact(text: str) -> str:
    return " ".join((text or "").split())


def _site_slug(account: TargetAccount) -> str:
    slug = account.journal_slug
    return slug.removeprefix("s1-")


def _extract_form(
    soup: BeautifulSoup,
    current_url: str,
    *,
    forbid_get: bool = False,
) -> tuple[str, dict[str, str]]:
    form = soup.find("form", id="default_form") or soup.find("form")
    if form is None:
        return current_url, {}
    method = (form.get("method") or "post").strip().lower()
    if forbid_get and method == "get":
        raise ProviderFetchError("Refusing to transmit ScholarOne credentials over HTTP GET.")
    action = urljoin(current_url, form.get("action") or current_url)
    payload: dict[str, str] = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        itype = (inp.get("type") or "text").lower()
        if not name or itype in ("checkbox", "radio", "submit", "button", "image", "file"):
            continue
        payload[name] = inp.get("value", "")
    for sel in form.find_all("select"):
        name = sel.get("name")
        if not name:
            continue
        opt = sel.find("option", selected=True) or sel.find("option")
        payload[name] = opt.get("value", "") if opt is not None else ""
    return action, payload


def _apply_js_navigation(payload: dict[str, str], js_href: str) -> None:
    for field, val in re.findall(r"setField\(\s*'([^']+)'\s*,\s*'?([^',)]+)'?\s*\)", js_href):
        payload[field] = val.strip().strip("'")
    for field, val, next_page in re.findall(
        r"setDataAndNextPage\(\s*'([^']+)'\s*,\s*'?([^',)]+)'?\s*,\s*'([^']+)'\s*\)",
        js_href,
    ):
        payload[field] = val.strip().strip("'")
        payload["NEXT_PAGE"] = next_page.strip()
    for next_page in re.findall(r"setNextPage\(\s*'([^']+)'\s*\)", js_href):
        payload["NEXT_PAGE"] = next_page.strip()
    payload["PAGE_LOADED_FLAG"] = "Y"


def parse_scholarone_queues(html: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    soup = BeautifulSoup(html, "lxml")
    nav_items = soup.select("ul.nav-list li.nav-submenu")
    if not nav_items:
        raise ProviderFetchError("Unrecognized ScholarOne Author Dashboard layout (missing nav-list).")

    queues: list[dict[str, Any]] = []
    recent_emails: dict[str, Any] | None = None
    for item in nav_items:
        anchor = item.find("a")
        if anchor is None:
            continue
        span = item.find("span")
        raw_count = _compact(span.get_text(" ", strip=True)) if span is not None else ""
        label = " ".join(
            _compact(piece)
            for piece in anchor.stripped_strings
            if _compact(piece) and _compact(piece) != raw_count
        )
        href = (anchor.get("href") or "").strip()
        active = "active" in (item.get("class") or []) or href == "#"
        if raw_count and re.fullmatch(r"[\d,]+", raw_count):
            queues.append({
                "label": label,
                "count": int(raw_count.replace(",", "")),
                "href": href,
                "active": active,
                "coauthored": bool(re.search(r"\bco-?authored\b", label, re.I)),
            })
        elif re.search(r"recent\s+e-?mails", label, re.I):
            recent_emails = {"label": label, "href": href, "active": active}
    return queues, recent_emails


def _extract_title(cell: Any) -> str:
    if cell is None:
        return "Untitled"
    parts: list[str] = []
    for node in cell.children:
        if getattr(node, "name", None) == "br":
            if parts:
                break
            continue
        text = _compact(str(node) if type(node) is NavigableString else node.get_text(" ", strip=True))
        if not text:
            continue
        if ACTION_TRAILING_RE.match(text):
            break
        parts.append(text)
    return _compact(" ".join(parts)) or "Untitled"


def _extract_status_and_date(
    status_cell: Any,
    queue_label: str,
    fallback_date: str,
    *,
    is_draft: bool = False,
) -> tuple[str, str]:
    draft_queue = is_draft or bool(re.search(r"\b(?:draft|unsubmitted)\b", queue_label, re.I))
    if status_cell is None:
        if draft_queue:
            return "Incomplete submission", fallback_date
        raise ProviderFetchError(
            f"ScholarOne queue {queue_label!r} contains a submitted row missing its status cell."
        )
    bullets = [
        _compact(sp.get_text(" ", strip=True))
        for sp in status_cell.select("span.pagecontents")
        if _compact(sp.get_text(" ", strip=True))
        and not re.match(r"^contact\s+journal$", _compact(sp.get_text(" ", strip=True)), re.I)
    ]
    primary = bullets[0] if bullets else _compact(status_cell.get_text(" ", strip=True))
    if re.match(r"^contact\s+journal$", primary, re.I):
        primary = ""
    if not primary:
        if draft_queue:
            return "Incomplete submission", fallback_date
        raise ProviderFetchError(
            f"ScholarOne queue {queue_label!r} contains a submitted row with empty status text."
        )
    m_date = PARENTHESIZED_DATE_RE.match(primary)
    if m_date and m_date.group(1).strip():
        return m_date.group(1).strip(), m_date.group(2).strip()
    return primary, fallback_date


def _direct_rows(table: Any) -> list[Any]:
    containers = [table] + table.find_all("tbody", recursive=False)
    rows: list[Any] = []
    seen: set[int] = set()
    for container in containers:
        for tr in container.find_all("tr", recursive=False):
            if id(tr) in seen:
                continue
            row_id = tr.get("id") or ""
            if row_id.startswith("queue_") or tr.find("td", attrs={"data-label": True}, recursive=False) is not None:
                seen.add(id(tr))
                rows.append(tr)
    return rows


def parse_queue_table(
    html: str,
    *,
    account: TargetAccount,
    queue_label: str,
    origin_url: str,
) -> tuple[list[tuple[ManuscriptSnapshot, list[dict[str, str]]]], str]:
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", id="authorDashboardQueue")
    if table is None:
        raise ProviderFetchError(f"Queue {queue_label!r} is missing table#authorDashboardQueue.")

    items: list[tuple[ManuscriptSnapshot, list[dict[str, str]]]] = []
    for tr in _direct_rows(table):
        by_label: dict[str, Any] = {}
        for td in tr.find_all("td", recursive=False):
            lbl = (td.get("data-label") or "").strip().casefold()
            if lbl and lbl not in by_label:
                by_label[lbl] = td

        raw_id = _compact(by_label["id"].get_text(" ", strip=True)) if "id" in by_label else ""
        is_draft_id = not raw_id or raw_id.casefold() in ("draft", "unsubmitted")
        ms_number = "" if is_draft_id else raw_id
        title = _extract_title(by_label.get("title"))

        submitted_dt = _compact(by_label["submitted"].get_text(" ", strip=True)) if "submitted" in by_label else ""
        created_dt = _compact(by_label["created"].get_text(" ", strip=True)) if "created" in by_label else ""
        explicit_dt = _compact(by_label["status date"].get_text(" ", strip=True)) if "status date" in by_label else ""
        fallback_dt = explicit_dt or submitted_dt or created_dt

        status, status_dt = _extract_status_and_date(
            by_label.get("status"),
            queue_label,
            fallback_dt,
            is_draft=is_draft_id,
        )
        initial_dt = submitted_dt or created_dt

        docid = ""
        contact_btn = tr.select_one("a#contactJournalLnk[data-documentno], a[data-documentno]")
        delete_btn = tr.select_one("a[data-docid], [data-docid]")
        for candidate_raw in (
            (contact_btn.get("data-documentno") or "").strip() if contact_btn is not None else "",
            (delete_btn.get("data-docid") or "").strip() if delete_btn is not None else "",
        ):
            if candidate_raw and candidate_raw.casefold() != "draft" and not candidate_raw.lower().startswith("xik_"):
                docid = f"s1doc_{candidate_raw.removeprefix('s1doc_')}"
                break
        if not docid and not ms_number:
            row_slot = (tr.get("id") or "").strip()
            fallback_basis = f"{queue_label}|{initial_dt}|{row_slot}" if (initial_dt or row_slot) else title
            docid = "s1doc_" + hashlib.sha1(fallback_basis.encode("utf-8")).hexdigest()[:12]

        snap = ManuscriptSnapshot(
            provider="scholarone",
            journal=account.journal_slug,
            journal_name=account.name,
            username=account.username,
            category=queue_label,
            manuscript_number=ms_number,
            title=title,
            initial_date_submitted=initial_dt,
            status_date=status_dt,
            status=status,
            docid=docid,
        )
        links = correspondence.extract_scholarone_letter_links(
            tr, origin_url, fallback_seed=ms_number or snap.stable_id
        )
        items.append((snap, links))

    next_js = ""
    for anchor in soup.select(".pagination a[href], ul.pager a[href]"):
        label = _compact(anchor.get_text(" ", strip=True)).casefold()
        p_cls = anchor.parent.get("class") or [] if anchor.parent else []
        if "disabled" in p_cls or "active" in p_cls:
            continue
        href = (anchor.get("href") or "").strip()
        if label in ("next", "next >", ">", "»") and href and href != "#":
            next_js = href
            break
    return items, next_js


def parse_recent_emails(html: str, origin_url: str) -> list[dict[str, str]]:
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", id="PICKED_EMAIL")
    if table is None:
        return []
    out: list[dict[str, str]] = []
    seen: set[int] = set()
    for container in [table] + table.find_all("tbody", recursive=False):
        for tr in container.find_all("tr", recursive=False):
            if id(tr) in seen:
                continue
            seen.add(id(tr))
            subj_td = tr.find("td", attrs={"data-label": re.compile(r"^subject$", re.I)}, recursive=False)
            if subj_td is None:
                continue
            subject = _compact(subj_td.get_text(" ", strip=True))
            for link in correspondence.extract_scholarone_letter_links(tr, origin_url, fallback_seed=subject):
                out.append({**link, "subject": subject})
    return out


class ScholarOneProvider:
    name = "scholarone"
    description = "Clarivate ScholarOne Manuscripts HTTPS session (mc.manuscriptcentral.com/<site>)"

    def _open_author_dashboard(
        self,
        account: TargetAccount,
        *,
        timeout: int = 20,
        retries: int = DEFAULT_RETRIES,
        retry_delay: float = RETRY_DELAY_SECONDS,
    ) -> tuple[requests.Session, str, str]:
        site = _site_slug(account)
        site_url = f"{BASE_URL}/{site}"
        last_exc: Exception | None = None

        for attempt in range(1, retries + 1):
            session = requests.Session()
            session.headers.update(DEFAULT_HEADERS)
            install_same_host_redirect_guard(session, (BASE_HOST,))
            try:
                verify_https_host(site_url, (BASE_HOST,), context="site bootstrap")
                r0 = session.get(site_url, timeout=timeout)
                if r0.status_code == 403 and "just a moment" in r0.text.lower():
                    raise ProviderFetchError(
                        f"[{account.journal_slug}] ScholarOne returned a security challenge (HTTP 403)."
                    )
                r0.raise_for_status()
                verify_https_host(r0.url, (BASE_HOST,), context="bootstrap response")
                soup0 = BeautifulSoup(r0.text, "lxml")
                if soup0.find("input", attrs={"name": "USERID"}) is None:
                    session.cookies.set("cookieCheck", "1", domain=BASE_HOST, path="/")
                    act0, p0 = _extract_form(soup0, r0.url)
                    verify_https_host(act0, (BASE_HOST,), context="bootstrap form")
                    p0["JAVASCRIPT_ENABLED"] = "Y"
                    p0["NEXT_PAGE"] = p0.get("NEXT_PAGE") or "LOGIN"
                    r1 = session.post(act0, data=p0, headers={"Referer": r0.url, "Origin": BASE_URL}, timeout=timeout)
                    r1.raise_for_status()
                    verify_https_host(r1.url, (BASE_HOST,), context="login page")
                else:
                    r1 = r0

                soup1 = BeautifulSoup(r1.text, "lxml")
                if soup1.find("input", attrs={"name": "USERID"}) is None:
                    raise ProviderFetchError(
                        f"[{account.journal_slug}] ScholarOne login form did not appear after session bootstrap."
                    )

                m_act = re.search(r"var\s+loginAction\s*=\s*'([^']+)'", r1.text)
                m_home = re.search(r"var\s+homePage\s*=\s*'([^']+)'", r1.text)
                act1, p1 = _extract_form(soup1, r1.url, forbid_get=True)
                verify_https_host(act1, (BASE_HOST,), context="credential submit")
                p1["USERID"] = account.username
                p1["PASSWORD"] = account.secret
                p1["PAGE_LOADED_FLAG"] = "Y"
                p1["USER_S1M_LOGIN"] = "Y"
                if m_act:
                    p1["XIK_POSTACT"] = m_act.group(1)
                p1["NEXT_PAGE"] = m_home.group(1) if m_home else "HOME"

                r2 = session.post(act1, data=p1, headers={"Referer": r1.url, "Origin": BASE_URL}, timeout=timeout)
                r2.raise_for_status()
                verify_https_host(r2.url, (BASE_HOST,), context="login response")
                soup2 = BeautifulSoup(r2.text, "lxml")

                bad_input = soup2.find("input", attrs={"name": "LOGIN_BAD_USERNAME_OR_PASSWORD", "value": "Y"})
                if (
                    bad_input is not None
                    or soup2.find(id="loginError") is not None
                    or re.search(r"invalid (?:user\s*id|password|credentials)|account.{0,25}locked", r2.text, re.I)
                ):
                    raise AuthenticationError(f"[{account.journal_slug}] ScholarOne rejected credentials.")

                dropdown = soup2.find(id="accountDropdownId")
                logged_in = (
                    dropdown is not None
                    or soup2.find("a", string=re.compile(r"^\s*log\s*out\s*$", re.I)) is not None
                )
                if not logged_in:
                    raise AuthenticationError(f"[{account.journal_slug}] ScholarOne login did not establish an authenticated session.")
                if dropdown is not None and EMAIL_RE.fullmatch(account.username.strip()):
                    dropdown_emails = {m.group(0).casefold() for m in EMAIL_RE.finditer(dropdown.get_text(" ", strip=True))}
                    if dropdown_emails and account.username.strip().casefold() not in dropdown_emails:
                        raise AuthenticationError(
                            f"[{account.journal_slug}] ScholarOne logged-in email ({sorted(dropdown_emails)[0]}) "
                            f"does not match configured username ({account.username})."
                        )

                if soup2.select("ul.nav-list li.nav-submenu"):
                    return session, r2.url, r2.text

                author_a = soup2.select_one('a[href*="AUTHOR_VIEW_MANUSCRIPTS"]')
                if author_a is None:
                    raise ProviderFetchError(f"[{account.journal_slug}] Author Center link not found on ScholarOne home page.")

                href = author_a.get("href") or ""
                if href.lower().startswith("javascript:"):
                    act2, p2 = _extract_form(soup2, r2.url)
                    verify_https_host(act2, (BASE_HOST,), context="author center navigation")
                    _apply_js_navigation(p2, href)
                    r3 = session.post(act2, data=p2, headers={"Referer": r2.url, "Origin": BASE_URL}, timeout=timeout)
                else:
                    nav_url = urljoin(r2.url, href)
                    verify_https_host(nav_url, (BASE_HOST,), context="author center navigation")
                    r3 = session.get(nav_url, headers={"Referer": r2.url}, timeout=timeout)
                r3.raise_for_status()
                verify_https_host(r3.url, (BASE_HOST,), context="author center response")
                return session, r3.url, r3.text
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(retry_delay)

        safe_err = redact_sensitive_text(str(last_exc or ""), (account.secret,))
        raise ProviderFetchError(
            f"[{account.journal_slug}] Network failure after {retries} attempts: {safe_err}"
        )

    def verify_auth(self, account: TargetAccount, *, timeout: int = 20) -> None:
        self._open_author_dashboard(account, timeout=timeout, retries=2, retry_delay=2.0)

    def _switch_queue_http(
        self,
        session: requests.Session,
        current_html: str,
        current_url: str,
        js_href: str,
        timeout: int,
    ) -> tuple[str, str]:
        if not js_href or js_href == "#":
            return current_url, current_html
        soup = BeautifulSoup(current_html, "lxml")
        if js_href.lower().startswith("javascript:"):
            act, payload = _extract_form(soup, current_url)
            verify_https_host(act, (BASE_HOST,), context="queue switch")
            _apply_js_navigation(payload, js_href)
            resp = session.post(act, data=payload, headers={"Referer": current_url, "Origin": BASE_URL}, timeout=timeout)
        else:
            target_url = urljoin(current_url, js_href)
            verify_https_host(target_url, (BASE_HOST,), context="queue switch")
            resp = session.get(target_url, headers={"Referer": current_url}, timeout=timeout)
        resp.raise_for_status()
        verify_https_host(resp.url, (BASE_HOST,), context="queue switch response")
        return resp.url, resp.text

    def _read_queue_http(
        self,
        session: requests.Session,
        account: TargetAccount,
        current_html: str,
        current_url: str,
        queue: dict[str, Any],
        timeout: int,
    ) -> tuple[str, str, list[tuple[ManuscriptSnapshot, list[dict[str, str]]]]]:
        if queue["count"] <= 0:
            return current_url, current_html, []
        if not queue.get("active"):
            current_url, current_html = self._switch_queue_http(
                session, current_html, current_url, queue["href"], timeout
            )
        collected: dict[str, tuple[ManuscriptSnapshot, list[dict[str, str]]]] = {}
        pages = 0
        while len(collected) < queue["count"]:
            pages += 1
            if pages > 25:
                raise ProviderFetchError(f"[{account.journal_slug}] Pagination loop in queue {queue['label']!r}.")
            rows, next_js = parse_queue_table(
                current_html, account=account, queue_label=queue["label"], origin_url=current_url
            )
            before = len(collected)
            for snap, links in rows:
                if snap.stable_id in collected:
                    raise ProviderFetchError(
                        f"[{account.journal_slug}] Duplicate manuscript {snap.stable_id!r} in {queue['label']!r}."
                    )
                collected[snap.stable_id] = (snap, links)
            if len(collected) == queue["count"]:
                break
            if len(collected) == before or len(collected) > queue["count"] or not next_js:
                raise ProviderFetchError(
                    f"[{account.journal_slug}] Queue {queue['label']!r} row count ({len(collected)}) "
                    f"disagrees with sidebar count ({queue['count']})."
                )
            current_url, current_html = self._switch_queue_http(
                session, current_html, current_url, next_js, timeout
            )
        return current_url, current_html, list(collected.values())

    def fetch_submissions(
        self,
        account: TargetAccount,
        *,
        timeout: int = 20,
        data_dir: Path | None = None,
        manuscript_filter: str = "",
    ) -> list[ManuscriptSnapshot]:
        session, cur_url, cur_html = self._open_author_dashboard(account, timeout=timeout)
        ms_norm = manuscript_filter.strip().casefold()
        try:
            queues, _ = parse_scholarone_queues(cur_html)
            primary = [q for q in queues if not q["coauthored"]]
            coauthored = [q for q in queues if q["coauthored"]]

            gathered: dict[str, tuple[ManuscriptSnapshot, list[dict[str, str]]]] = {}
            for q in primary:
                if q["count"] <= 0:
                    continue
                latest_qs, _ = parse_scholarone_queues(cur_html)
                q_live = next((item for item in latest_qs if item["label"] == q["label"]), q)
                cur_url, cur_html, rows = self._read_queue_http(
                    session, account, cur_html, cur_url, q_live, timeout
                )
                for snap, links in rows:
                    gathered[snap.stable_id] = (snap, links)

            def matches_filter(snap: ManuscriptSnapshot) -> bool:
                if not ms_norm:
                    return True
                return ms_norm in snap.manuscript_number.casefold() or ms_norm in snap.title.casefold()

            matched_keys = [k for k, (snap, _) in gathered.items() if matches_filter(snap)]
            should_poll_coauthored = bool(coauthored) and (
                account.include_coauthored or (bool(ms_norm) and not matched_keys)
            )
            if should_poll_coauthored:
                for q in coauthored:
                    if q["count"] <= 0:
                        continue
                    latest_qs, _ = parse_scholarone_queues(cur_html)
                    q_live = next((item for item in latest_qs if item["label"] == q["label"]), q)
                    cur_url, cur_html, rows = self._read_queue_http(
                        session, account, cur_html, cur_url, q_live, timeout
                    )
                    for snap, links in rows:
                        gathered.setdefault(snap.stable_id, (snap, links))
                matched_keys = [k for k, (snap, _) in gathered.items() if matches_filter(snap)]

            _, email_entry = parse_scholarone_queues(cur_html)
            if email_entry is not None and any(gathered[k][0].manuscript_number for k in matched_keys):
                try:
                    cur_url, cur_html = self._switch_queue_http(
                        session, cur_html, cur_url, email_entry["href"], timeout
                    )
                    email_items = parse_recent_emails(cur_html, cur_url)
                    for key in matched_keys:
                        snap, links = gathered[key]
                        if not snap.manuscript_number:
                            continue
                        seen = {item["key"] for item in links}
                        for em in email_items:
                            if (
                                correspondence.scholarone_subject_matches_ms(em["subject"], snap.manuscript_number)
                                and em["key"] not in seen
                            ):
                                links.append({"key": em["key"], "label": em["subject"], "href": em["href"]})
                                seen.add(em["key"])
                except requests.RequestException:
                    pass

            snapshots: list[ManuscriptSnapshot] = []
            for key in matched_keys:
                snap, links = gathered[key]
                if links:
                    skip_keys = existing_letter_keys_for_snapshot(
                        data_dir,
                        account.username,
                        account.journal_slug,
                        snap.stable_id,
                        docid=snap.docid,
                    )
                    fetched = correspondence.fetch_scholarone_letters_http(
                        session,
                        cur_url,
                        links,
                        skip_keys,
                        expected_host=BASE_HOST,
                        timeout=timeout,
                    )
                    if fetched:
                        snap = replace(snap, letters=tuple(fetched))
                snapshots.append(snap)
            return snapshots
        except requests.RequestException as exc:
            safe_err = redact_sensitive_text(str(exc), (account.secret,))
            raise ProviderFetchError(
                f"[{account.journal_slug}] Network error while reading ScholarOne queues: {safe_err}"
            ) from exc
