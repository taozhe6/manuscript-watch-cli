"""Local CSV status transition ledger and offline query helpers."""

from __future__ import annotations

import csv
from datetime import datetime
import os
from pathlib import Path
import tempfile
from typing import Any

from manuscript_watch_cli import correspondence
from manuscript_watch_cli.models import (
    ConfigError,
    ManuscriptSnapshot,
    TransitionResult,
    sanitize_token,
)

LEDGER_COLUMNS = [
    "Timestamp",
    "Provider",
    "Journal",
    "JournalName",
    "Username",
    "Category",
    "ManuscriptNumber",
    "Title",
    "InitialDateSubmitted",
    "StatusDate",
    "Status",
]


def _make_row(checked_at: str, snapshot: ManuscriptSnapshot, status: str, status_date: str) -> dict[str, str]:
    return {
        "Timestamp": checked_at,
        "Provider": snapshot.provider,
        "Journal": snapshot.journal,
        "JournalName": snapshot.journal_name,
        "Username": snapshot.username,
        "Category": snapshot.category,
        "ManuscriptNumber": snapshot.manuscript_number,
        "Title": snapshot.title,
        "InitialDateSubmitted": snapshot.initial_date_submitted,
        "StatusDate": status_date,
        "Status": status,
    }


def _candidate_prefixes(stable_id: str, docid: str = "", guid: str = "") -> list[str]:
    prefixes = [f"{stable_id}_"]
    if docid.strip():
        draft_doc = f"docid_{sanitize_token(docid.strip(), max_length=24)}_"
        if draft_doc not in prefixes:
            prefixes.append(draft_doc)
    if guid.strip():
        draft_guid = f"guid_{sanitize_token(guid.strip(), max_length=24)}_"
        if draft_guid not in prefixes:
            prefixes.append(draft_guid)
    return prefixes


def _find_matching_ledger_dir(
    journal_dir: Path,
    stable_id: str,
    *,
    docid: str = "",
    guid: str = "",
) -> Path | None:
    if not journal_dir.exists():
        return None
    children = [child for child in journal_dir.iterdir() if child.is_dir()]
    for prefix in _candidate_prefixes(stable_id, docid=docid, guid=guid):
        for child in children:
            if child.name.startswith(prefix):
                return child
    return None


def _ensure_within_data_dir(data_dir: Path, candidate: Path) -> Path:
    root = data_dir.resolve()
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ConfigError(f"Refusing ledger path outside data_dir ({root}): {resolved}") from exc
    return candidate


def _missing_stage_tail(
    existing: list[dict[str, str]], stages: tuple[tuple[str, str], ...]
) -> list[tuple[str, str]]:
    existing_pairs = [(row.get("Status", ""), row.get("StatusDate", "")) for row in existing]
    if not existing_pairs:
        return list(stages)
    stage_list = list(stages)
    max_overlap = min(len(existing_pairs), len(stage_list))
    for k in range(max_overlap, 0, -1):
        if existing_pairs[-k:] == stage_list[:k]:
            return stage_list[k:]
    if existing_pairs[-1] in stage_list:
        idx = len(stage_list) - 1 - stage_list[::-1].index(existing_pairs[-1])
        return stage_list[idx + 1 :]
    pos = 0
    matched_prefix = 0
    for pair in stage_list:
        while pos < len(existing_pairs) and existing_pairs[pos] != pair:
            pos += 1
        if pos < len(existing_pairs):
            matched_prefix += 1
            pos += 1
        else:
            break
    if matched_prefix > 0:
        return stage_list[matched_prefix:]
    return stage_list


def existing_letter_keys_for_snapshot(
    data_dir: Path | None,
    username: str,
    journal: str,
    stable_id: str,
    *,
    docid: str = "",
    guid: str = "",
) -> set[str]:
    if data_dir is None or not data_dir.exists():
        return set()
    journal_dir = _ensure_within_data_dir(
        data_dir,
        data_dir / sanitize_token(username, 60) / sanitize_token(journal, 40),
    )
    matched_dir = _find_matching_ledger_dir(journal_dir, stable_id, docid=docid, guid=guid)
    if matched_dir is not None:
        _ensure_within_data_dir(data_dir, matched_dir)
        letters_file = matched_dir / "letters.md"
        if letters_file.exists():
            return correspondence.saved_letter_keys(
                correspondence.load_saved_letters(letters_file)
            )
    return set()


