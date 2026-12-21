"""``sanctum screen-time holidays`` — school-calendar holidays & exam sync.

Works for any household running Sanctum Screen Time (or preparing a standalone
``holidays.yaml`` offline via ``--file``):

* ``list``   — inspect configured holiday ranges, exam periods, and active status.
* ``add``    — add a single holiday or exam period (preview unless ``--apply``).
* ``remove`` — remove a holiday by name, including apostrophes/accents (preview
               unless ``--apply``).
* ``import`` — ingest school calendars from ``.ics`` / ``webcal://`` feeds,
               ``.yaml`` / ``.json`` packs, or text-extractable ``.pdf`` /
               newsletter files (preview diff table unless ``--apply``).

Safety invariants:
* Every mutation previews by default and writes only on ``--apply``.
* Remote URLs require ``https://`` (or ``webcal://`` upgraded to ``https://``).
* All user-supplied strings render via :class:`rich.text.Text` so markup or
  emoji shortcodes are never interpreted.
* Visual-only PDF grids that yield zero labeled event dates fail honestly with
  actionable guidance rather than guessing dates.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx
import yaml
from rich.console import Console
from rich.table import Table
from rich.text import Text

from sanctum_cli.errors import LocalError, UserError

console = Console()

ENV_HOLIDAYS_FILE = "SANCTUM_HOLIDAYS_FILE"
ENV_SCREEN_TIME_URL = "SANCTUM_SCREEN_TIME_URL"
ENV_SCREEN_TIME_TOKEN = "SANCTUM_SCREEN_TIME_TOKEN"
DEFAULT_SCREEN_TIME_URL = "http://127.0.0.1:4077"
DEFAULT_TOKEN_PATH = Path("~/.sanctum/secrets/screen-control-token")

HolidayKind = Literal["holiday", "exam"]

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_EXAM_RE = re.compile(
    r"(?i)(?:\bexams?\b|\bexamens?\b|p[ée]riode\s+d['\u2019]examens?|\b[ée]preuves?\b|\bmidterms?\b|\bfinals?\b)"
)
_DAY_OFF_RE = re.compile(
    r"(?i)(?:"
    r"\bholidays?\b|\bbreaks?\b|\bvacations?\b|\bvacances\b|"
    r"\bno\s+school\b|\bno\s+classes?\b|\bschool\s+closed\b|\bpas\s+de\s+cours\b|"
    r"\bpedagogical\b|\bped\s+day\b|\bpd\s+day\b|\bin[- ]service\b|"
    r"\bprofessional\s+development\b|\bteacher\s+work\s*day\b|\bstaff\s+development\b|"
    r"\bjourn[ée]e\s+p[ée]dagogique\b|\bp[ée]dagogique\b|\bcong[ée]s?\b|\brel[âa]che\b|"
    r"\bthanksgiving\b|\baction\s+de\s+gr[âa]ce\b|\bchristmas\b|\bno[ëe]l\b|"
    r"\bnew\s+year|\bjour\s+de\s+l['\u2019]an\b|\beaster\b|\bp[âa]ques\b|\bgood\s+friday\b|"
    r"\blabou?r\s+day\b|\bf[êe]te\s+du\s+travail\b|\bmemorial\s+day\b|"
    r"\bpatriotes\b|\bf[êe]te\s+nationale\b|\bcanada\s+day\b|\bfamily\s+day\b|"
    r"\bcivic\s+holiday\b|\bspring\s+break\b|\bmarch\s+break\b|\bwinter\s+break\b|\bsummer\s+break\b|"
    r"\bexams?\b|\bexamens?\b|\b[ée]preuves?\b|\bmidterms?\b"
    r")"
)
_EXCLUDE_SCHOOL_ON_RE = re.compile(
    r"(?i)(?:\bcompressed\s+day\b|\bjourn[ée]e\s+comprim[ée]e\b|\bhalf[- ]day\b|\bdemi[- ]journ[ée]e\b|"
    r"\bconcert\b|\bbake\s+sale\b|\bpajama\b|\bactivity\s+day\b|\btryouts?\b|\bpractice\b|"
    r"\bfirst\s+day\s+of\s+school\b|\bpremier\s+jour\s+d['\u2019][ée]cole\b)"
)

_MONTHS: dict[str, int] = {
    # English
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
    # French
    "janvier": 1,
    "janv": 1,
    "février": 2,
    "fevrier": 2,
    "févr": 2,
    "fevr": 2,
    "mars": 3,
    "avril": 4,
    "avr": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "juil": 7,
    "août": 8,
    "aout": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "décembre": 12,
    "decembre": 12,
    "déc": 12,
    "dec.": 12,
}

_ISO_RANGE_LINE_RE = re.compile(
    r"^\s*[-*\u2022]?\s*(?P<start>\d{4}-\d{2}-\d{2})"
    r"(?:\s*(?:to|au|-|\u2013|\u2014|\.\.)\s*(?P<end>\d{4}-\d{2}-\d{2}))?"
    r"\s*[:|\-\u2013\u2014]\s*(?P<name>.+?)\s*$",
    re.IGNORECASE,
)
_EN_RANGE_LINE_RE = re.compile(
    r"^\s*[-*\u2022]?\s*(?P<m1>[A-Za-zÀ-ÿ]+)\.?\s+(?P<d1>\d{1,2})(?:st|nd|rd|th)?"
    r"(?:,?\s*(?P<y1>\d{4}))?"
    r"(?:\s*(?:to|-|\u2013|\u2014)\s*(?:(?P<m2>[A-Za-zÀ-ÿ]+)\.?\s+)?(?P<d2>\d{1,2})(?:st|nd|rd|th)?"
    r"(?:,?\s*(?P<y2>\d{4}))?)?"
    r"\s*[:\-\u2013\u2014]\s*(?P<name>.+?)\s*$",
    re.IGNORECASE,
)
_FR_RANGE_LINE_RE = re.compile(
    r"^\s*[-*\u2022]?\s*(?:du\s+|le\s+)?(?P<d1>\d{1,2})(?:er|e)?\s+(?P<m1>[A-Za-zÀ-ÿ]+)\.?"
    r"(?:\s+(?P<y1>\d{4}))?"
    r"(?:\s+au\s+(?P<d2>\d{1,2})(?:er|e)?\s+(?P<m2>[A-Za-zÀ-ÿ]+)\.?(?:\s+(?P<y2>\d{4}))?)?"
    r"\s*[:\-\u2013\u2014]\s*(?P<name>.+?)\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HolidayEntry:
    """One validated holiday or exam entry in ``holidays.yaml``."""

    name: str
    start: date
    end: date
    kind: HolidayKind = "holiday"

    def to_dict(self) -> dict[str, str]:
        out: dict[str, str] = {
            "name": self.name,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
        }
        if self.kind == "exam":
            out["kind"] = "exam"
        return out


@dataclass(frozen=True)
class DiffRow:
    """Comparison of one incoming holiday entry against existing entries."""

    action: Literal["ADD", "UPDATE", "SKIP"]
    entry: HolidayEntry
    note: str = ""


# ── Validation & classification ───────────────────────────────────────


def classify_kind(name: str, explicit_kind: str | None = None) -> HolidayKind:
    """Classify an entry as ``holiday`` or ``exam``."""
    if explicit_kind is not None:
        norm = explicit_kind.strip().lower()
        if norm == "exam":
            return "exam"
        if norm == "holiday":
            return "holiday"
        raise UserError(
            f"unknown holiday kind {explicit_kind!r}",
            fix="use 'holiday' or 'exam'",
        )
    return "exam" if _EXAM_RE.search(name or "") else "holiday"


def parse_iso_date(raw: str, *, field: str = "date") -> date:
    """Parse and validate a strict ``YYYY-MM-DD`` calendar date."""
    text = (raw or "").strip()
    if not _DATE_RE.match(text):
        raise UserError(
            f"invalid {field} {raw!r}",
            fix="expected YYYY-MM-DD (for example 2027-01-04)",
        )
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise UserError(f"invalid calendar {field} {raw!r}: {exc}") from exc


def make_entry(
    name: str,
    start: str | date,
    end: str | date | None = None,
    *,
    kind: str | None = None,
) -> HolidayEntry:
    """Build and validate one :class:`HolidayEntry`."""
    clean_name = re.sub(r"\s+", " ", (name or "").strip())
    if not clean_name or len(clean_name) > 80:
        raise UserError(
            f"invalid holiday name {name!r}",
            fix="name must be 1 to 80 characters",
        )
    start_d = start if isinstance(start, date) else parse_iso_date(start, field="start date")
    if end is None or (isinstance(end, str) and not end.strip()):
        end_d = start_d
    else:
        end_d = end if isinstance(end, date) else parse_iso_date(end, field="end date")
    if end_d < start_d:
        raise UserError(
            f"end date {end_d.isoformat()} is before start date {start_d.isoformat()}"
        )
    resolved_kind = classify_kind(clean_name, kind)
    return HolidayEntry(name=clean_name, start=start_d, end=end_d, kind=resolved_kind)


def _trim_name(raw: str) -> str:
    clean = re.sub(r"\s+", " ", (raw or "").strip()).strip(" .;-\u2013\u2014")
    if len(clean) > 80:
        clean = clean[:77].rstrip() + "..."
    return clean


# ── Parsers (ICS, YAML/JSON, text/PDF) ────────────────────────────────


def _unfold_ics_lines(text: str) -> list[str]:
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for line in raw_lines:
        if line.startswith((" ", "\t")) and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _unescape_ics_text(value: str) -> str:
    return (
        value.replace("\\n", " ")
        .replace("\\N", " ")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _parse_ics_date(value: str, params: str) -> tuple[date | None, bool]:
    """Return ``(date, is_all_day)`` from an ICS DTSTART/DTEND property."""
    val = value.strip()
    is_date_only = "VALUE=DATE" in params.upper() or (len(val) == 8 and val.isdigit())
    digits = re.match(r"^(\d{4})(\d{2})(\d{2})", val)
    if not digits:
        return None, is_date_only
    try:
        parsed = date(int(digits.group(1)), int(digits.group(2)), int(digits.group(3)))
    except ValueError:
        return None, is_date_only
    return parsed, is_date_only


def _is_relevant_school_event(summary: str, categories: str = "") -> bool:
    combined = f"{summary} {categories}".strip()
    if _EXCLUDE_SCHOOL_ON_RE.search(combined):
        return False
    return bool(_DAY_OFF_RE.search(combined))


def parse_ics(text: str, *, include_all: bool = False) -> list[HolidayEntry]:
    """Parse RFC 5545 iCalendar (``.ics``) into :class:`HolidayEntry` items.

    All-day events follow RFC 5545 exclusive ``DTEND`` semantics (e.g.,
    ``DTSTART:20270104`` + ``DTEND:20270105`` yields a single day ``2027-01-04``).
    """
    lines = _unfold_ics_lines(text)
    events: list[dict[str, tuple[str, str]]] = []
    cur: dict[str, tuple[str, str]] | None = None
    for line in lines:
        upper = line.strip().upper()
        if upper == "BEGIN:VEVENT":
            cur = {}
            continue
        if upper == "END:VEVENT":
            if cur is not None:
                events.append(cur)
            cur = None
            continue
        if cur is None or ":" not in line:
            continue
        prop, _, value = line.partition(":")
        key, _, params = prop.partition(";")
        cur[key.strip().upper()] = (params, value)

    entries: list[HolidayEntry] = []
    seen: set[tuple[str, date, date]] = set()
    for ev in events:
        if "SUMMARY" not in ev or "DTSTART" not in ev:
            continue
        summary = _trim_name(_unescape_ics_text(ev["SUMMARY"][1]))
        categories = _unescape_ics_text(ev["CATEGORIES"][1]) if "CATEGORIES" in ev else ""
        if not summary:
            continue
        if not include_all and not _is_relevant_school_event(summary, categories):
            continue
        start_d, all_day = _parse_ics_date(ev["DTSTART"][1], ev["DTSTART"][0])
        if start_d is None:
            continue
        end_d = start_d
        if "DTEND" in ev:
            raw_end, end_all_day = _parse_ics_date(ev["DTEND"][1], ev["DTEND"][0])
            if raw_end is not None:
                if (all_day or end_all_day) and raw_end > start_d:
                    end_d = raw_end - timedelta(days=1)
                elif raw_end >= start_d:
                    end_d = raw_end
        dedup_key = (summary.casefold(), start_d, end_d)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        entries.append(make_entry(summary, start_d, end_d))

    entries.sort(key=lambda e: (e.start, e.end, e.name.casefold()))
    return entries


def parse_yaml_or_json(text: str) -> list[HolidayEntry]:
    """Parse a ``holidays.yaml`` or JSON holiday pack into entries."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise UserError(f"could not parse YAML/JSON calendar: {exc}") from exc
    if isinstance(raw, dict):
        items = raw.get("holidays")
        if items is None:
            raise UserError(
                "calendar mapping has no 'holidays' list",
                fix="expected top-level `holidays:` list of {name, start, end?} entries",
            )
    elif isinstance(raw, list):
        items = raw
    else:
        raise UserError("calendar file must be a YAML/JSON list or mapping with 'holidays'")

    if not isinstance(items, list):
        raise UserError("'holidays' must be a list of entries")

    entries: list[HolidayEntry] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise UserError(f"entry #{idx} is not a mapping")
        entries.append(
            make_entry(
                str(item.get("name") or ""),
                str(item.get("start") or ""),
                str(item["end"]) if item.get("end") is not None else None,
                kind=str(item["kind"]) if item.get("kind") is not None else None,
            )
        )
    entries.sort(key=lambda e: (e.start, e.end, e.name.casefold()))
    return entries


