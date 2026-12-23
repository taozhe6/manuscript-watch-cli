"""Pure-HTTP Editorial Manager provider."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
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

ALLOWED_HOSTS = ("www.editorialmanager.com", "editorialmanager.com")

BASE_URL = "https://www.editorialmanager.com"
DEFAULT_RETRIES = 3
RETRY_DELAY_SECONDS = 4.0
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
BANNER_RE = re.compile(
    r"(?:you\s+are\s+logged\s+in\s+as|logged\s+in\s+as)\s*:?\s*([^\r\n|<>]{2,90})",
    re.I,
)
PAGINATION_RE = re.compile(
    r"\bPage:\s*([\d,]+)\s+of\s+([\d,]+)\s*\(\s*([\d,]+)\s+total\b[^)]*\)",
    re.I,
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def build_page_url(url: str, page_number: int = 1) -> str:
    parsed = urlsplit(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    query["size1"] = ["500"]
    query["size2"] = ["500"]
    query["currentPage"] = [str(page_number)]
    return urlunsplit(parsed._replace(query=urlencode(query, doseq=True)))


def build_full_page_url(url: str) -> str:
    return build_page_url(url, page_number=1)


def _extract_login_form(html: str, current_url: str, default_action_url: str) -> tuple[str, dict[str, str]]:
    soup = BeautifulSoup(html, "lxml")
    form = soup.find("form", attrs={"name": "loginForm"}) or soup.find("form")
    fields: dict[str, str] = {}
    if not form:
        return default_action_url, fields
    method = (form.get("method") or "post").strip().lower()
    if method == "get":
        raise ProviderFetchError("Refusing to submit Editorial Manager credentials over HTTP GET.")
    raw_action = (form.get("action") or "").strip()
    action_url = urljoin(current_url, raw_action) if raw_action else default_action_url
    for inp in form.find_all("input"):
        name = inp.get("name")
        input_type = (inp.get("type") or "").lower()
        if name and input_type in ("hidden", "text", "password"):
            fields[name] = inp.get("value", "")
    return action_url, fields


def _extract_hidden_inputs(html: str) -> dict[str, str]:
    _, fields = _extract_login_form(html, BASE_URL, BASE_URL)
    return fields


def _is_login_screen(soup: BeautifulSoup) -> bool:
    if soup.select_one('input[type="password"]'):
        return True
    return soup.find("form", attrs={"name": "loginForm"}) is not None


def _verify_banner_identity(html: str, account: TargetAccount) -> None:
    if not EMAIL_RE.fullmatch(account.username.strip()):
        return
    match = BANNER_RE.search(html or "")
    if not match:
        return
    banner_emails = {m.group(0).casefold() for m in EMAIL_RE.finditer(match.group(1))}
    if banner_emails and account.username.strip().casefold() not in banner_emails:
        raise AuthenticationError(
            f"[{account.journal_slug}] Logged-in email ({sorted(banner_emails)[0]}) "
            f"does not match configured username ({account.username})."
        )


def _find_column(row: dict[str, str], candidates: list[str]) -> str:
    normalized = [
        (re.sub(r"[^a-z0-9]", "", key.casefold()), value.strip())
        for key, value in row.items()
    ]
    for token in candidates:
        for norm_key, val in normalized:
            if norm_key == token:
                return val
    for token in candidates:
        for norm_key, val in normalized:
            if "date" in norm_key and "date" not in token:
                continue
            if token in norm_key:
                return val
    return ""


def parse_author_menu(html: str, journal_base_url: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "lxml")
    if _is_login_screen(soup):
        raise AuthenticationError("AuthorMainMenu returned login form (session expired or unauthorized).")

    categories: list[dict[str, Any]] = []
    for link in soup.select("fieldset.datatablecontainer div.main_menu_item a[href]"):
        count_span = link.find_next_sibling("span", class_="count")
        if not count_span:
            continue
        match = re.search(r"\(([\d,]+)\)", count_span.get_text(strip=True))
        if not match:
            continue
        count = int(match.group(1).replace(",", ""))
        label = " ".join(link.get_text(" ", strip=True).split())
        categories.append({
            "label": label,
            "count": count,
            "url": urljoin(journal_base_url, link["href"]),
        })

    if not categories and not soup.select("fieldset.datatablecontainer"):
        raise ProviderFetchError("Unrecognized AuthorMainMenu layout.")
    return categories


def _parse_submission_rows(
    html: str,
    *,
    account: TargetAccount,
    category_label: str,
) -> list[tuple[ManuscriptSnapshot, list[dict[str, str]]]]:
    soup = BeautifulSoup(html, "lxml")
    if _is_login_screen(soup):
        raise AuthenticationError("Session expired while reading submission table.")

    table = soup.find("table", id="datatable") or soup.find("table", id="searchresults")
    if not table:
        raise ProviderFetchError(
            f"[{account.journal_slug}] Category {category_label!r} is missing table#datatable or table#searchresults."
        )

    thead = table.find("thead")
    tbody = table.find("tbody")
    if not thead or not tbody:
        raise ProviderFetchError(
            f"[{account.journal_slug}] Category {category_label!r} table is missing thead or tbody."
        )

    headers = [th.get_text(" ", strip=True) for th in thead.find_all("th")]
    if not any("title" in h.casefold() for h in headers):
        raise ProviderFetchError(
            f"[{account.journal_slug}] Category {category_label!r} table is missing a Title column."
        )
    is_draft_category = bool(
        re.search(r"\b(?:incomplete|draft|unsubmitted|sent\s+back)\b", category_label, re.I)
    )
    rows_out: list[tuple[ManuscriptSnapshot, list[dict[str, str]]]] = []

    for row_index, row in enumerate(tbody.find_all("tr"), 1):
        cells = [child for child in row.children if getattr(child, "name", None) == "td"]
        if len(cells) != len(headers):
            raise ProviderFetchError(
                f"[{account.journal_slug}] Category {category_label!r} row {row_index} column count "
                f"({len(cells)}) disagrees with header count ({len(headers)})."
            )

        col_map = {
            headers[idx]: " ".join(cells[idx].get_text(" ", strip=True).split())
            for idx in range(len(headers))
        }

        extracted_ms = ""
        extracted_guid = ""
        docid = ""
        for link in cells[0].find_all("a", href=True):
            href = link["href"]
            m_pdf = re.search(
                r"""viewAuthorPDFs\((\d+),\s*['"]([^'"]+)['"],\s*\d+,\s*['"]?\{?([^}'"]+)\}?['"]?\)""",
                href,
            )
            if m_pdf:
                docid = m_pdf.group(1)
                extracted_ms = m_pdf.group(2)
                extracted_guid = m_pdf.group(3)

            if not extracted_guid:
                m_letter = re.search(r"""popupLetter\(\d+,\s*['"]?\{?([^}'"]+)\}?['"]?\)""", href)
                if m_letter:
                    extracted_guid = m_letter.group(1)
            if not extracted_ms:
                m_sub = re.search(r"sub_num=([^&'\"]+)", href)
                if m_sub:
                    extracted_ms = m_sub.group(1)
            if not extracted_guid:
                m_msid = re.search(r"msid=\{([^}]+)\}", href)
                if m_msid:
                    extracted_guid = m_msid.group(1)
            if not docid:
                m_doc = re.search(r"docid=(\d+)", href)
                if m_doc:
                    docid = m_doc.group(1)

        ms_number = extracted_ms.strip() or _find_column(col_map, ["manuscriptnumber"])
        title = _find_column(col_map, ["title"]) or "Untitled"
        raw_status = _find_column(
            col_map,
            [
                "currentstatus",
                "manuscriptstatus",
                "currentmanuscriptstatus",
                "status",
                "finaldisposition",
                "disposition",
            ],
        )
        if not raw_status:
            if ms_number and not is_draft_category:
                raise ProviderFetchError(
                    f"[{account.journal_slug}] Category {category_label!r} manuscript {ms_number!r} "
                    "is missing status column content."
                )
            status = category_label
        else:
            status = raw_status
        status_date = _find_column(col_map, ["statusdate"])
        initial_submitted = _find_column(
            col_map, ["submissionbegan", "initialdate", "datesubmitted"]
        )

        snap = ManuscriptSnapshot(
            provider="editorial_manager",
            journal=account.journal_slug,
            journal_name=account.name,
            username=account.username,
            category=category_label,
            manuscript_number=ms_number,
            title=title,
            initial_date_submitted=initial_submitted,
            status_date=status_date,
            status=status,
            docid=docid,
            guid=extracted_guid,
        )
        letter_links = correspondence.extract_em_letter_links(cells[0])
        rows_out.append((snap, letter_links))

    return rows_out


def parse_submission_table(
    html: str,
    *,
    account: TargetAccount,
    category_label: str,
) -> list[ManuscriptSnapshot]:
    return [
        snap
        for snap, _ in _parse_submission_rows(
            html, account=account, category_label=category_label
        )
    ]


class EditorialManagerProvider:
    name = "editorial_manager"
    description = "Editorial Manager native HTTPS session (editorialmanager.com/<journal>/)"

    def _open_session(
        self,
        account: TargetAccount,
        *,
        timeout: int = 20,
        retries: int = DEFAULT_RETRIES,
        retry_delay: float = RETRY_DELAY_SECONDS,
    ) -> tuple[requests.Session, str]:
        base_url = f"{BASE_URL}/{account.journal_slug}/"
        default_url = urljoin(base_url, "default.aspx")
        login_page_url = urljoin(base_url, "login.asp")
        login_action_url = urljoin(base_url, "LoginAction.ashx")

        last_exc: Exception | None = None
        for attempt in range(1, retries + 1):
            session = requests.Session()
            session.headers.update(DEFAULT_HEADERS)
            install_same_host_redirect_guard(session, ALLOWED_HOSTS)
            try:
                verify_https_host(default_url, ALLOWED_HOSTS, context="bootstrap")
                session.get(default_url, timeout=timeout)
                verify_https_host(login_page_url, ALLOWED_HOSTS, context="login page")
                login_page = session.get(
                    login_page_url,
                    headers={"Referer": default_url},
                    timeout=timeout,
                )
                login_page.raise_for_status()
                verify_https_host(login_page.url, ALLOWED_HOSTS, context="login page response")

                target_action_url, payload = _extract_login_form(
                    login_page.text, login_page.url, login_action_url
                )
                verify_https_host(target_action_url, ALLOWED_HOSTS, context="credential submit")
                verify_https_host(login_action_url, ALLOWED_HOSTS, context="credential submit")
                payload["username"] = account.username
                payload["password"] = account.secret
                payload["role"] = "author"

                resp = session.post(
                    login_action_url,
                    data=payload,
                    headers={"Origin": BASE_URL, "Referer": login_page_url},
                    timeout=timeout,
                )
                resp.raise_for_status()
                verify_https_host(resp.url, ALLOWED_HOSTS, context="login response")
                body = resp.text

                if "acctLockedForm" in body or "AccountLocked" in body:
                    raise AuthenticationError(
                        f"[{account.journal_slug}] Editorial Manager account is temporarily locked; "
                        "aborting without retry."
                    )
                if "loginError" in body or "Invalid login" in body or "Login failed" in body:
                    raise AuthenticationError(
                        f"[{account.journal_slug}] Credentials rejected (journals requiring external "
                        "SSO/ORCID-only login are not supported by pure HTTP login)."
                    )
                if any(
                    marker in body
                    for marker in (
                        "AuthorMainMenu.aspx",
                        "ReviewerMainMenu.aspx",
                        "EditorMainMenu.aspx",
                        "PublisherMainMenu.aspx",
                    )
                ):
                    _verify_banner_identity(body, account)
                    return session, base_url
                if re.search(r"RequiredRegistrationQuestions\.(?:aspx|asp)", body, re.I) or re.search(
                    r"/requiredregistrationquestions\.(?:aspx|asp)$", urlsplit(resp.url).path, re.I
                ):
                    raise AuthenticationError(
                        f"[{account.journal_slug}] Editorial Manager requires completing registration questions "
                        "(RequiredRegistrationQuestions.aspx) in a browser before accessing MainMenu."
                    )

                raise AuthenticationError(
                    f"[{account.journal_slug}] Unexpected login response (no MainMenu redirect)."
                )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(retry_delay)

        safe_err = redact_sensitive_text(str(last_exc or ""), (account.secret,))
        raise ProviderFetchError(
            f"[{account.journal_slug}] Network failure after {retries} attempts: {safe_err}"
        )

    def verify_auth(self, account: TargetAccount, *, timeout: int = 20) -> None:
        self._open_session(account, timeout=timeout, retries=2, retry_delay=2.0)

    def fetch_submissions(
        self,
        account: TargetAccount,
        *,
        timeout: int = 20,
        data_dir: Path | None = None,
        manuscript_filter: str = "",
    ) -> list[ManuscriptSnapshot]:
        session, base_url = self._open_session(account, timeout=timeout)
        menu_url = urljoin(base_url, "AuthorMainMenu.aspx")
        ms_norm = manuscript_filter.strip().casefold()
        try:
            menu_resp = session.get(
                menu_url,
                headers={"Referer": urljoin(base_url, "default2.aspx")},
                timeout=timeout,
            )
            menu_resp.raise_for_status()
            _verify_banner_identity(menu_resp.text, account)
            categories = parse_author_menu(menu_resp.text, base_url)

            all_items: list[ManuscriptSnapshot] = []
            for cat in categories:
                if cat["count"] <= 0:
                    continue
                collected: dict[str, tuple[ManuscriptSnapshot, list[dict[str, str]], str]] = {}
                page_number = 1
                while len(collected) < cat["count"]:
                    if page_number > 25:
                        raise ProviderFetchError(
                            f"[{account.journal_slug}] Pagination loop in category {cat['label']!r}."
                        )
                    target_url = build_page_url(cat["url"], page_number=page_number)
                    resp = session.get(
                        target_url,
                        headers={"Referer": menu_url if page_number == 1 else cat["url"]},
                        timeout=timeout,
                    )
                    resp.raise_for_status()
                    page_rows = _parse_submission_rows(
                        resp.text, account=account, category_label=cat["label"]
                    )
                    page_matches = PAGINATION_RE.findall(
                        BeautifulSoup(resp.text, "lxml").get_text(" ", strip=True)
                    )
                    if page_matches:
                        cur_p, last_p, total_c = (
                            int(val.replace(",", "")) for val in page_matches[0]
                        )
                        if cur_p != page_number or cur_p > last_p or total_c != cat["count"]:
                            raise ProviderFetchError(
                                f"[{account.journal_slug}] Category {cat['label']!r} pagination total "
                                f"({total_c}) disagrees with menu count ({cat['count']})."
                            )
                    before = len(collected)
                    for snap, letter_links in page_rows:
                        if snap.stable_id in collected:
                            raise ProviderFetchError(
                                f"[{account.journal_slug}] Duplicate manuscript {snap.stable_id!r} "
                                f"in category {cat['label']!r}."
                            )
                        collected[snap.stable_id] = (snap, letter_links, resp.url)
                    if len(collected) == cat["count"]:
                        break
                    if len(collected) == before or len(collected) > cat["count"]:
                        raise ProviderFetchError(
                            f"[{account.journal_slug}] Category {cat['label']!r} row count "
                            f"({len(collected)}) disagrees with menu count ({cat['count']})."
                        )
                    page_number += 1

                for snap, letter_links, referer_url in collected.values():
                    matches = (
                        not ms_norm
                        or ms_norm in snap.manuscript_number.casefold()
                        or ms_norm in snap.title.casefold()
                    )
                    if not matches:
                        continue
                    if letter_links:
                        skip_keys = existing_letter_keys_for_snapshot(
                            data_dir,
                            account.username,
                            account.journal_slug,
                            snap.stable_id,
                            docid=snap.docid,
                            guid=snap.guid,
                        )
                        fetched = correspondence.fetch_em_letters_http(
                            session,
                            base_url,
                            referer_url,
                            letter_links,
                            skip_keys,
                            headers=DEFAULT_HEADERS,
                            timeout=timeout,
                        )
                        if fetched:
                            snap = replace(snap, letters=tuple(fetched))
                    all_items.append(snap)
            return all_items
        except requests.RequestException as exc:
            safe_err = redact_sensitive_text(str(exc), (account.secret,))
            raise ProviderFetchError(
                f"[{account.journal_slug}] Network error while reading submissions: {safe_err}"
            ) from exc
