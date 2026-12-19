"""Extract, deduplicate, and persist multi-round portal editorial correspondence (`letters.md`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit


BEIJING_TZ = timezone(timedelta(hours=8))

ENTRY_BLOCK_RE = re.compile(
    r"<!--\s*letter-entry\s+(\{.*?\})\s*-->\n(.*?)\n<!--\s*/letter-entry\s*-->",
    re.S,
)


def _soup(markup: str):
    from bs4 import BeautifulSoup
    return BeautifulSoup(markup, "lxml")


def _redact_url_query(message: str) -> str:
    return re.sub(r"(https?://[^\s?]+)\?[^\s]+", r"\1?[REDACTED]", message or "")


def now_utc8_str() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")


def compact_spaces(text: str) -> str:
    return " ".join((text or "").split())


def clean_multiline_text(raw: str) -> str:
    text = re.sub(r"<a\b[^>]*>\s*<img\b[^>]*>\s*</a>", "", raw or "", flags=re.I)
    text = re.sub(r"<img\b[^>]*>", "", text, flags=re.I)
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    collapsed = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", collapsed)


def html_fragment_to_text(node: Any) -> str:
    if node is None:
        return ""
    fragment = _soup(str(node))
    for junk in fragment.select("script, style, img, #onetrust-consent-sdk"):
        junk.decompose()
    for br in fragment.find_all("br"):
        br.replace_with("\n")
    for block in fragment.find_all(["p", "div", "li", "tr", "h1", "h2", "h3", "h4"]):
        block.insert_before("\n")
        block.insert_after("\n")
    return clean_multiline_text(fragment.get_text())


def _escape_entry_markers(body: str) -> str:
    escaped = re.sub(
        r"&((?:amp;)*lt;!--\s*/?letter-entry\b)",
        r"&amp;\1",
        body or "",
        flags=re.I,
    )
    return re.sub(
        r"<!--(\s*/?letter-entry\b)",
        r"&lt;!--\1",
        escaped,
        flags=re.I,
    )


def _unescape_entry_markers(body: str) -> str:
    unescaped = re.sub(
        r"&lt;!--(\s*/?letter-entry\b)",
        r"<!--\1",
        body or "",
        flags=re.I,
    )
    return re.sub(
        r"&amp;((?:amp;)*lt;!--\s*/?letter-entry\b)",
        r"&\1",
        unescaped,
        flags=re.I,
    )


def letter_fingerprint(letter: dict[str, Any]) -> str:
    subject = compact_spaces(str(letter.get("subject", ""))).casefold()
    body = re.sub(r"\s+", " ", str(letter.get("body") or "").strip()).casefold()
    return hashlib.sha1(f"{subject}\n{body}".encode("utf-8")).hexdigest()[:16]


def load_saved_letters(letter_path: str | Path) -> list[dict[str, Any]]:
    path = Path(letter_path)
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    letters: list[dict[str, Any]] = []
    for meta_raw, block in ENTRY_BLOCK_RE.findall(text):
        try:
            meta = json.loads(meta_raw)
        except ValueError:
            continue
        lines = block.splitlines()
        idx = 0
        if idx < len(lines) and lines[idx].startswith("## "):
            idx += 1
        if idx < len(lines) and not lines[idx].strip():
            idx += 1
        while idx < len(lines) and re.match(r"^-\s*\*\*(?:来源入口|发件方|收件方|本地归档)\*\*:", lines[idx]):
            idx += 1
        while idx < len(lines) and not lines[idx].strip():
            idx += 1
        body = _unescape_entry_markers("\n".join(lines[idx:]).strip())
        letters.append({
            "keys": list(dict.fromkeys(meta.get("keys") or [])),
            "label": meta.get("label", ""),
            "date": meta.get("date", ""),
            "subject": meta.get("subject", ""),
            "to": meta.get("to", ""),
            "from": meta.get("from", ""),
            "recorded_at": meta.get("recorded_at", ""),
            "body": body,
        })
    return letters


def saved_letter_keys(letters: list[dict[str, Any]]) -> set[str]:
    return {str(key) for item in letters for key in item.get("keys", []) if key}


def merge_letters(
    existing: list[dict[str, Any]], fetched: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    preserved = [dict(item, keys=list(item.get("keys", []))) for item in existing]
    existing_groups_by_fp: dict[str, list[dict[str, Any]]] = {}
    for copy_item in preserved:
        existing_groups_by_fp.setdefault(letter_fingerprint(copy_item), []).append(copy_item)

    new_entries: list[dict[str, Any]] = []
    new_by_fp: dict[str, dict[str, Any]] = {}
    touched_existing = False

    for raw in fetched:
        if not str(raw.get("body") or "").strip():
            continue
        fp = letter_fingerprint(raw)
        incoming_keys = [
            str(k) for k in (raw.get("keys") or ([raw["key"]] if raw.get("key") else [])) if k
        ]
        if fp in existing_groups_by_fp:
            group = existing_groups_by_fp[fp]
            known_keys = {k for entry in group for k in entry["keys"]}
            target = group[0]
            for k in incoming_keys:
                if k not in known_keys:
                    target["keys"].append(k)
                    known_keys.add(k)
                    touched_existing = True
            continue
        if fp in new_by_fp:
            target = new_by_fp[fp]
            for k in incoming_keys:
                if k not in target["keys"]:
                    target["keys"].append(k)
            continue
        entry = {
            "keys": list(dict.fromkeys(incoming_keys)),
            "label": str(raw.get("label", "")),
            "date": str(raw.get("date", "")),
            "subject": str(raw.get("subject", "")),
            "to": str(raw.get("to", "")),
            "from": str(raw.get("from", "")),
            "recorded_at": str(raw.get("recorded_at") or now_utc8_str()),
            "body": str(raw["body"]).strip(),
        }
        new_by_fp[fp] = entry
        new_entries.append(entry)

    merged = new_entries + preserved
    if not new_entries and not touched_existing:
        return existing, []
    return merged, new_entries


def render_letters_markdown(
    journal_name: str, manuscript_number: str, title: str, letters: list[dict[str, Any]]
) -> str:
    heading_id = manuscript_number or title or "Manuscript"
    lines = [
        f"# 编辑部来信记录 ({heading_id})",
        "",
        f"- **期刊**: {journal_name}",
        f"- **题目**: {title}",
    ]
    if manuscript_number:
        lines.append(f"- **稿号**: {manuscript_number}")
    lines.append("")

    for idx, item in enumerate(letters, start=1):
        meta = {
            "keys": item.get("keys", []),
            "label": item.get("label", ""),
            "date": item.get("date", ""),
            "subject": item.get("subject", ""),
            "to": item.get("to", ""),
            "from": item.get("from", ""),
            "recorded_at": item.get("recorded_at", ""),
        }
        header_parts = [
            p
            for p in (
                item.get("date", ""),
                item.get("subject") or item.get("label") or "编辑部来信",
            )
            if p
        ]
        lines.append(f"<!-- letter-entry {json.dumps(meta, ensure_ascii=False)} -->")
        lines.append(f"## [{idx}] {' | '.join(header_parts)}")
        lines.append("")
        if item.get("label"):
            lines.append(f"- **来源入口**: {item['label']}")
        if item.get("from"):
            lines.append(f"- **发件方**: {item['from']}")
        if item.get("to"):
            lines.append(f"- **收件方**: {item['to']}")
        if item.get("recorded_at"):
            lines.append(f"- **本地归档**: {item['recorded_at']}")
        lines.append("")
        lines.append(_escape_entry_markers(str(item.get("body", "")).strip()))
        lines.append("<!-- /letter-entry -->")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_letters_markdown(letter_path: str | Path, content: str) -> None:
    destination = Path(letter_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp.md")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(destination)


def extract_em_letter_links(action_cell: Any) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for anchor in action_cell.find_all("a", href=True):
        href = anchor["href"]
        label = compact_spaces(anchor.get_text(" ", strip=True)) or "View Letter"
        lid, lsid = "", ""
        m_pop = re.search(
            r"(?:popupLetter|viewAuthorInvLetter)\(\s*(\d+)\s*,\s*['\"](\{?[^'\"}]+\}?)['\"]",
            href,
            re.I,
        )
        if m_pop:
            lid, lsid = m_pop.group(1), m_pop.group(2)
        elif "viewletter.aspx" in href.lower():
            qs = parse_qs(urlsplit(href).query)
            lid = (qs.get("id") or [""])[0]
            lsid = (qs.get("lsid") or [""])[0]
        if not (lid and lsid):
            continue
        key = f"em:{lid}"
        if key in seen:
            continue
        seen.add(key)
        links.append({
            "key": key,
            "id": lid,
            "lsid": lsid,
            "label": label,
            "rel_url": f"ViewLetter.aspx?id={lid}&lsid={lsid}",
        })
    return links


def parse_em_letter_html(
    html: str, key: str, label: str = "View Decision Letter"
) -> dict[str, Any] | None:
    soup = _soup(html)
    body_node = soup.find(id="divLetterContents") or soup.find(id="divLetterPrintContents")
    if body_node is None:
        return None
    body = html_fragment_to_text(body_node)
    if not body:
        return None
    header_map: dict[str, str] = {}
    header_node = soup.find(id="divLetterHeader") or soup.find(id="tblHeader")
    if header_node is not None:
        for tr in header_node.find_all("tr"):
            cells = [compact_spaces(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
            if len(cells) >= 2:
                header_map[cells[0].rstrip(":").casefold()] = cells[1]
    return {
        "key": key,
        "keys": [key],
        "label": label,
        "date": header_map.get("date", ""),
        "to": header_map.get("to", ""),
        "from": header_map.get("from", ""),
        "subject": header_map.get("subject", ""),
        "recorded_at": now_utc8_str(),
        "body": body,
    }


def extract_ejp_letter_links(html: str, origin_url: str) -> list[dict[str, str]]:
    soup = _soup(html)
    candidates: list[dict[str, Any]] = []
    for anchor in soup.select("a[href]"):
        href = anchor.get("href", "")
        if "form_type=view_decision_letter" not in href.lower():
            continue
        label = compact_spaces(anchor.get_text(" ", strip=True)) or "View Decision Letter"
        base = anchor.find_previous("base", href=True)
        resolved = (
            urljoin(urljoin(origin_url, base["href"]), href) if base else urljoin(origin_url, href)
        )
        qs = parse_qs(urlsplit(resolved).query)
        stable_parts = [
            f"{name}={qs[name][0]}"
            for name in ("j_id", "ms_id", "ms_rev_no", "letter_id", "decision_id", "seq")
            if qs.get(name) and qs[name][0]
        ]
        if stable_parts:
            key = "ejp:" + "&".join(stable_parts)
        else:
            fallback_seed = f"{(qs.get('ms_id_key') or [''])[0]}|{label}"
            key = "ejp:" + hashlib.sha1(fallback_seed.encode("utf-8")).hexdigest()[:12]
        is_summary_dup = "add_close_window_button" in qs
        candidates.append({
            "key": key,
            "label": label,
            "href": resolved,
            "is_summary_dup": is_summary_dup,
        })

    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in candidates:
        key = item["key"]
        if key not in by_key:
            by_key[key] = item
            order.append(key)
        elif by_key[key]["is_summary_dup"] and not item["is_summary_dup"]:
            by_key[key] = item
    return [{k: v for k, v in by_key[key].items() if k != "is_summary_dup"} for key in order]


def parse_ejp_letter_html(
    html: str, key: str, label: str = "View Decision Letter"
) -> dict[str, Any] | None:
    soup = _soup(html)
    table = soup.select_one("table.dump_email_body")
    if table is None:
        return None
    fields: dict[str, str] = {}
    body = ""
    rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
    for tr in rows:
        cells = tr.find_all(["th", "td"], recursive=False)
        if len(cells) < 2:
            continue
        name = compact_spaces(cells[0].get_text(" ", strip=True)).rstrip(":").casefold()
        if name == "message":
            body = html_fragment_to_text(cells[1])
        else:
            fields[name] = compact_spaces(cells[1].get_text(" ", strip=True))
    if not body:
        return None
    return {
        "key": key,
        "keys": [key],
        "label": label,
        "date": fields.get("date") or fields.get("last sent", ""),
        "to": fields.get("to", ""),
        "from": fields.get("from", ""),
        "subject": fields.get("subject", ""),
        "recorded_at": now_utc8_str(),
        "body": body,
    }


def fetch_em_letters_http(
    session: Any,
    base_url: str,
    referer_url: str,
    links: list[dict[str, str]],
    skip_keys: set[str],
    headers: dict[str, str] | None = None,
    timeout: int = 20,
) -> list[dict[str, Any]]:
    fetched: list[dict[str, Any]] = []
    expected_host = (urlsplit(base_url).hostname or "").lower().removeprefix("www.")
    req_headers = dict(headers or {})
    req_headers["Referer"] = referer_url
    for link in links:
        if link["key"] in skip_keys:
            continue
        try:
            url = urljoin(base_url, link["rel_url"])
            resp = session.get(url, headers=req_headers, timeout=timeout)
            resp.raise_for_status()
            parsed = parse_em_letter_html(resp.text, link["key"], link["label"])
            if parsed is None:
                soup = _soup(resp.text)
                iframe = soup.find("iframe", id="content", src=True)
                if iframe and iframe["src"]:
                    inner_url = urljoin(resp.url, iframe["src"])
                    inner_host = (urlsplit(inner_url).hostname or "").lower().removeprefix("www.")
                    if inner_host == expected_host:
                        inner = session.get(
                            inner_url, headers={"Referer": resp.url}, timeout=timeout
                        )
                        inner.raise_for_status()
                        parsed = parse_em_letter_html(inner.text, link["key"], link["label"])
            if parsed is not None:
                fetched.append(parsed)
        except Exception as error:
            print(
                f"mwatch: skipped EM letter {link['key']}: {_redact_url_query(str(error))}",
                file=sys.stderr,
            )
    return fetched


def fetch_ejp_letters_http(
    session: Any,
    referer_url: str,
    links: list[dict[str, str]],
    skip_keys: set[str],
    expected_host: str,
    timeout: int = 20,
) -> list[dict[str, Any]]:
    fetched: list[dict[str, Any]] = []
    for link in links:
        if link["key"] in skip_keys:
            continue
        if (urlsplit(link["href"]).hostname or "").lower() != expected_host.lower():
            continue
        try:
            resp = session.get(link["href"], headers={"Referer": referer_url}, timeout=timeout)
            resp.raise_for_status()
            if (urlsplit(resp.url).hostname or "").lower() != expected_host.lower():
                continue
            parsed = parse_ejp_letter_html(resp.text, link["key"], link["label"])
            if parsed is not None:
                fetched.append(parsed)
        except Exception as error:
            print(
                f"mwatch: skipped EJP letter {link['key']}: {_redact_url_query(str(error))}",
                file=sys.stderr,
            )
    return fetched


def _decode_cf_email_hex(hex_str: str) -> str:
    cleaned = (hex_str or "").strip()
    if len(cleaned) < 4 or len(cleaned) % 2 != 0:
        return ""
    try:
        key = int(cleaned[:2], 16)
        return "".join(
            chr(int(cleaned[i : i + 2], 16) ^ key) for i in range(2, len(cleaned), 2)
        )
    except ValueError:
        return ""


def _decode_cf_emails_in_soup(soup: Any) -> None:
    for node in soup.select("[data-cfemail]"):
        decoded = _decode_cf_email_hex(node.get("data-cfemail", ""))
        if decoded:
            node.replace_with(decoded)


def _scholarone_stable_url_id(resolved_url: str, origin_url: str) -> str:
    u = urlsplit(resolved_url)
    origin_parts = [p for p in urlsplit(origin_url).path.strip("/").split("/") if p]
    site_prefix = f"/{origin_parts[0].lower()}" if origin_parts else ""
    rel_path = u.path.rstrip("/")
    if site_prefix and rel_path.lower() == site_prefix:
        rel_path = ""
    qs = parse_qs(u.query, keep_blank_values=False)
    stable_qs = []
    for k in sorted(qs):
        kl = k.lower()
        if kl in ("xik", "xik_postact", "_", "timestamp"):
            continue
        vals = [v for v in qs[k] if not v.lower().startswith("xik_")]
        if vals:
            stable_qs.append(f"{kl}={','.join(vals)}")
    pieces = [p for p in (rel_path, "&".join(stable_qs)) if p]
    return "?".join(pieces)


def scholarone_subject_matches_ms(subject: str, manuscript_number: str) -> bool:
    ms = (manuscript_number or "").strip()
    if not ms:
        return False
    pattern = re.compile(
        r"(?<![A-Za-z0-9_.-])"
        + re.escape(ms)
        + r"(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9])",
        re.I,
    )
    return bool(pattern.search(subject or ""))


def extract_scholarone_letter_links(
    container: Any, origin_url: str, fallback_seed: str = ""
) -> list[dict[str, str]]:
    if container is None:
        return []
    origin_root = f"{urlsplit(origin_url).scheme}://{urlsplit(origin_url).netloc}/"
    raw_candidates = []
    for anchor in container.find_all("a"):
        raw_js = " ".join(filter(None, [anchor.get("href", ""), anchor.get("onclick", "")]))
        if "popwindow" not in raw_js.lower():
            continue
        m_pop = re.search(
            r"popWindow\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*['\"]([^'\"]*)['\"])?",
            raw_js,
            re.I,
        )
        if not m_pop:
            continue
        rel_target = m_pop.group(1).strip()
        win_name = (m_pop.group(2) or "").strip().lower()
        label = compact_spaces(anchor.get_text(" ", strip=True)) or "View Decision Letter"
        if "proof" in win_name or re.fullmatch(r"view\s+submission", label, re.I):
            continue
        resolved = urljoin(origin_root, rel_target.lstrip("/"))
        row = anchor.find_parent("tr")
        opt_td = row.find("td", attrs={"data-option": True}) if row is not None else None
        option_id = (
            (anchor.get("data-option") or "").strip()
            or ((opt_td.get("data-option") or "").strip() if opt_td is not None else "")
        )
        stable_url_id = _scholarone_stable_url_id(resolved, origin_url)
        raw_candidates.append((option_id, stable_url_id, label, resolved))

    links = []
    seen = set()
    for option_id, stable_url_id, label, resolved in raw_candidates:
        if stable_url_id and option_id:
            digest = hashlib.sha1(f"{option_id}|{stable_url_id}".encode("utf-8")).hexdigest()[:12]
            key = f"s1:{option_id}:{digest}"
        elif stable_url_id:
            digest = hashlib.sha1(stable_url_id.encode("utf-8")).hexdigest()[:14]
            key = f"s1:url:{digest}"
        else:
            transient = hashlib.sha1(f"{fallback_seed}|{label}|{resolved}".encode("utf-8")).hexdigest()[:14]
            key = f"ephemeral:s1:{transient}"
        if key in seen:
            continue
        seen.add(key)
        links.append({"key": key, "label": label, "href": resolved})
    return links


def parse_scholarone_letter_html(
    html: str, key: str, label: str = "View Decision Letter"
) -> dict[str, Any] | None:
    soup = _soup(html)
    _decode_cf_emails_in_soup(soup)
    fields: dict[str, str] = {}
    body = ""
    for tr in soup.find_all("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        if len(cells) < 2:
            continue
        first_text = compact_spaces(cells[0].get_text(" ", strip=True)).rstrip(":").casefold()
        if first_text in ("from", "to", "cc", "date", "sent", "subject"):
            fields[first_text] = compact_spaces(cells[1].get_text(" ", strip=True))
        elif first_text in ("body", "message"):
            candidate = html_fragment_to_text(cells[1])
            if candidate:
                body = candidate
    if not body:
        for tr in soup.find_all("tr"):
            cells = tr.find_all("td", recursive=False)
            if len(cells) == 1 and "tablelightcolor" in (cells[0].get("class") or []):
                if cells[0].find("table") is None:
                    candidate = html_fragment_to_text(cells[0])
                    if candidate and len(candidate) > len(body):
                        body = candidate
    if not body:
        return None
    date_val = fields.get("date") or fields.get("sent", "")
    if not date_val:
        first_line = body.splitlines()[0].strip()
        if re.fullmatch(r"\d{1,2}-[A-Za-z]{3}-\d{4}", first_line):
            date_val = first_line
    subject_val = fields.get("subject", "")
    persisted_key = key
    if key.startswith("ephemeral:"):
        persisted_key = "s1:fp:" + letter_fingerprint({"subject": subject_val, "body": body})
    return {
        "key": persisted_key,
        "keys": [persisted_key],
        "label": label,
        "date": date_val,
        "to": fields.get("to", ""),
        "from": fields.get("from", ""),
        "subject": subject_val,
        "recorded_at": now_utc8_str(),
        "body": body,
    }


def fetch_scholarone_letters_http(
    session: Any,
    referer_url: str,
    links: list[dict[str, str]],
    skip_keys: set[str],
    expected_host: str,
    timeout: int = 20,
) -> list[dict[str, Any]]:
    fetched: list[dict[str, Any]] = []
    for link in links:
        if link["key"] in skip_keys:
            continue
        if (urlsplit(link["href"]).hostname or "").lower() != expected_host.lower():
            continue
        try:
            resp = session.get(link["href"], headers={"Referer": referer_url}, timeout=timeout)
            resp.raise_for_status()
            if (urlsplit(resp.url).hostname or "").lower() != expected_host.lower():
                continue
            parsed = parse_scholarone_letter_html(resp.text, link["key"], link["label"])
            if parsed is not None:
                fetched.append(parsed)
        except Exception as error:
            print(
                f"mwatch: skipped ScholarOne letter {link['key']}: {_redact_url_query(str(error))}",
                file=sys.stderr,
            )
    return fetched
