"""`sanctum linkedin export` — 1st-degree LinkedIn connections -> Excel (.xlsx)."""

from __future__ import annotations

import base64
import contextlib
import csv
import datetime as dt
import io
import json
import os
import random
import re
import socket
import stat
import struct
import subprocess
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.sax.saxutils as saxutils
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from rich.console import Console
from rich.panel import Panel

from sanctum_cli.errors import (
    ExitCode,
    LocalError,
    NetworkError,
    ProviderError,
    SanctumError,
    UserError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

linkedin_app = typer.Typer(help="Export 1st-degree LinkedIn connections to Excel (.xlsx).")
console = Console()

PAGE_SIZE = 40
MAX_EXPORT_BYTES = 50 * 1024 * 1024
DECORATION_ID = "com.linkedin.voyager.dash.deco.web.mynetwork.ConnectionListWithProfile-16"
INDIGO_HEX = "1E1B4B"

BROWSER_CANDIDATES: tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Arc.app/Contents/MacOS/Arc",
)

HEADERS: tuple[str, ...] = (
    "Prénom",
    "Nom",
    "Nom complet",
    "Titre / Poste",
    "Entreprise",
    "Headline LinkedIn",
    "Courriel",
    "URL LinkedIn",
    "Connecté le",
)

_LI_SLUG_RE = re.compile(r"(?:linkedin\.com/in/|/in/)([A-Za-z0-9\-\._%~]+)", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"\s*(?:\||\u00b7|\u2022|\u2014|\u2013)\s*")
_AT_SPLIT_RE = re.compile(r"\s+(?:at|chez)\s+|\s*@\s*", re.IGNORECASE)
_ROLE_HINT_RE = re.compile(
    r"\b(?:founder|co-founder|cofounder|ceo|cto|cpo|cfo|coo|cmo|partner|"
    r"managing|general\s+partner|principal|investor|associate|analyst|president|"
    r"vice\s+president|vp|svp|evp|director|head|lead|chief|manager|engineer|"
    r"developer|architect|researcher|scientist|professor|advisor|board|chair|"
    r"counsel|lawyer|producer|designer|consultant|fondateur|cofondateur|"
    r"associ[eé]|directeur|pr[eé]sident|gestionnaire|conseiller)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LinkedInContact:
    public_id: str
    first_name: str
    last_name: str
    full_name: str
    title: str
    company: str
    headline: str
    email: str
    linkedin_url: str
    connected_date: str
    sort_epoch_ms: int = 0


def _nfc(val: Any) -> str:
    if not val:
        return ""
    return unicodedata.normalize("NFC", str(val)).strip()


def extract_linkedin_slug(raw: str | None) -> str:
    s = _nfc(raw)
    if not s:
        return ""
    m = _LI_SLUG_RE.search(s)
    if m:
        slug = m.group(1)
    elif "/" not in s and " " not in s and "@" not in s and not s.startswith("urn:"):
        slug = s
    else:
        return ""
    clean = slug.split("?", 1)[0].split("#", 1)[0].strip().strip("/").lower()
    if clean in {"", "in", "pub", "company", "school"}:
        return ""
    return clean[:160]


def parse_headline(headline: str | None) -> tuple[str, str]:
    h = _nfc(headline)
    if not h:
        return ("", "")
    primary = _CLAUSE_SPLIT_RE.split(h, maxsplit=1)[0].strip()
    if not primary:
        return ("", "")

    parts = _AT_SPLIT_RE.split(primary, maxsplit=1)
    if len(parts) == 2:
        t, c = parts[0].strip(" ,-"), parts[1].strip(" ,-")
        if t and c and len(t) <= 120 and len(c) <= 120:
            return (t, c)

    if "," in primary:
        left, right = primary.split(",", 1)
        left, right = left.strip(), right.strip()
        if (
            left
            and right
            and len(left) <= 80
            and len(right) <= 80
            and _ROLE_HINT_RE.search(left)
            and not _ROLE_HINT_RE.search(right)
        ):
            return (left, right)

    return (primary[:120], "")


def _read_regular_file_nofollow(path: Path) -> bytes:
    p = Path(path)
    if p.is_symlink():
        raise UserError(f"Refusing symlinked import path: {p}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(p), flags)
    except OSError as exc:
        raise UserError(f"Cannot open {p}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UserError(f"Import path is not a regular file: {p}")
        if st.st_size > MAX_EXPORT_BYTES:
            raise UserError(f"Import file exceeds {MAX_EXPORT_BYTES} bytes: {p}")
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > MAX_EXPORT_BYTES:
                raise UserError(f"Import file exceeds {MAX_EXPORT_BYTES} bytes: {p}")
            chunks.append(buf)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _decode_csv_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        with contextlib.suppress(UnicodeDecodeError):
            return raw.decode(enc)
    return raw.decode("utf-8", errors="replace")


def _parse_csv_date(raw: str) -> tuple[str, int]:
    s = _nfc(raw)
    if not s:
        return ("", 0)
    for fmt in ("%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%m/%d/%Y"):
        with contextlib.suppress(ValueError):
            parsed = dt.datetime.strptime(s, fmt).replace(tzinfo=dt.UTC)
            return (parsed.strftime("%Y-%m-%d"), int(parsed.timestamp() * 1000))
    return ("", 0)


def parse_connections_csv(path: Path) -> list[LinkedInContact]:
    raw = _read_regular_file_nofollow(path.expanduser())
    if path.suffix.lower() == ".zip" or raw[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                matches = [
                    info
                    for info in zf.infolist()
                    if not info.is_dir() and Path(info.filename).name.lower() == "connections.csv"
                ]
                if not matches:
                    raise UserError(f"No Connections.csv found inside {path}")
                info = matches[0]
                if info.file_size > MAX_EXPORT_BYTES:
                    raise UserError("Connections.csv inside archive exceeds size limit")
                csv_text = _decode_csv_bytes(zf.read(info))
        except zipfile.BadZipFile as exc:
            raise UserError(f"Invalid ZIP archive {path}: {exc}") from exc
    else:
        csv_text = _decode_csv_bytes(raw)

    lines = csv_text.splitlines()
    header_idx = 0
    for idx, line in enumerate(lines[:15]):
        low = line.lower()
        if "first name" in low and "last name" in low:
            header_idx = idx
            break

    reader = csv.DictReader(lines[header_idx:])
    out: list[LinkedInContact] = []
    for row in reader:
        if not row:
            continue
        norm = {(k or "").strip().lower(): _nfc(v) for k, v in row.items() if k}
        first = norm.get("first name", "")
        last = norm.get("last name", "")
        full = _nfc(f"{first} {last}".strip())
        if not full:
            continue
        raw_url = norm.get("url", "") or norm.get("profile url", "")
        pub = extract_linkedin_slug(raw_url)
        li_url = f"https://www.linkedin.com/in/{pub}" if pub else ""
        if not pub:
            pub = re.sub(r"[^a-z0-9]+", "-", full.lower()).strip("-") or "contact"
        title = norm.get("position", "")
        company = norm.get("company", "")
        headline = f"{title} at {company}" if (title and company) else (title or company)
        email = norm.get("email address", "").lower()
        conn_date, epoch_ms = _parse_csv_date(norm.get("connected on", ""))
        out.append(
            LinkedInContact(
                public_id=pub,
                first_name=first,
                last_name=last,
                full_name=full,
                title=title,
                company=company,
                headline=headline,
                email=email,
                linkedin_url=li_url,
                connected_date=conn_date,
                sort_epoch_ms=epoch_ms,
            )
        )
    return out


def contacts_from_voyager_items(items: list[dict[str, Any]]) -> list[LinkedInContact]:
    out: list[LinkedInContact] = []
    seen: set[str] = set()
    for item in items:
        if item.get("memorialized"):
            continue
        pub = extract_linkedin_slug(str(item.get("pub") or ""))
        first = _nfc(item.get("firstName"))
        last = _nfc(item.get("lastName"))
        full = _nfc(f"{first} {last}".strip())
        if not pub or not full or pub in seen:
            continue
        seen.add(pub)
        headline = _nfc(item.get("headline"))
        title, company = parse_headline(headline)
        conn_date = ""
        epoch_ms = 0
        raw_ms = item.get("createdAt")
        if raw_ms is not None:
            try:
                epoch_ms = int(float(raw_ms))
                if epoch_ms > 0:
                    conn_date = dt.datetime.fromtimestamp(epoch_ms / 1000.0, tz=dt.UTC).strftime(
                        "%Y-%m-%d"
                    )
            except (OSError, OverflowError, TypeError, ValueError):
                epoch_ms = 0
        out.append(
            LinkedInContact(
                public_id=pub,
                first_name=first,
                last_name=last,
                full_name=full,
                title=title,
                company=company,
                headline=headline,
                email="",
                linkedin_url=f"https://www.linkedin.com/in/{pub}",
                connected_date=conn_date,
                sort_epoch_ms=epoch_ms,
            )
        )
    return out


def write_contacts_xlsx(out_path: Path, contacts: list[LinkedInContact]) -> int:
    """Write contacts sorted newest-first into a valid OOXML `.xlsx` workbook (zero extra deps)."""
    ordered = sorted(contacts, key=lambda c: (c.sort_epoch_ms, c.full_name.lower()), reverse=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        [
            c.first_name,
            c.last_name,
            c.full_name,
            c.title,
            c.company,
            c.headline,
            c.email,
            c.linkedin_url,
            c.connected_date,
        ]
        for c in ordered
    ]

    widths = (16, 18, 26, 32, 28, 46, 28, 42, 14)
    cols_xml = "".join(
        f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
        for i, w in enumerate(widths, start=1)
    )

    sheet_parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">',
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>",
        f"<cols>{cols_xml}</cols>",
        "<sheetData>",
    ]
    all_rows = [list(HEADERS), *rows]
    hyperlinks: list[tuple[str, str, str]] = []
    for r_num, r_vals in enumerate(all_rows, start=1):
        sheet_parts.append(f'<row r="{r_num}">')
        for c_idx, val in enumerate(r_vals):
            col_ref = f"{chr(ord('A') + c_idx)}{r_num}"
            clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", val or "")
            esc = saxutils.escape(clean)
            if r_num == 1:
                style = ' s="1"'
            elif c_idx == 7 and clean.startswith("https://"):
                style = ' s="2"'
                rel_id = f"rLink{len(hyperlinks) + 1}"
                hyperlinks.append((col_ref, rel_id, esc))
            else:
                style = ""
            sheet_parts.append(f'<c r="{col_ref}" t="inlineStr"{style}><is><t>{esc}</t></is></c>')
        sheet_parts.append("</row>")
    sheet_parts.append("</sheetData>")
    if rows:
        last_col = chr(ord("A") + len(HEADERS) - 1)
        sheet_parts.append(f'<autoFilter ref="A1:{last_col}{len(all_rows)}"/>')
    if hyperlinks:
        sheet_parts.append("<hyperlinks>")
        for cell_ref, rel_id, _ in hyperlinks:
            sheet_parts.append(f'<hyperlink ref="{cell_ref}" r:id="{rel_id}"/>')
        sheet_parts.append("</hyperlinks>")
    sheet_parts.append("</worksheet>")

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/main">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Contacts LinkedIn" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/styles.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="3">'
            '<font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
            '<font><u/><sz val="11"/><color rgb="FF2563EB"/><name val="Calibri"/></font>'
            "</fonts>"
            '<fills count="3"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill>'
            f'<fill><patternFill patternType="solid"><fgColor rgb="FF{INDIGO_HEX}"/></patternFill></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="3">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
            '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
            "</cellXfs>"
            "</styleSheet>",
        )
        zf.writestr("xl/worksheets/sheet1.xml", "".join(sheet_parts))
        if hyperlinks:
            rels = [
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
            ]
            for _, rel_id, target_url in hyperlinks:
                rels.append(
                    f'<Relationship Id="{rel_id}" '
                    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
                    f'Target="{target_url}" TargetMode="External"/>'
                )
            rels.append("</Relationships>")
            zf.writestr("xl/worksheets/_rels/sheet1.xml.rels", "".join(rels))
    return len(rows)


class LocalCDPClient:
    """Minimal RFC 6455 WebSocket client for localhost Chrome DevTools Protocol."""

    def __init__(self, ws_url: str) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        if host != "127.0.0.1":
            raise UserError(f"Refusing non-loopback CDP host: {host}")
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self.sock = socket.create_connection((host, port), timeout=45)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise NetworkError("CDP WebSocket handshake closed unexpectedly")
            buf += chunk
        header, self._leftover = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in header.splitlines()[0]:
            raise NetworkError(f"CDP handshake rejected: {header.splitlines()[0]!r}")
        self._msg_id = 0

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.close()

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        if self._leftover:
            take = min(n, len(self._leftover))
            out.extend(self._leftover[:take])
            self._leftover = self._leftover[take:]
        while len(out) < n:
            chunk = self.sock.recv(min(65536, n - len(out)))
            if not chunk:
                raise EOFError("CDP WebSocket EOF")
            out.extend(chunk)
        return bytes(out)

    def _send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> tuple[int, bytes]:
        b1, b2 = self._recv_exact(2)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._recv_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._recv_exact(8))
        mask_key = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length)
        if masked:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        return opcode, payload

    def eval_js(self, expression: str) -> Any:
        self._msg_id += 1
        call_id = self._msg_id
        msg = json.dumps(
            {
                "id": call_id,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": expression,
                    "awaitPromise": True,
                    "returnByValue": True,
                },
            }
        )
        self._send_text(msg)
        while True:
            opcode, payload = self._recv_frame()
            if opcode == 0x8:
                raise EOFError("CDP WebSocket closed by browser")
            if opcode == 0x9:
                pong = bytearray([0x8A, 0x80]) + os.urandom(4)
                self.sock.sendall(bytes(pong))
                continue
            if opcode != 0x1:
                continue
            resp = json.loads(payload.decode("utf-8"))
            if resp.get("id") != call_id:
                continue
            if "error" in resp:
                raise ProviderError(str(resp["error"]))
            res = resp.get("result", {})
            if "exceptionDetails" in res:
                raise ProviderError(str(res["exceptionDetails"].get("text", "JS eval error")))
            return res.get("result", {}).get("value")


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        addr = s.getsockname()
        return int(addr[1])