def _infer_year(month: int, default_year: int, prev_month: int | None = None) -> int:
    """Resolve year across a Dec -> Jan school-year boundary."""
    if prev_month is not None and month < prev_month:
        return default_year + 1
    return default_year


def parse_text_calendar(
    text: str,
    *,
    default_year: int | None = None,
    include_all: bool = False,
) -> list[HolidayEntry]:
    """Parse structured text lines (PDF text, school newsletters, Markdown)."""
    # Detect explicit school-year hint like "2026-2027" in the document header.
    yr_match = re.search(r"\b(20\d{2})\s*[-\u2013\u2014/]\s*(20\d{2})\b", text)
    if default_year is not None:
        base_year = default_year
        school_year_start = default_year
    elif yr_match:
        school_year_start = int(yr_match.group(1))
        base_year = school_year_start
    else:
        today = date.today()
        school_year_start = today.year if today.month >= 7 else today.year - 1
        base_year = today.year

    def _school_year_for(month: int, explicit_year: str | None) -> int:
        if explicit_year:
            return int(explicit_year)
        if yr_match:
            return school_year_start if month >= 7 else school_year_start + 1
        return base_year

    entries: list[HolidayEntry] = []
    seen: set[tuple[str, date, date]] = set()
    for line in text.splitlines():
        m_iso = _ISO_RANGE_LINE_RE.match(line)
        if m_iso:
            name = _trim_name(m_iso.group("name"))
            if name and (include_all or _is_relevant_school_event(name)):
                entry = make_entry(name, m_iso.group("start"), m_iso.group("end"))
                k = (entry.name.casefold(), entry.start, entry.end)
                if k not in seen:
                    seen.add(k)
                    entries.append(entry)
            continue

        for rx in (_EN_RANGE_LINE_RE, _FR_RANGE_LINE_RE):
            m = rx.match(line)
            if not m:
                continue
            m1_key = m.group("m1").strip().lower().rstrip(".")
            if m1_key not in _MONTHS:
                continue
            m1 = _MONTHS[m1_key]
            d1 = int(m.group("d1"))
            y1 = _school_year_for(m1, m.group("y1"))
            try:
                start_d = date(y1, m1, d1)
            except ValueError:
                continue
            if m.group("d2"):
                m2_raw = (m.group("m2") or m.group("m1")).strip().lower().rstrip(".")
                if m2_raw not in _MONTHS:
                    continue
                m2 = _MONTHS[m2_raw]
                d2 = int(m.group("d2"))
                y2 = int(m.group("y2")) if m.group("y2") else _infer_year(m2, y1, m1)
                try:
                    end_d = date(y2, m2, d2)
                except ValueError:
                    continue
            else:
                end_d = start_d
            if end_d < start_d:
                continue
            name = _trim_name(m.group("name"))
            if not name or (not include_all and not _is_relevant_school_event(name)):
                continue
            entry = make_entry(name, start_d, end_d)
            k = (entry.name.casefold(), entry.start, entry.end)
            if k not in seen:
                seen.add(k)
                entries.append(entry)
            break

    entries.sort(key=lambda e: (e.start, e.end, e.name.casefold()))
    return entries