def _persist_snapshot_letters(
    active_dir: Path, snapshot: ManuscriptSnapshot, *, dry_run: bool
) -> tuple[str, tuple[dict[str, Any], ...]]:
    letters_file = active_dir / "letters.md"
    existing_letters = correspondence.load_saved_letters(letters_file)
    merged_letters, new_letters = correspondence.merge_letters(
        existing_letters, list(snapshot.letters)
    )
    if not dry_run and merged_letters and (new_letters or merged_letters != existing_letters):
        active_dir.mkdir(parents=True, exist_ok=True)
        markdown = correspondence.render_letters_markdown(
            snapshot.journal_name,
            snapshot.manuscript_number,
            snapshot.title,
            merged_letters,
        )
        correspondence.write_letters_markdown(letters_file, markdown)
    resolved_path = (
        str(letters_file)
        if letters_file.exists() or (not dry_run and bool(merged_letters))
        else ""
    )
    return resolved_path, tuple(new_letters)


def record_snapshot(
    data_dir: Path,
    snapshot: ManuscriptSnapshot,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> TransitionResult:
    checked_dt = now or datetime.now()
    checked_at = checked_dt.strftime("%Y-%m-%d %H:%M:%S")

    journal_dir = _ensure_within_data_dir(
        data_dir,
        data_dir
        / sanitize_token(snapshot.username, 60)
        / sanitize_token(snapshot.journal, 40),
    )
    prefix = f"{snapshot.stable_id}_"
    target_dir = _ensure_within_data_dir(
        data_dir,
        journal_dir / f"{prefix}{sanitize_token(snapshot.title, 72)}",
    )
    active_dir = target_dir

    matched_child = _find_matching_ledger_dir(
        journal_dir,
        snapshot.stable_id,
        docid=snapshot.docid,
        guid=snapshot.guid,
    )
    if matched_child is not None:
        _ensure_within_data_dir(data_dir, matched_child)
        if not dry_run and matched_child != target_dir and not target_dir.exists():
            try:
                matched_child.rename(target_dir)
                active_dir = target_dir
            except OSError:
                active_dir = matched_child
        else:
            active_dir = matched_child

    csv_path = active_dir / "history.csv"
    existing: list[dict[str, str]] = []
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            existing = list(csv.DictReader(handle))

    stages = snapshot.stage_history or ((snapshot.status, snapshot.status_date),)

    if not existing:
        seed_rows = [_make_row(checked_at, snapshot, st, dt) for st, dt in stages]
        if not dry_run:
            active_dir.mkdir(parents=True, exist_ok=True)
            _write_csv(csv_path, seed_rows)
        letters_path, new_letters = _persist_snapshot_letters(
            active_dir, snapshot, dry_run=dry_run
        )
        return TransitionResult(
            change="created",
            snapshot=snapshot,
            previous_status="",
            previous_status_date="",
            checked_at=checked_at,
            history_path=str(csv_path),
            letters_path=letters_path,
            new_letters=new_letters,
        )

    last = existing[-1]
    prev_status = last.get("Status", "")
    prev_date = last.get("StatusDate", "")
    prev_ms_number = last.get("ManuscriptNumber", "")

    if snapshot.stage_history:
        missing = _missing_stage_tail(existing, snapshot.stage_history)
        if not missing and prev_ms_number == snapshot.manuscript_number:
            letters_path, new_letters = _persist_snapshot_letters(
                active_dir, snapshot, dry_run=dry_run
            )
            return TransitionResult(
                change="letter_updated" if new_letters else "unchanged",
                snapshot=snapshot,
                previous_status=prev_status,
                previous_status_date=prev_date,
                checked_at=checked_at,
                history_path=str(csv_path),
                letters_path=letters_path,
                new_letters=new_letters,
            )
        if not dry_run:
            active_dir.mkdir(parents=True, exist_ok=True)
            rows_to_add = missing or [(snapshot.status, snapshot.status_date)]
            existing.extend(_make_row(checked_at, snapshot, st, dt) for st, dt in rows_to_add)
            _write_csv(csv_path, existing)
        letters_path, new_letters = _persist_snapshot_letters(
            active_dir, snapshot, dry_run=dry_run
        )
        return TransitionResult(
            change="updated",
            snapshot=snapshot,
            previous_status=prev_status,
            previous_status_date=prev_date,
            checked_at=checked_at,
            history_path=str(csv_path),
            letters_path=letters_path,
            new_letters=new_letters,
        )

    if (
        prev_status == snapshot.status
        and prev_date == snapshot.status_date
        and prev_ms_number == snapshot.manuscript_number
    ):
        letters_path, new_letters = _persist_snapshot_letters(
            active_dir, snapshot, dry_run=dry_run
        )
        return TransitionResult(
            change="letter_updated" if new_letters else "unchanged",
            snapshot=snapshot,
            previous_status=prev_status,
            previous_status_date=prev_date,
            checked_at=checked_at,
            history_path=str(csv_path),
            letters_path=letters_path,
            new_letters=new_letters,
        )

    if not dry_run:
        active_dir.mkdir(parents=True, exist_ok=True)
        existing.append(_make_row(checked_at, snapshot, snapshot.status, snapshot.status_date))
        _write_csv(csv_path, existing)
    letters_path, new_letters = _persist_snapshot_letters(
        active_dir, snapshot, dry_run=dry_run
    )

    return TransitionResult(
        change="updated",
        snapshot=snapshot,
        previous_status=prev_status,
        previous_status_date=prev_date,
        checked_at=checked_at,
        history_path=str(csv_path),
        letters_path=letters_path,
        new_letters=new_letters,
    )


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ledger.", suffix=".tmp.csv", dir=str(path.parent))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=LEDGER_COLUMNS)
            writer.writeheader()
            for row in rows:
                writer.writerow({col: row.get(col, "") for col in LEDGER_COLUMNS})
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def iter_ledger_files(data_dir: Path) -> list[Path]:
    if not data_dir.exists():
        return []
    return sorted(data_dir.glob("*/*/*/history.csv"))


def list_latest_records(
    data_dir: Path,
    *,
    journal_filter: str = "",
    manuscript_filter: str = "",
) -> list[dict[str, Any]]:
    j_norm = journal_filter.strip().casefold()
    m_norm = manuscript_filter.strip().casefold()
    summaries: list[dict[str, Any]] = []

    for csv_file in iter_ledger_files(data_dir):
        with csv_file.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        if not rows:
            continue
        last = rows[-1]
        journal = last.get("Journal", "") or csv_file.parent.parent.name
        ms_num = last.get("ManuscriptNumber", "")
        title = last.get("Title", "")

        if j_norm and j_norm not in journal.casefold() and j_norm not in last.get("JournalName", "").casefold():
            continue
        if m_norm and m_norm not in ms_num.casefold() and m_norm not in title.casefold():
            continue

        letters_file = csv_file.parent / "letters.md"
        saved_letters = (
            correspondence.load_saved_letters(letters_file) if letters_file.exists() else []
        )

        summaries.append({
            "journal": journal,
            "journal_name": last.get("JournalName", "") or journal,
            "username": last.get("Username", "") or csv_file.parent.parent.parent.name,
            "manuscript_number": ms_num,
            "title": title,
            "status": last.get("Status", ""),
            "status_date": last.get("StatusDate", ""),
            "initial_date_submitted": last.get("InitialDateSubmitted", ""),
            "last_recorded_at": last.get("Timestamp", ""),
            "transitions": len(rows),
            "history_path": str(csv_file),
            "letters_count": len(saved_letters),
            "letters_path": str(letters_file) if letters_file.exists() else "",
        })

    summaries.sort(key=lambda item: (item["journal"], item["manuscript_number"], item["title"]))
    return summaries


def list_history_events(
    data_dir: Path,
    *,
    query: str = "",
    limit: int = 50,
) -> list[dict[str, Any]]:
    q_norm = query.strip().casefold()
    events: list[dict[str, Any]] = []

    for csv_file in iter_ledger_files(data_dir):
        with csv_file.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        journal_fallback = csv_file.parent.parent.name
        for row in rows:
            journal = row.get("Journal", "") or journal_fallback
            ms_num = row.get("ManuscriptNumber", "")
            title = row.get("Title", "")
            if q_norm and not any(
                q_norm in field.casefold()
                for field in (journal, row.get("JournalName", ""), ms_num, title, row.get("Status", ""))
            ):
                continue
            events.append({
                "timestamp": row.get("Timestamp", ""),
                "journal": journal,
                "manuscript_number": ms_num,
                "status": row.get("Status", ""),
                "status_date": row.get("StatusDate", ""),
                "title": title,
            })

    events.sort(key=lambda item: item["timestamp"], reverse=True)
    return events[:limit] if limit > 0 else events