def find_chromium_browser() -> str:
    for cand in BROWSER_CANDIDATES:
        if Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    raise LocalError(
        "No Chromium browser found (Google Chrome, Microsoft Edge, Brave, or Arc).",
        fix="Install Google Chrome and re-run `sanctum linkedin export`.",
    )


def _find_linkedin_ws(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as resp:
        tabs = json.loads(resp.read().decode("utf-8"))
    pages = [t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    for t in pages:
        if "linkedin.com" in str(t.get("url") or ""):
            return str(t["webSocketDebuggerUrl"])
    if pages:
        return str(pages[0]["webSocketDebuggerUrl"])
    raise LocalError("No open browser tab available on CDP port")


def _probe_js() -> str:
    return (
        "(async()=>{"
        "if(!location.hostname.includes('linkedin.com'))return 'NOT_LI';"
        "const m=document.cookie.match(/JSESSIONID=\"?([^\";]+)\"?/);"
        "const c=m?m[1]:'';"
        "if(!c)return 'NO_CSRF';"
        "try{"
        "const r=await fetch('/voyager/api/me',{headers:{'csrf-token':c,"
        "'accept':'application/vnd.linkedin.normalized+json+2.1',"
        "'x-restli-protocol-version':'2.0.0'},credentials:'include'});"
        "return String(r.status);"
        "}catch(e){return 'ERR';}"
        "})()"
    )


def _page_js(start: int, count: int = PAGE_SIZE) -> str:
    url = (
        "/voyager/api/relationships/dash/connections"
        f"?decorationId={DECORATION_ID}&count={int(count)}"
        f"&q=search&sortType=RECENTLY_ADDED&start={int(start)}"
    )
    return (
        "(async()=>{"
        "const m=document.cookie.match(/JSESSIONID=\"?([^\";]+)\"?/);"
        "const csrf=m?m[1]:'';"
        f"const r=await fetch({json.dumps(url)},{{"
        "headers:{'csrf-token':csrf,'accept':'application/vnd.linkedin.normalized+json+2.1',"
        "'x-restli-protocol-version':'2.0.0','x-li-lang':'en_US'},"
        "credentials:'include'});"
        "if(!r.ok)return JSON.stringify({error:r.status});"
        "const j=await r.json();"
        "const inc=j.included||[];"
        "const profs={};"
        "for(const x of inc){"
        "  if(x&&x.entityUrn&&(x.publicIdentifier||(x.$type||'').includes('Profile'))){"
        "    profs[x.entityUrn]={urn:x.entityUrn,pub:x.publicIdentifier||'',"
        "firstName:x.firstName||'',lastName:x.lastName||'',headline:x.headline||'',"
        "memorialized:!!x.memorialized};"
        "  }"
        "}"
        "const out=[];const seen=new Set();"
        "for(const x of inc){"
        "  if(x&&(x.$type||'').includes('Connection')){"
        "    const mu=x.connectedMember||x['*connectedMemberResolutionResult']||'';"
        "    const p=profs[mu];"
        "    if(p&&p.pub&&!seen.has(p.pub)){seen.add(p.pub);out.push({...p,createdAt:x.createdAt||null});}"
        "  }"
        "}"
        "for(const u of Object.keys(profs)){"
        "  const p=profs[u];"
        "  if(p.pub&&!seen.has(p.pub)){seen.add(p.pub);out.push({...p,createdAt:null});}"
        "}"
        "const rawEls=(j.data&&(j.data['*elements']||j.data.elements))||[];"
        "return JSON.stringify({rawCount:rawEls.length,els:out});"
        "})()"
    )


def _write_0600_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp.replace(path)


def harvest_contacts_interactive(
    *,
    state_dir: Path | None = None,
    fresh: bool = False,
    max_pages: int = 300,
    on_status: Callable[[str], None] | None = None,
) -> list[LinkedInContact]:
    base_dir = state_dir or (Path.home() / ".sanctum" / "linkedin-export")
    profile_dir = base_dir / "browser-profile"
    cache_file = base_dir / "connections-cache.json"
    base_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.mkdir(parents=True, exist_ok=True)
    base_dir.chmod(0o700)
    profile_dir.chmod(0o700)

    browser = find_chromium_browser()
    port = _pick_free_port()
    if on_status:
        on_status(f"Opening dedicated {Path(browser).name} window on LinkedIn...")

    proc = subprocess.Popen(
        [
            browser,
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={port}",
            f"--remote-allow-origins=http://127.0.0.1:{port}",
            "--no-first-run",
            "--no-default-browser-check",
            "https://www.linkedin.com/feed/",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        ws_url = ""
        for _ in range(40):
            with contextlib.suppress(Exception):
                ws_url = _find_linkedin_ws(port)
                if ws_url:
                    break
            time.sleep(0.5)
        if not ws_url:
            raise LocalError("Could not attach to the launched browser window.")

        if on_status:
            on_status(
                "Sign in to LinkedIn in the browser window if prompted — detection is automatic..."
            )

        cdp: LocalCDPClient | None = None
        authenticated = False
        for _ in range(240):
            try:
                ws_url = _find_linkedin_ws(port)
                cdp = LocalCDPClient(ws_url)
                status = str(cdp.eval_js(_probe_js()) or "")
                if status == "200":
                    authenticated = True
                    break
                cdp.close()
                cdp = None
            except Exception:
                if cdp:
                    cdp.close()
                    cdp = None
            time.sleep(2.0)

        if not authenticated or cdp is None:
            raise ProviderError("Timed out waiting for an active LinkedIn session.")

        if on_status:
            on_status("LinkedIn session active — harvesting 1st-degree connections...")

        by_pub: dict[str, dict[str, Any]] = {}
        start = 0
        if cache_file.is_file() and not fresh:
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                for row in cached.get("items", []):
                    if isinstance(row, dict) and row.get("pub"):
                        by_pub[str(row["pub"])] = row
                if not cached.get("done"):
                    start = int(cached.get("next_start") or 0)
                    if start > 0 and on_status:
                        on_status(f"Resuming from contact #{start} ({len(by_pub):,} cached)...")
                else:
                    start = 0
                    by_pub.clear()
            except Exception:
                by_pub = {}
                start = 0

        pages = 0
        retries = 0
        while pages < max_pages:
            try:
                raw_resp = cdp.eval_js(_page_js(start, PAGE_SIZE))
                obj: dict[str, Any] = (
                    json.loads(raw_resp) if isinstance(raw_resp, str) else (raw_resp or {})
                )
            except Exception:
                retries += 1
                if retries > 3:
                    if on_status:
                        on_status("Browser tab reloaded — checkpoint saved for clean resume.")
                    break
                time.sleep(2.0)
                ws_url = _find_linkedin_ws(port)
                cdp.close()
                cdp = LocalCDPClient(ws_url)
                continue

            retries = 0
            if obj.get("error"):
                if on_status:
                    on_status(
                        f"LinkedIn returned HTTP {obj['error']} at offset {start} — keeping {len(by_pub):,} harvested contacts."
                    )
                break

            els = obj.get("els") or []
            raw_count = int(obj.get("rawCount") or len(els))
            for item in els:
                if isinstance(item, dict) and item.get("pub"):
                    by_pub[str(item["pub"])] = item

            pages += 1
            start += PAGE_SIZE
            if on_status:
                sample = ""
                if els and isinstance(els[-1], dict):
                    nm = f"{els[-1].get('firstName', '')} {els[-1].get('lastName', '')}".strip()
                    if nm:
                        sample = f" (latest: {nm})"
                on_status(f"Page {pages}: {len(by_pub):,} unique contacts extracted{sample}")

            is_done = raw_count < PAGE_SIZE or (raw_count == 0 and len(els) == 0)
            _write_0600_json(
                cache_file,
                {"next_start": start, "done": is_done, "items": list(by_pub.values())},
            )
            if is_done:
                break

            time.sleep(random.uniform(1.1, 2.3))

        cdp.close()
        return contacts_from_voyager_items(list(by_pub.values()))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            with contextlib.suppress(Exception):
                proc.kill()


@linkedin_app.command(
    "export",
    help="Export your 1st-degree LinkedIn connections to a filtered Excel (.xlsx) workbook.",
)
def export_command(
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            "-o",
            help="Output .xlsx path (default: ~/Desktop/Contacts_LinkedIn_YYYY-MM-DD.xlsx).",
        ),
    ] = None,
    from_csv: Annotated[
        Path | None,
        typer.Option(
            "--from-csv",
            exists=True,
            dir_okay=False,
            help="Convert a LinkedIn Connections.csv or Data Export .zip instead of opening a browser.",
        ),
    ] = None,
    fresh: Annotated[
        bool,
        typer.Option("--fresh", help="Restart live harvest from contact #0."),
    ] = False,
    max_pages: Annotated[
        int,
        typer.Option("--max-pages", help="Maximum 40-contact pages to harvest.", min=1),
    ] = 300,
    open_file: Annotated[
        bool,
        typer.Option("--open/--no-open", help="Open the generated Excel file when done."),
    ] = True,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON summary."),
    ] = False,
) -> None:
    today = dt.date.today().isoformat()
    dest = (out or (Path.home() / "Desktop" / f"Contacts_LinkedIn_{today}.xlsx")).expanduser()
    if dest.suffix.lower() != ".xlsx":
        dest = dest.with_suffix(".xlsx")

    if not json_output:
        console.print(
            Panel.fit(
                "[bold]LinkedIn Connections -> Excel (.xlsx)[/bold]",
                border_style="magenta",
            )
        )

    try:
        if from_csv is not None:
            contacts = parse_connections_csv(from_csv)
        else:
            contacts = harvest_contacts_interactive(
                fresh=fresh,
                max_pages=max_pages,
                on_status=(
                    None if json_output else lambda msg: console.print(f"  [cyan]->[/cyan] {msg}")
                ),
            )
    except SanctumError as exc:
        if json_output:
            typer.echo(json.dumps({"ok": False, "error": exc.message, "fix": exc.fix}))
        else:
            console.print(f"[bold red]Error:[/bold red] {exc.message}")
            if exc.fix:
                console.print(f"[dim]Fix: {exc.fix}[/dim]")
        raise typer.Exit(code=int(exc.exit_code)) from exc

    if not contacts:
        if json_output:
            typer.echo(json.dumps({"ok": False, "contacts": 0, "out": str(dest)}))
        else:
            console.print("[yellow]No LinkedIn contacts found.[/yellow]")
        raise typer.Exit(code=int(ExitCode.LOCAL_ERROR))

    written = write_contacts_xlsx(dest, contacts)
    if open_file and not json_output:
        rc = subprocess.run(["/usr/bin/open", str(dest)], stderr=subprocess.DEVNULL).returncode
        if rc != 0:
            subprocess.run(["/usr/bin/open", "-R", str(dest)], check=False)

    if json_output:
        typer.echo(json.dumps({"ok": True, "contacts": written, "out": str(dest)}))
    else:
        console.print(f"\n[bold green]Done![/bold green] Exported [bold]{written:,}[/bold] contacts -> {dest}")