# ── Diffing ───────────────────────────────────────────────────────────


def diff_entries(
    existing: list[HolidayEntry], incoming: list[HolidayEntry]
) -> list[DiffRow]:
    """Compare incoming entries against existing holidays without mutating either."""
    by_name = {e.name.casefold(): e for e in existing}
    by_span = {(e.start, e.end): e for e in existing}
    rows: list[DiffRow] = []
    for inc in incoming:
        match_name = by_name.get(inc.name.casefold())
        if match_name is not None:
            if (
                match_name.start == inc.start
                and match_name.end == inc.end
                and match_name.kind == inc.kind
            ):
                rows.append(DiffRow("SKIP", inc, "already present"))
            else:
                rows.append(
                    DiffRow(
                        "UPDATE",
                        inc,
                        f"was {match_name.start.isoformat()}..{match_name.end.isoformat()}",
                    )
                )
            continue
        match_span = by_span.get((inc.start, inc.end))
        if match_span is not None:
            rows.append(DiffRow("SKIP", inc, f"same dates as {match_span.name!r}"))
            continue
        rows.append(DiffRow("ADD", inc, "new"))
    return rows


# ── Source loading ────────────────────────────────────────────────────


def _extract_pdf_text(pdf_path: Path) -> str:
    pdftotext = shutil.which("pdftotext")
    if not pdftotext:
        raise LocalError(
            "pdftotext not found (needed to extract text from PDF calendars)",
            fix="install Poppler (`brew install poppler`) or import an .ics / .yaml calendar instead",
        )
    proc = subprocess.run(
        [pdftotext, "-layout", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise LocalError(f"pdftotext failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def load_calendar_source(
    source: str,
    *,
    include_all: bool = False,
    default_year: int | None = None,
) -> tuple[list[HolidayEntry], str]:
    """Load and parse a local file or HTTPS/webcal URL. Returns ``(entries, fmt)``."""
    raw_src = source.strip()
    lower = raw_src.lower()
    if lower.startswith(("http://", "https://", "webcal://")):
        url = "https://" + raw_src[len("webcal://") :] if lower.startswith("webcal://") else raw_src
        parts = urlsplit(url)
        if parts.scheme.lower() != "https" or not parts.hostname:
            raise UserError(
                f"refusing non-HTTPS calendar URL: {source}",
                fix="use an https:// or webcal:// URL, or download the file locally",
            )
        try:
            resp = httpx.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Sanctum/1.0"},
                follow_redirects=True,
                timeout=20.0,
            )
        except httpx.HTTPError as exc:
            raise LocalError(f"failed to fetch {url}: {exc}") from exc
        if resp.status_code != 200:
            raise LocalError(f"calendar URL returned HTTP {resp.status_code}: {url}")
        ctype = resp.headers.get("content-type", "").lower()
        path_suffix = Path(parts.path).suffix.lower()
        if path_suffix == ".pdf" or "application/pdf" in ctype or resp.content.startswith(b"%PDF"):
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                tmp.write(resp.content)
                tmp_path = Path(tmp.name)
            try:
                text = _extract_pdf_text(tmp_path)
            finally:
                tmp_path.unlink(missing_ok=True)
            return parse_text_calendar(text, default_year=default_year, include_all=include_all), "pdf"
        text = resp.text
        if path_suffix == ".ics" or "text/calendar" in ctype or "BEGIN:VCALENDAR" in text[:400]:
            return parse_ics(text, include_all=include_all), "ics"
        if path_suffix in (".yaml", ".yml", ".json") or "json" in ctype or "yaml" in ctype:
            return parse_yaml_or_json(text), path_suffix.lstrip(".") or "yaml"
        return parse_text_calendar(text, default_year=default_year, include_all=include_all), "text"

    path = Path(raw_src).expanduser()
    if not path.is_file():
        raise UserError(f"calendar file not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        text = _extract_pdf_text(path)
        return parse_text_calendar(text, default_year=default_year, include_all=include_all), "pdf"
    text = path.read_text(encoding="utf-8")
    if suffix == ".ics" or "BEGIN:VCALENDAR" in text[:400]:
        return parse_ics(text, include_all=include_all), "ics"
    if suffix in (".yaml", ".yml", ".json"):
        return parse_yaml_or_json(text), suffix.lstrip(".")
    return parse_text_calendar(text, default_year=default_year, include_all=include_all), "text"


# ── Storage backend (file OR live screen-time HTTP API) ───────────────


def holidays_candidates() -> tuple[Path, Path, Path]:
    home = Path.home()
    return (
        home / ".sanctum/screen-time-data/holidays.yaml",
        home / ".sanctum/screen-time/holidays.yaml",
        home / "Projects/sanctum-screen-time/holidays.yaml",
    )


def resolve_holidays_file(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit.expanduser()
    env_file = os.environ.get(ENV_HOLIDAYS_FILE, "").strip()
    if env_file:
        return Path(env_file).expanduser()
    for candidate in holidays_candidates():
        if candidate.is_file():
            return candidate
    return None


def _api_url_and_token() -> tuple[str, str | None]:
    url = os.environ.get(ENV_SCREEN_TIME_URL, DEFAULT_SCREEN_TIME_URL).strip().rstrip("/")
    token = os.environ.get(ENV_SCREEN_TIME_TOKEN, "").strip()
    if not token:
        tok_path = DEFAULT_TOKEN_PATH.expanduser()
        try:
            if tok_path.is_file():
                token = tok_path.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
    return url, (token or None)


def _load_entries_from_file(path: Path) -> list[HolidayEntry]:
    if not path.is_file():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise LocalError(f"{path} is not a YAML mapping")
    out: list[HolidayEntry] = []
    for item in raw.get("holidays") or []:
        if not isinstance(item, dict) or not item.get("start"):
            continue
        try:
            out.append(
                make_entry(
                    str(item.get("name") or "Holiday"),
                    str(item["start"]),
                    str(item["end"]) if item.get("end") is not None else None,
                    kind=str(item["kind"]) if item.get("kind") is not None else None,
                )
            )
        except UserError:
            continue
    return out


def _write_entries_to_file(path: Path, entries: list[HolidayEntry]) -> Path | None:
    """Atomically write ``holidays.yaml`` (preserving ``custom:`` dates if present)."""
    existing_raw: dict[str, Any] = {}
    backup: Path | None = None
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            existing_raw = loaded
        backup = path.parent / f"{path.name}.bak"
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {"holidays": [e.to_dict() for e in entries]}
    if isinstance(existing_raw.get("custom"), list) and existing_raw["custom"]:
        payload["custom"] = existing_raw["custom"]

    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".holidays.", dir=str(path.parent))
    try:
        os.write(fd, rendered.encode("utf-8"))
        os.close(fd)
        fd = -1
        Path(tmp_name).replace(path)
    finally:
        if fd >= 0:
            os.close(fd)
        if Path(tmp_name).exists():
            Path(tmp_name).unlink(missing_ok=True)
    return backup


def _fetch_live_entries() -> list[HolidayEntry] | None:
    url, token = _api_url_and_token()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = httpx.get(f"{url}/screen/holidays", headers=headers, timeout=5.0)
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    out: list[HolidayEntry] = []
    for item in data.get("holidays") or []:
        if not isinstance(item, dict) or not item.get("start"):
            continue
        try:
            out.append(
                make_entry(
                    str(item.get("name") or "Holiday"),
                    str(item["start"]),
                    str(item["end"]) if item.get("end") is not None else None,
                    kind=str(item["kind"]) if item.get("kind") is not None else None,
                )
            )
        except UserError:
            continue
    return out


def _api_add_entry(entry: HolidayEntry) -> None:
    url, token = _api_url_and_token()
    if not token:
        raise LocalError(
            "screen-time API token missing",
            fix=f"set {ENV_SCREEN_TIME_TOKEN}, provide --file, or run on a host with {DEFAULT_TOKEN_PATH}",
        )
    resp = httpx.post(
        f"{url}/screen/holidays",
        headers={"Authorization": f"Bearer {token}"},
        json=entry.to_dict(),
        timeout=10.0,
    )
    if resp.status_code not in (200, 201):
        raise LocalError(f"POST /screen/holidays failed (HTTP {resp.status_code}): {resp.text}")


def _api_remove_entry(name: str) -> None:
    url, token = _api_url_and_token()
    if not token:
        raise LocalError(
            "screen-time API token missing",
            fix=f"set {ENV_SCREEN_TIME_TOKEN}, provide --file, or run on a host with {DEFAULT_TOKEN_PATH}",
        )
    resp = httpx.delete(
        f"{url}/screen/holidays/{quote(name, safe='')}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10.0,
    )
    if resp.status_code not in (200, 204):
        raise LocalError(f"DELETE /screen/holidays failed (HTTP {resp.status_code}): {resp.text}")


def _load_current(file: Path | None) -> tuple[list[HolidayEntry], str]:
    if file is not None:
        resolved = file.expanduser()
        return _load_entries_from_file(resolved), str(resolved)
    live = _fetch_live_entries()
    if live is not None:
        return live, "live API (:4077)"
    fallback = resolve_holidays_file(None)
    if fallback is not None:
        return _load_entries_from_file(fallback), str(fallback)
    raise LocalError(
        "no live screen-time API and no holidays.yaml found",
        fix="pass --file /path/to/holidays.yaml or start the screen-time engine",
    )


# ── CLI Commands ──────────────────────────────────────────────────────


def list_command(
    *,
    file: Path | None = None,
    upcoming: bool = False,
    as_json: bool = False,
) -> None:
    """List configured school holidays and exam periods."""
    entries, source_label = _load_current(file)
    today = date.today()
    if upcoming:
        entries = [e for e in entries if e.end >= today]
    entries = sorted(entries, key=lambda e: (e.start, e.end, e.name.casefold()))

    if as_json:
        console.print(json.dumps([e.to_dict() for e in entries], indent=2, ensure_ascii=False))
        return

    if not entries:
        console.print(f"[yellow]No holidays configured ({source_label}).[/]")
        return

    table = Table(title=f"School holidays ({source_label})", header_style="bold cyan")
    table.add_column("#", justify="right")
    table.add_column("Start")
    table.add_column("End")
    table.add_column("Kind")
    table.add_column("Status")
    table.add_column("Name")
    for idx, entry in enumerate(entries, start=1):
        if entry.start <= today <= entry.end:
            status = Text("active", style="bold green")
        elif entry.start > today:
            status = Text("upcoming", style="cyan")
        else:
            status = Text("past", style="dim")
        kind_text = Text(entry.kind, style="yellow" if entry.kind == "exam" else "white")
        table.add_row(
            str(idx),
            entry.start.isoformat(),
            entry.end.isoformat(),
            kind_text,
            status,
            Text(entry.name),
        )
    console.print(table)


def add_command(
    *,
    name: str,
    start: str,
    end: str | None = None,
    kind: str | None = None,
    file: Path | None = None,
    apply: bool = False,
) -> None:
    """Add one holiday or exam period (previews unless ``--apply``)."""
    entry = make_entry(name, start, end, kind=kind)
    target = str(file.expanduser()) if file is not None else "live API (:4077)"

    if not apply:
        console.print(
            f"[bold]Preview[/] — would add {entry.kind} "
            f"[cyan]{entry.start.isoformat()}[/] to [cyan]{entry.end.isoformat()}[/] "
            f"({target}): ",
            end="",
        )
        console.print(Text(entry.name))
        console.print("[dim]Re-run with [bold]--apply[/] to write.[/]")
        return

    if file is not None:
        resolved = file.expanduser()
        existing = _load_entries_from_file(resolved)
        if any(e.name.casefold() == entry.name.casefold() for e in existing):
            raise UserError(f"a holiday named {entry.name!r} already exists in {resolved}")
        existing.append(entry)
        backup = _write_entries_to_file(resolved, existing)
        bak_note = f" (backup: {backup.name})" if backup else ""
        console.print(f"[green]✓[/] added to {resolved}{bak_note}: ", end="")
        console.print(Text(entry.name))
        return

    _api_add_entry(entry)
    console.print("[green]✓[/] added via screen-time API and hot-reloaded: ", end="")
    console.print(Text(entry.name))


def remove_command(
    *,
    name: str,
    file: Path | None = None,
    apply: bool = False,
) -> None:
    """Remove a holiday by name (previews unless ``--apply``)."""
    clean_name = name.strip()
    if not clean_name:
        raise UserError("holiday name required")
    entries, source_label = _load_current(file)
    matches = [e for e in entries if e.name.casefold() == clean_name.casefold()]
    if not matches:
        raise UserError(f"no holiday named {clean_name!r} in {source_label}")

    if not apply:
        console.print(
            f"[bold]Preview[/] — would remove {len(matches)} entry from {source_label}: ",
            end="",
        )
        console.print(Text(matches[0].name))
        console.print("[dim]Re-run with [bold]--apply[/] to write.[/]")
        return

    if file is not None:
        resolved = file.expanduser()
        remaining = [e for e in entries if e.name.casefold() != clean_name.casefold()]
        backup = _write_entries_to_file(resolved, remaining)
        bak_note = f" (backup: {backup.name})" if backup else ""
        console.print(f"[green]✓[/] removed from {resolved}{bak_note}: ", end="")
        console.print(Text(matches[0].name))
        return

    _api_remove_entry(matches[0].name)
    console.print("[green]✓[/] removed via screen-time API and hot-reloaded: ", end="")
    console.print(Text(matches[0].name))


def import_command(
    *,
    source: str,
    file: Path | None = None,
    include_all: bool = False,
    year: int | None = None,
    apply: bool = False,
) -> None:
    """Import school holidays from an ``.ics``, ``.yaml``, ``.json``, or ``.pdf`` source."""
    incoming, fmt = load_calendar_source(source, include_all=include_all, default_year=year)
    if not incoming:
        hint = (
            "visual grid PDFs without text event labels cannot be auto-parsed safely; "
            "export your school's .ics feed, create a YAML pack, or add dates with "
            "`sanctum screen-time holidays add`"
            if fmt == "pdf"
            else "pass --all to include non-holiday calendar events, or check the file format"
        )
        raise UserError(f"no holiday or exam dates found in {source} ({fmt})", fix=hint)

    if file is not None:
        existing = _load_entries_from_file(file.expanduser())
        target_label = str(file.expanduser())
    else:
        existing, target_label = _load_current(None)

    rows = diff_entries(existing, incoming)
    table = Table(
        title=f"School calendar import ({fmt} -> {target_label})",
        header_style="bold cyan",
    )
    table.add_column("#", justify="right")
    table.add_column("Action")
    table.add_column("Start")
    table.add_column("End")
    table.add_column("Kind")
    table.add_column("Name")
    table.add_column("Note")
    styles = {"ADD": "green", "UPDATE": "yellow", "SKIP": "dim"}
    for idx, row in enumerate(rows, start=1):
        table.add_row(
            str(idx),
            Text(row.action, style=styles[row.action]),
            row.entry.start.isoformat(),
            row.entry.end.isoformat(),
            Text(row.entry.kind),
            Text(row.entry.name),
            Text(row.note),
        )
    console.print(table)

    to_write = [r for r in rows if r.action in ("ADD", "UPDATE")]
    if not to_write:
        console.print("[green]Already up to date (0 changes).[/]")
        return

    if not apply:
        console.print(
            f"[bold]Preview[/] — {len(to_write)} change(s) ready "
            f"({sum(1 for r in to_write if r.action == 'ADD')} add, "
            f"{sum(1 for r in to_write if r.action == 'UPDATE')} update). "
            "Re-run with [bold]--apply[/] to write."
        )
        return

    if file is not None:
        resolved = file.expanduser()
        updated = list(existing)
        for row in to_write:
            updated = [e for e in updated if e.name.casefold() != row.entry.name.casefold()]
            updated.append(row.entry)
        backup = _write_entries_to_file(resolved, updated)
        bak_note = f" (backup: {backup.name})" if backup else ""
        console.print(f"[green]✓[/] applied {len(to_write)} change(s) to {resolved}{bak_note}.")
        return

    for row in to_write:
        if row.action == "UPDATE":
            _api_remove_entry(row.entry.name)
        _api_add_entry(row.entry)
    console.print(
        f"[green]✓[/] applied {len(to_write)} change(s) via screen-time API and hot-reloaded."
    )
