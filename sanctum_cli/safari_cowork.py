"""Sanctum Safari Co-Work: cast and drive live Safari sessions on the best present screen.

When an operator works across multiple Macs (for example, starting an agent session on a
MacBook Pro while docked next to a Mac mini connected to a 6K Pro Display XDR), this module
discovers co-located hive displays, selects the best unlocked screen automatically, beams the
active Safari tab there, pins the session state, and transparently routes all subsequent
Safari commands (``tabs``, ``open``, ``goto``, ``focus``, ``js``, ``wait``, ``pull``) over
stdin-safe SSH with zero shell-quoting hazards.

Co-location safety invariant:
    ``auto`` NEVER casts to a remote peer over Tailscale unless physical co-location is
    verified (active Thunderbolt 5 bridge ``10.0.5.0/24`` OR shared local RFC1918 ``/24``
    LAN subnet) AND the peer's console is unlocked. Operators can always pass an explicit
    ``--to <node>`` override when desired.
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse, urlunparse

from sanctum_cli import config as cfg
from sanctum_cli.errors import LocalError, NetworkError, UserError

if TYPE_CHECKING:
    from collections.abc import Mapping

NODE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
SSH_HOST_RE = re.compile(r"^(?:[a-zA-Z0-9._-]+@)?[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
PIXELS_RE = re.compile(r"(\d+)\s*[xX]\s*(\d+)")
TB5_NET = ipaddress.ip_network("10.0.5.0/24")

DEFAULT_PROBE_TIMEOUT_SEC = 4.0
DEFAULT_OP_TIMEOUT_SEC = 15.0
DEFAULT_WAIT_TIMEOUT_SEC = 30.0
MAX_JS_BYTES = 256 * 1024

_REMOTE_PROBE_SCRIPT = r"""
import json, pathlib, subprocess

def run(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, r.stdout, r.stderr
    except Exception as exc:
        return 1, "", str(exc)

node_file = pathlib.Path.home() / ".sanctum" / ".node_id"
node_id = node_file.read_text(encoding="utf-8").strip().lower() if node_file.exists() else ""

_, disp_out, _ = run(["system_profiler", "SPDisplaysDataType", "-json"], timeout=4)
_, if_out, _ = run(["ifconfig"], timeout=2)

locked = None
rc, ioreg_out, _ = run(["ioreg", "-n", "Root", "-d1", "-a"], timeout=2)
if rc == 0 and ioreg_out:
    try:
        r2 = subprocess.run(
            ["plutil", "-extract", "IOConsoleLocked", "raw", "-"],
            input=ioreg_out, capture_output=True, text=True, timeout=2, check=False,
        )
        if r2.returncode == 0:
            v = r2.stdout.strip().lower()
            if v in ("true", "1"):
                locked = True
            elif v in ("false", "0"):
                locked = False
    except Exception:
        pass

pg_rc, _, _ = run(["pgrep", "-x", "Safari"], timeout=2)
safari_running = pg_rc == 0
safari_js_ready = False
safari_tabs = 0
if safari_running:
    rc_t, t_out, _ = run([
        "osascript",
        "-e", 'tell application "Safari"',
        "-e", 'if (count of windows) > 0 then return count of tabs of window 1',
        "-e", 'return 0',
        "-e", 'end tell',
    ], timeout=2)
    if rc_t == 0 and t_out.strip().isdigit():
        safari_tabs = int(t_out.strip())
    rc_j, j_out, _ = run([
        "osascript",
        "-e", 'tell application "Safari"',
        "-e", 'if (count of windows) > 0 then return do JavaScript "String(1+1)" in tab 1 of window 1',
        "-e", 'return ""',
        "-e", 'end tell',
    ], timeout=2)
    safari_js_ready = (rc_j == 0 and j_out.strip() == "2")

print(json.dumps({
    "node_id": node_id,
    "displays_json": disp_out,
    "ifconfig": if_out,
    "locked": locked,
    "safari_running": safari_running,
    "safari_js_ready": safari_js_ready,
    "safari_tabs": safari_tabs,
}))
"""

_SAFARI_DRIVER_SCRIPT = r"""
import json, subprocess, sys
from urllib.parse import urlparse, urlunparse

req = json.loads(sys.stdin.read())
op = req.get("op", "")

def norm_url(u):
    p = urlparse((u or "").strip())
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, "", p.query, ""))

def osa(script, *args, timeout=15):
    cmd = ["osascript", "-"] + [str(a) for a in args]
    r = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout, check=False)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or f"osascript exit {r.returncode}").strip())
    return r.stdout.rstrip("\r\n")

try:
    if op == "preflight":
        pg = subprocess.run(["pgrep", "-x", "Safari"], capture_output=True, check=False)
        running = pg.returncode == 0
        js_ready = False
        if running:
            try:
                w = int(req.get("window", 1))
                t = int(req.get("tab", 1))
                out = osa(
                    'on run argv\n'
                    '  set w to (item 1 of argv) as integer\n'
                    '  set t to (item 2 of argv) as integer\n'
                    '  tell application "Safari" to do JavaScript "String(1+1)" in tab t of window w\n'
                    'end run\n',
                    w, t, timeout=5,
                )
                js_ready = out.strip() == "2"
            except Exception:
                js_ready = False
        print(json.dumps({"ok": True, "running": running, "js_ready": js_ready}))

    elif op == "tabs":
        w = int(req.get("window", 1))
        out = osa(
            'on run argv\n'
            '  set w to (item 1 of argv) as integer\n'
            '  tell application "Safari"\n'
            '    if (count of windows) < w then return ""\n'
            '    set curIdx to index of current tab of window w\n'
            '    set o to ""\n'
            '    repeat with i from 1 to (count of tabs of window w)\n'
            '      set u to URL of tab i of window w\n'
            '      if u is missing value then set u to ""\n'
            '      set n to name of tab i of window w\n'
            '      if n is missing value then set n to ""\n'
            '      set act to "0"\n'
            '      if i = curIdx then set act to "1"\n'
            '      set o to o & i & "\t" & act & "\t" & n & "\t" & u & linefeed\n'
            '    end repeat\n'
            '    return o\n'
            '  end tell\n'
            'end run\n',
            w, timeout=8,
        )
        rows = []
        for line in out.splitlines():
            parts = line.split("\t", 3)
            if len(parts) == 4 and parts[0].isdigit():
                rows.append({
                    "window": w,
                    "tab": int(parts[0]),
                    "active": parts[1] == "1",
                    "title": parts[2],
                    "url": parts[3],
                })
        print(json.dumps({"ok": True, "window": w, "tabs": rows}))

    elif op == "active_tab":
        w = int(req.get("window", 1))
        explicit_tab = req.get("tab")
        if explicit_tab is not None:
            out = osa(
                'on run argv\n'
                '  set w to (item 1 of argv) as integer\n'
                '  set t to (item 2 of argv) as integer\n'
                '  tell application "Safari"\n'
                '    if (count of windows) < w then error "No Safari window"\n'
                '    if (count of tabs of window w) < t then error "Tab index out of range"\n'
                '    set u to URL of tab t of window w\n'
                '    if u is missing value then set u to ""\n'
                '    set n to name of tab t of window w\n'
                '    if n is missing value then set n to ""\n'
                '    return (t as text) & "\t" & n & "\t" & u\n'
                '  end tell\n'
                'end run\n',
                w, int(explicit_tab), timeout=8,
            )
        else:
            out = osa(
                'on run argv\n'
                '  set w to (item 1 of argv) as integer\n'
                '  tell application "Safari"\n'
                '    if (count of windows) < w then error "No Safari window"\n'
                '    set ct to current tab of window w\n'
                '    set idx to index of ct\n'
                '    set u to URL of ct\n'
                '    if u is missing value then set u to ""\n'
                '    set n to name of ct\n'
                '    if n is missing value then set n to ""\n'
                '    return (idx as text) & "\t" & n & "\t" & u\n'
                '  end tell\n'
                'end run\n',
                w, timeout=8,
            )
        parts = out.split("\t", 2)
        if len(parts) != 3:
            raise RuntimeError(f"unexpected active_tab response: {out!r}")
        print(json.dumps({
            "ok": True,
            "window": w,
            "tab": int(parts[0]),
            "title": parts[1],
            "url": parts[2],
        }))

    elif op == "open":
        url = req["url"]
        w = int(req.get("window", 1))
        new_tab = bool(req.get("new_tab", False))
        activate = bool(req.get("activate", True))
        target_key = norm_url(url)

        reused = False
        tab_idx = None
        if not new_tab:
            # Scan existing tabs in window w for normalized URL match
            list_out = osa(
                'on run argv\n'
                '  set w to (item 1 of argv) as integer\n'
                '  tell application "Safari"\n'
                '    if (count of windows) < w then return ""\n'
                '    set o to ""\n'
                '    repeat with i from 1 to (count of tabs of window w)\n'
                '      set u to URL of tab i of window w\n'
                '      if u is missing value then set u to ""\n'
                '      set o to o & i & "\t" & u & linefeed\n'
                '    end repeat\n'
                '    return o\n'
                '  end tell\n'
                'end run\n',
                w, timeout=8,
            )
            for line in list_out.splitlines():
                parts = line.split("\t", 1)
                if len(parts) == 2 and parts[0].isdigit() and norm_url(parts[1]) == target_key:
                    tab_idx = int(parts[0])
                    reused = True
                    break

        if reused and tab_idx is not None:
            out = osa(
                'on run argv\n'
                '  set w to (item 1 of argv) as integer\n'
                '  set t to (item 2 of argv) as integer\n'
                '  set doAct to (item 3 of argv)\n'
                '  tell application "Safari"\n'
                '    if doAct is "1" then activate\n'
                '    set current tab of window w to tab t of window w\n'
                '    set u to URL of tab t of window w\n'
                '    if u is missing value then set u to ""\n'
                '    set n to name of tab t of window w\n'
                '    if n is missing value then set n to ""\n'
                '    return (t as text) & "\t" & n & "\t" & u\n'
                '  end tell\n'
                'end run\n',
                w, tab_idx, "1" if activate else "0", timeout=10,
            )
        else:
            out = osa(
                'on run argv\n'
                '  set targetUrl to item 1 of argv\n'
                '  set w to (item 2 of argv) as integer\n'
                '  set doAct to (item 3 of argv)\n'
                '  tell application "Safari"\n'
                '    if doAct is "1" then activate\n'
                '    if (count of windows) < w then\n'
                '      make new document with properties {URL:targetUrl}\n'
                '      set w to 1\n'
                '      set newTab to current tab of window 1\n'
                '    else\n'
                '      set newTab to make new tab at end of tabs of window w with properties {URL:targetUrl}\n'
                '      set current tab of window w to newTab\n'
                '    end if\n'
                '    delay 1.2\n'
                '    set idx to index of newTab\n'
                '    set u to URL of newTab\n'
                '    if u is missing value then set u to targetUrl\n'
                '    set n to name of newTab\n'
                '    if n is missing value then set n to ""\n'
                '    return (w as text) & "\t" & (idx as text) & "\t" & n & "\t" & u\n'
                '  end tell\n'
                'end run\n',
                url, w, "1" if activate else "0", timeout=15,
            )
            parts = out.split("\t", 3)
            print(json.dumps({
                "ok": True,
                "window": int(parts[0]),
                "tab": int(parts[1]),
                "title": parts[2],
                "url": parts[3],
                "reused": False,
            }))
            sys.exit(0)

        parts = out.split("\t", 2)
        print(json.dumps({
            "ok": True,
            "window": w,
            "tab": int(parts[0]),
            "title": parts[1],
            "url": parts[2],
            "reused": True,
        }))

    elif op == "goto":
        url = req["url"]
        w = int(req.get("window", 1))
        t = int(req.get("tab", 1))
        activate = bool(req.get("activate", True))
        out = osa(
            'on run argv\n'
            '  set targetUrl to item 1 of argv\n'
            '  set w to (item 2 of argv) as integer\n'
            '  set t to (item 3 of argv) as integer\n'
            '  set doAct to (item 4 of argv)\n'
            '  tell application "Safari"\n'
            '    if doAct is "1" then activate\n'
            '    set URL of tab t of window w to targetUrl\n'
            '    set current tab of window w to tab t of window w\n'
            '    delay 0.8\n'
            '    set u to URL of tab t of window w\n'
            '    if u is missing value then set u to targetUrl\n'
            '    set n to name of tab t of window w\n'
            '    if n is missing value then set n to ""\n'
            '    return n & "\t" & u\n'
            '  end tell\n'
            'end run\n',
            url, w, t, "1" if activate else "0", timeout=15,
        )
        parts = out.split("\t", 1)
        print(json.dumps({
            "ok": True,
            "window": w,
            "tab": t,
            "title": parts[0] if parts else "",
            "url": parts[1] if len(parts) > 1 else url,
        }))

    elif op == "focus":
        w = int(req.get("window", 1))
        t = int(req.get("tab", 1))
        out = osa(
            'on run argv\n'
            '  set w to (item 1 of argv) as integer\n'
            '  set t to (item 2 of argv) as integer\n'
            '  tell application "Safari"\n'
            '    activate\n'
            '    set current tab of window w to tab t of window w\n'
            '    set u to URL of tab t of window w\n'
            '    if u is missing value then set u to ""\n'
            '    set n to name of tab t of window w\n'
            '    if n is missing value then set n to ""\n'
            '    return n & "\t" & u\n'
            '  end tell\n'
            'end run\n',
            w, t, timeout=8,
        )
        parts = out.split("\t", 1)
        print(json.dumps({
            "ok": True,
            "window": w,
            "tab": t,
            "title": parts[0] if parts else "",
            "url": parts[1] if len(parts) > 1 else "",
        }))

    elif op == "js":
        expr = req["expr"]
        w = int(req.get("window", 1))
        t = int(req.get("tab", 1))
        out = osa(
            'on run argv\n'
            '  set jsSrc to item 1 of argv\n'
            '  set w to (item 2 of argv) as integer\n'
            '  set t to (item 3 of argv) as integer\n'
            '  tell application "Safari" to do JavaScript jsSrc in tab t of window w\n'
            'end run\n',
            expr, w, t, timeout=15,
        )
        print(json.dumps({"ok": True, "window": w, "tab": t, "result": out}))

    elif op == "close_tab":
        w = int(req.get("window", 1))
        t = int(req.get("tab", 1))
        expected_key = norm_url(req.get("expected_url", ""))
        cur_url = osa(
            'on run argv\n'
            '  set w to (item 1 of argv) as integer\n'
            '  set t to (item 2 of argv) as integer\n'
            '  tell application "Safari"\n'
            '    if (count of windows) < w or (count of tabs of window w) < t then return ""\n'
            '    set u to URL of tab t of window w\n'
            '    if u is missing value then return ""\n'
            '    return u\n'
            '  end tell\n'
            'end run\n',
            w, t, timeout=6,
        )
        if expected_key and norm_url(cur_url) != expected_key:
            print(json.dumps({"ok": False, "closed": False, "reason": "tab URL changed; refused to close"}))
            sys.exit(0)
        osa(
            'on run argv\n'
            '  set w to (item 1 of argv) as integer\n'
            '  set t to (item 2 of argv) as integer\n'
            '  tell application "Safari" to close tab t of window w\n'
            'end run\n',
            w, t, timeout=6,
        )
        print(json.dumps({"ok": True, "closed": True, "window": w, "tab": t}))

    else:
        raise RuntimeError(f"unknown safari op: {op!r}")
except Exception as exc:
    print(json.dumps({"ok": False, "error": str(exc)}))
    sys.exit(1)
"""


@dataclass(frozen=True)
class DisplayInfo:
    """Single online display reported by macOS ``SPDisplaysDataType``."""

    name: str
    width: int
    height: int
    pixels: int
    main: bool
    online: bool
    scaled_resolution: str = ""

    @property
    def megapixels(self) -> float:
        return round(self.pixels / 1_000_000.0, 1)

    @property
    def label(self) -> str:
        if self.width and self.height:
            return f"{self.name} ({self.width}x{self.height}, {self.megapixels} MP)"
        return self.name or "No display"


@dataclass(frozen=True)
class ScreenNode:
    """Live display, co-location, and Safari readiness profile for a hive node."""

    node: str
    ssh_host: str | None
    is_local: bool
    reachable: bool
    display: DisplayInfo | None
    locked: bool | None
    tb5_connected: bool
    same_lan: bool
    lan_subnets: list[str]
    safari_running: bool
    safari_js_ready: bool
    safari_tabs: int
    error: str = ""

    @property
    def colocated(self) -> bool:
        return self.is_local or self.tb5_connected or self.same_lan

    @property
    def colocation_label(self) -> str:
        if self.is_local:
            return "local"
        parts: list[str] = []
        if self.tb5_connected:
            parts.append("tb5")
        if self.same_lan:
            parts.append("lan")
        return "+".join(parts) if parts else "remote"

    @property
    def pixels(self) -> int:
        return self.display.pixels if self.display else 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node": self.node,
            "ssh_host": self.ssh_host,
            "is_local": self.is_local,
            "reachable": self.reachable,
            "display": asdict(self.display) if self.display else None,
            "display_label": self.display.label if self.display else "none",
            "pixels": self.pixels,
            "megapixels": self.display.megapixels if self.display else 0.0,
            "locked": self.locked,
            "tb5_connected": self.tb5_connected,
            "same_lan": self.same_lan,
            "colocated": self.colocated,
            "colocation": self.colocation_label,
            "lan_subnets": list(self.lan_subnets),
            "safari_running": self.safari_running,
            "safari_js_ready": self.safari_js_ready,
            "safari_tabs": self.safari_tabs,
            "error": self.error,
        }


@dataclass(frozen=True)
class BestScreenChoice:
    """Result of automatic best-screen selection across co-located hive nodes."""

    chosen: ScreenNode
    reason: str
    nodes: list[ScreenNode]

    def to_dict(self) -> dict[str, Any]:
        return {
            "chosen": self.chosen.node,
            "display": self.chosen.display.label if self.chosen.display else "none",
            "colocation": self.chosen.colocation_label,
            "reason": self.reason,
            "nodes": [n.to_dict() for n in self.nodes],
        }


@dataclass(frozen=True)
class CoworkSessionState:
    """Persisted co-working Safari target pinned on disk (``0600``)."""

    node: str
    ssh_host: str | None
    window: int
    tab: int
    url: str
    title: str
    display: str
    colocation: str
    source_node: str
    source_window: int | None
    source_tab: int | None
    pinned_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CoworkSessionState:
        return cls(
            node=str(raw.get("node") or "local"),
            ssh_host=str(raw["ssh_host"]) if raw.get("ssh_host") else None,
            window=max(1, int(raw.get("window") or 1)),
            tab=max(1, int(raw.get("tab") or 1)),
            url=str(raw.get("url") or ""),
            title=str(raw.get("title") or ""),
            display=str(raw.get("display") or ""),
            colocation=str(raw.get("colocation") or "local"),
            source_node=str(raw.get("source_node") or "local"),
            source_window=int(raw["source_window"]) if raw.get("source_window") is not None else None,
            source_tab=int(raw["source_tab"]) if raw.get("source_tab") is not None else None,
            pinned_at=str(raw.get("pinned_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )


def sanctum_home() -> Path:
    return Path(os.environ.get("SANCTUM_HOME", str(Path.home() / ".sanctum")))


def default_state_path() -> Path:
    return sanctum_home() / "state" / "safari-cowork.json"


def default_audit_log_path() -> Path:
    return Path.home() / ".openclaw" / "logs" / "sanctum-safari-cowork.jsonl"


def local_node_id(node_id_path: Path | None = None) -> str:
    """Read authoritative local hive node name from ``~/.sanctum/.node_id``."""
    path = node_id_path or (sanctum_home() / ".node_id")
    if path.exists():
        try:
            raw = path.read_text(encoding="utf-8").strip().lower()
        except OSError:
            raw = ""
        if raw and NODE_NAME_RE.match(raw):
            return raw
    host = socket.gethostname().split(".")[0].strip().lower()
    return host if NODE_NAME_RE.match(host) else "local"


def validate_node_name(name: str) -> str:
    clean = (name or "").strip().lower()
    if clean in ("auto", "local"):
        return clean
    if not NODE_NAME_RE.match(clean):
        raise UserError(
            f"Invalid hive node name {name!r}.",
            fix="Use 'auto', 'local', or a node declared in ~/.sanctum/instance.yaml.",
        )
    return clean


def validate_cowork_url(url: str) -> str:
    """Allow clean ``http://`` or ``https://`` URLs without credentials or control chars."""
    clean = (url or "").strip()
    if not clean or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise UserError("URL is empty or contains control characters.")
    parsed = urlparse(clean)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise UserError(
            f"Only http:// and https:// URLs can be cast to Safari, got {scheme or 'none'!r}.",
            fix="Open a web page URL (https://...) before casting across nodes.",
        )
    if parsed.username or parsed.password:
        raise UserError("Refusing to cast a URL containing embedded credentials.")
    if not (parsed.hostname or "").strip():
        raise UserError(f"URL is missing a hostname: {clean!r}")
    return clean


def normalize_url_key(url: str) -> str:
    """Canonical key for tab deduplication (case-insensitive host, ignore fragment/trailing slash)."""
    parsed = urlparse((url or "").strip())
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", parsed.query, ""))


def parse_displays_json(raw_json: str) -> list[DisplayInfo]:
    """Parse ``system_profiler SPDisplaysDataType -json`` into online ``DisplayInfo`` records."""
    if not raw_json or not raw_json.strip():
        return []
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []

    displays: list[DisplayInfo] = []
    for gpu in data.get("SPDisplaysDataType") or []:
        if not isinstance(gpu, dict):
            continue
        for item in gpu.get("spdisplays_ndrvs") or []:
            if not isinstance(item, dict):
                continue
            online_raw = str(item.get("spdisplays_online") or "spdisplays_yes").lower()
            online = online_raw in ("spdisplays_yes", "yes", "true", "1")
            if not online:
                continue

            raw_name = str(item.get("_name") or "Display").strip()
            disp_type = str(item.get("spdisplays_display_type") or "").lower()
            if raw_name.lower() == "color lcd" and "liquid-retina-xdr" in disp_type:
                name = "Built-in Liquid Retina XDR"
            elif raw_name.lower() == "color lcd" and "built-in" in disp_type:
                name = "Built-in Retina Display"
            else:
                name = raw_name

            width = 0
            height = 0
            for key in ("_spdisplays_pixels", "spdisplays_pixelresolution", "_spdisplays_resolution"):
                val = str(item.get(key) or "")
                m = PIXELS_RE.search(val)
                if m:
                    width, height = int(m.group(1)), int(m.group(2))
                    break

            main_raw = str(item.get("spdisplays_main") or "").lower()
            is_main = main_raw in ("spdisplays_yes", "yes", "true", "1")
            scaled = str(item.get("_spdisplays_resolution") or "").strip()
            displays.append(
                DisplayInfo(
                    name=name,
                    width=width,
                    height=height,
                    pixels=width * height,
                    main=is_main,
                    online=online,
                    scaled_resolution=scaled,
                )
            )
    displays.sort(key=lambda d: (d.pixels, d.main), reverse=True)
    return displays


def parse_network_signals(ifconfig_text: str) -> tuple[bool, list[str]]:
    """Extract ``(tb5_active, lan_rfc1918_slash24_subnets)`` from ``ifconfig`` output."""
    tb5_has_ip = False
    tb5_active = False
    lan_subnets: set[str] = set()

    cur_iface = ""
    cur_tb5_ip = False
    cur_status_active = False

    def _flush_iface() -> None:
        nonlocal tb5_has_ip, tb5_active
        if cur_iface.startswith("bridge") and cur_tb5_ip:
            tb5_has_ip = True
            if cur_status_active:
                tb5_active = True

    for raw_line in (ifconfig_text or "").splitlines():
        if raw_line and not raw_line[0].isspace() and ":" in raw_line:
            _flush_iface()
            cur_iface = raw_line.split(":", 1)[0].strip()
            cur_tb5_ip = False
            cur_status_active = False
            continue
        stripped = raw_line.strip()
        if stripped.startswith("status:"):
            cur_status_active = stripped.split(":", 1)[1].strip().lower() == "active"
        elif stripped.startswith("inet "):
            tokens = stripped.split()
            if len(tokens) < 2:
                continue
            try:
                ip = ipaddress.IPv4Address(tokens[1])
            except ValueError:
                continue
            if ip in TB5_NET:
                cur_tb5_ip = True
                continue
            if ip.is_loopback or ip.is_link_local or not ip.is_private:
                continue
            # Ignore CGNAT/Tailscale (100.64.0.0/10) — never a LAN co-location proof
            if ip in ipaddress.ip_network("100.64.0.0/10"):
                continue
            # Ignore virtual Docker/VM bridges (utun/lo/awdl/llw/anpi/vmnet)
            if cur_iface.startswith(("utun", "lo", "awdl", "llw", "anpi", "bridge", "vmenet")):
                continue
            net = ipaddress.ip_network(f"{ip}/24", strict=False)
            lan_subnets.add(str(net))
    _flush_iface()
    return (tb5_has_ip and tb5_active), sorted(lan_subnets)


def load_hive_nodes(instance_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load declared hive nodes from ``~/.sanctum/instance.yaml``."""
    raw = cfg.load_raw_if_present(instance_path)
    nodes = raw.get("nodes")
    if not isinstance(nodes, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, val in nodes.items():
        clean = str(key).strip().lower()
        if NODE_NAME_RE.match(clean) and isinstance(val, dict):
            out[clean] = dict(val)
    return out


def resolve_ssh_target(node_name: str, nodes: Mapping[str, Mapping[str, Any]]) -> str:
    """Resolve a validated SSH host string for a hive node declared in ``instance.yaml``."""
    block = nodes.get(node_name)
    if not block:
        available = ", ".join(sorted(nodes.keys())) or "none"
        raise UserError(
            f"Unknown hive node {node_name!r} (not in ~/.sanctum/instance.yaml).",
            fix=f"Use 'local', 'auto', or one of: {available}.",
        )
    host = str(block.get("tailscale_name") or block.get("host") or node_name).strip()
    ssh_user = str(block.get("ssh_user") or "").strip()
    target = f"{ssh_user}@{host}" if ssh_user and "@" not in host else host
    if not SSH_HOST_RE.match(target):
        raise UserError(f"Refusing unsafe SSH target {target!r} for node {node_name!r}.")
    return target


def _ssh_base_cmd(ssh_host: str, *, connect_timeout: int = 3) -> list[str]:
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "StrictHostKeyChecking=accept-new",
        ssh_host,
    ]


def _probe_single_node(
    node_name: str,
    *,
    is_local: bool,
    ssh_host: str | None,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SEC,
) -> tuple[str, dict[str, Any] | None, str]:
    cmd = (
        ["python3", "-c", _REMOTE_PROBE_SCRIPT]
        if is_local
        else [*_ssh_base_cmd(ssh_host or node_name, connect_timeout=2), "python3 -"]
    )
    stdin_payload = None if is_local else _REMOTE_PROBE_SCRIPT
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_payload,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return node_name, None, f"probe timed out after {timeout:.0f}s"
    except OSError as exc:
        return node_name, None, str(exc)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()
        return node_name, None, err[-1] if err else f"exit {proc.returncode}"
    try:
        parsed = json.loads(proc.stdout)
    except ValueError as exc:
        return node_name, None, f"invalid probe JSON: {exc}"
    if not isinstance(parsed, dict):
        return node_name, None, "probe returned non-object JSON"
    return node_name, parsed, ""


def probe_screens(
    *,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SEC,
) -> list[ScreenNode]:
    """Probe the local Mac and all configured hive peers in parallel."""
    me = local_node_id(node_id_path)
    roster = load_hive_nodes(instance_path)

    targets: list[tuple[str, bool, str | None]] = [(me, True, None)]
    for peer_name in sorted(roster.keys()):
        if peer_name == me:
            continue
        try:
            ssh_host = resolve_ssh_target(peer_name, roster)
        except UserError:
            continue
        targets.append((peer_name, False, ssh_host))

    raw_results: dict[str, tuple[dict[str, Any] | None, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        futs = {
            pool.submit(_probe_single_node, n, is_local=loc, ssh_host=sh, timeout=timeout): n
            for n, loc, sh in targets
        }
        for fut in concurrent.futures.as_completed(futs):
            n, payload, err = fut.result()
            raw_results[n] = (payload, err)

    local_payload, _ = raw_results.get(me, (None, ""))
    local_tb5, local_lans = parse_network_signals(
        str(local_payload.get("ifconfig") or "") if local_payload else ""
    )
    local_lan_set = set(local_lans)

    screens: list[ScreenNode] = []
    for n, is_loc, node_ssh_host in targets:
        payload, err = raw_results.get(n, (None, "not probed"))
        if payload is None:
            screens.append(
                ScreenNode(
                    node=n,
                    ssh_host=node_ssh_host,
                    is_local=is_loc,
                    reachable=False,
                    display=None,
                    locked=None,
                    tb5_connected=False,
                    same_lan=False,
                    lan_subnets=[],
                    safari_running=False,
                    safari_js_ready=False,
                    safari_tabs=0,
                    error=err,
                )
            )
            continue

        displays = parse_displays_json(str(payload.get("displays_json") or ""))
        best_disp = displays[0] if displays else None
        peer_tb5, peer_lans = parse_network_signals(str(payload.get("ifconfig") or ""))
        tb5_pair = (not is_loc) and local_tb5 and peer_tb5
        shared_lan = (not is_loc) and bool(local_lan_set.intersection(peer_lans))
        screens.append(
            ScreenNode(
                node=n,
                ssh_host=node_ssh_host,
                is_local=is_loc,
                reachable=True,
                display=best_disp,
                locked=payload.get("locked") if isinstance(payload.get("locked"), bool) else None,
                tb5_connected=tb5_pair,
                same_lan=shared_lan,
                lan_subnets=peer_lans,
                safari_running=bool(payload.get("safari_running")),
                safari_js_ready=bool(payload.get("safari_js_ready")),
                safari_tabs=int(payload.get("safari_tabs") or 0),
                error="",
            )
        )

    screens.sort(key=lambda s: (s.is_local, s.colocated, s.pixels), reverse=True)
    return screens


def pick_best_screen(nodes: list[ScreenNode]) -> BestScreenChoice:
    """Select the largest present co-located screen across ``nodes``.

    Pure function (unit-tested directly). Presence rules:
    - Physical Thunderbolt 5 dock (``tb5_connected``): cabled on the same desk, so eligible
      whenever an online display is attached (even if idle-locked while typing on the laptop).
    - Shared LAN only (``same_lan`` without TB5): eligible only when unlocked (avoids beaming
      across rooms to a locked desktop).
    - Remote Tailnet (not co-located): NEVER auto-selected (explicit ``--to <node>`` only).
    """
    if not nodes:
        raise LocalError("No screens probed.")
    local_nodes = [n for n in nodes if n.is_local]
    local_node = local_nodes[0] if local_nodes else nodes[0]

    eligible: list[ScreenNode] = [local_node]
    for cand in nodes:
        if cand.is_local:
            continue
        if not cand.reachable:
            continue
        if not cand.colocated:
            continue
        if cand.pixels <= 0:
            continue
        if cand.locked is True and not cand.tb5_connected:
            continue
        eligible.append(cand)

    # Prefer strictly larger display; tie-break by unlocked, safari_js_ready, tb5_connected, local.
    eligible.sort(
        key=lambda n: (
            n.pixels,
            n.locked is not True,
            n.safari_js_ready,
            n.tb5_connected,
            n.is_local,
        ),
        reverse=True,
    )
    winner = eligible[0]

    if winner.is_local:
        remote_bigger = [
            n
            for n in nodes
            if not n.is_local and n.reachable and n.pixels > local_node.pixels
        ]
        if remote_bigger:
            r0 = remote_bigger[0]
            if not r0.colocated:
                reason = (
                    f"Staying on local {winner.node} ({winner.display.label if winner.display else 'local'}): "
                    f"{r0.node} has a larger display but is not co-located (no TB5 or shared LAN)."
                )
            elif r0.locked is True:
                reason = (
                    f"Staying on local {winner.node}: {r0.node} is on LAN without TB5 and its screen is locked."
                )
            else:
                reason = f"Local {winner.node} is the best ready screen."
        else:
            reason = f"Local {winner.node} has the best present screen."
    else:
        ratio = (
            f" ({winner.pixels / local_node.pixels:.1f}x more pixels than {local_node.node})"
            if local_node.pixels > 0
            else ""
        )
        disp_label = winner.display.label if winner.display else "external display"
        lock_note = (
            "screen currently locked (wake on desk)"
            if winner.locked is True
            else "unlocked"
        )
        reason = (
            f"Auto-selected {winner.node}: {disp_label}, co-located via {winner.colocation_label}, "
            f"{lock_note}{ratio}."
        )

    return BestScreenChoice(chosen=winner, reason=reason, nodes=nodes)


def save_cowork_state(
    state: CoworkSessionState,
    *,
    state_path: Path | None = None,
) -> Path:
    path = state_path or default_state_path()
    if path.is_symlink():
        raise LocalError(f"Refusing to write through symlink: {path}")
    if path.parent.is_symlink():
        raise LocalError(f"Refusing to write inside symlinked directory: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".safari-cowork-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        written = os.write(fd, raw)
        os.close(fd)
        if written != len(raw):
            raise OSError("short write")
        tmp_path.replace(path)
        path.chmod(0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def load_cowork_state(*, state_path: Path | None = None) -> CoworkSessionState | None:
    path = state_path or default_state_path()
    if not path.exists() or path.is_symlink():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return CoworkSessionState.from_dict(raw)


def clear_cowork_state(*, state_path: Path | None = None) -> bool:
    path = state_path or default_state_path()
    if path.is_symlink():
        raise LocalError(f"Refusing to unlink symlink: {path}")
    if path.exists():
        path.unlink()
        return True
    return False


def append_cowork_audit(
    *,
    action: str,
    node: str,
    ok: bool,
    detail: dict[str, Any] | None = None,
    audit_log: Path | None = None,
) -> Path:
    """Fail-closed append-only JSONL audit record (mode ``0600``)."""
    log_path = audit_log or default_audit_log_path()
    if log_path.is_symlink():
        raise LocalError(f"Refusing to write audit log symlink: {log_path}")
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(),
        "tool": "sanctum-safari-cowork",
        "action": action,
        "node": node,
        "ok": ok,
        "pid": os.getpid(),
    }
    if detail:
        record["detail"] = detail
    line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            written = os.write(fd, line)
            if written != len(line):
                raise OSError("short write to safari audit log")
        finally:
            os.close(fd)
    except OSError as exc:
        raise LocalError(
            f"safari_audit_log_unavailable: cannot write {log_path}: {exc}",
            fix="Check permissions on ~/.openclaw/logs before driving Safari.",
        ) from exc
    return log_path


def run_safari_driver(
    *,
    is_local: bool,
    ssh_host: str | None,
    op: str,
    payload: dict[str, Any] | None = None,
    timeout: float = DEFAULT_OP_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Execute a Safari operation locally or over stdin-safe SSH."""
    req = {"op": op, **(payload or {})}
    encoded_req = json.dumps(req)
    if is_local:
        cmd = ["python3", "-c", _SAFARI_DRIVER_SCRIPT]
        stdin_text = encoded_req
    else:
        if not ssh_host or not SSH_HOST_RE.match(ssh_host):
            raise UserError(f"Invalid SSH target {ssh_host!r}.")
        # Base64-encode the driver so remote login shell (zsh/bash) sees only [A-Za-z0-9+/=],
        # while the JSON request payload (URL / JS) still flows cleanly over stdin.
        script_b64 = base64.b64encode(_SAFARI_DRIVER_SCRIPT.encode("utf-8")).decode("ascii")
        remote_cmd = f"python3 -c 'import base64,sys;exec(base64.b64decode(sys.argv[1]))' {script_b64}"
        cmd = [*_ssh_base_cmd(ssh_host, connect_timeout=3), remote_cmd]
        stdin_text = encoded_req

    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise NetworkError(
            f"Safari operation {op!r} timed out after {timeout:.0f}s on {ssh_host or 'local'}."
        ) from exc
    except OSError as exc:
        raise LocalError(f"Failed to invoke Safari driver for {op!r}: {exc}") from exc

    stdout = proc.stdout.strip()
    parsed: dict[str, Any] | None = None
    if stdout:
        try:
            obj = json.loads(stdout.splitlines()[-1])
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None

    if proc.returncode != 0 or not parsed or not parsed.get("ok"):
        err_msg = (
            str(parsed.get("error"))
            if parsed and parsed.get("error")
            else (proc.stderr.strip() or stdout or f"exit {proc.returncode}")
        )
        if "Allow JavaScript from Apple Events" in err_msg or "JavaScript" in err_msg:
            raise LocalError(
                f"Safari JavaScript execution refused on {ssh_host or 'local'}: {err_msg}",
                fix="Enable Safari > Settings > Advanced > Show features for web developers > Allow JavaScript from Apple Events.",
            )
        if not is_local and proc.returncode == 255:
            raise NetworkError(
                f"SSH to {ssh_host} failed: {err_msg}",
                fix="Verify SSH reachability and Tailscale/TB5 link to the target Mac.",
            )
        raise LocalError(f"Safari {op!r} failed on {ssh_host or 'local'}: {err_msg}")
    return parsed


def _resolve_active_target(
    *,
    node_override: str | None = None,
    window_override: int | None = None,
    tab_override: int | None = None,
    state_path: Path | None = None,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
) -> tuple[str, bool, str | None, int, int]:
    """Return ``(node_name, is_local, ssh_host, window, tab)`` for an operation."""
    me = local_node_id(node_id_path)
    state = load_cowork_state(state_path=state_path)
    env_node = os.environ.get("SAFARI_NODE", "").strip()
    requested = validate_node_name(node_override or env_node or (state.node if state else "local"))

    if requested == "auto":
        choice = pick_best_screen(
            probe_screens(instance_path=instance_path, node_id_path=node_id_path)
        )
        target_node = choice.chosen.node
        is_loc = choice.chosen.is_local
        ssh_host = choice.chosen.ssh_host
    elif requested in ("local", me):
        target_node = me
        is_loc = True
        ssh_host = None
    else:
        roster = load_hive_nodes(instance_path)
        target_node = requested
        is_loc = False
        ssh_host = resolve_ssh_target(requested, roster)

    win = window_override if window_override is not None else (
        state.window if state and state.node == target_node else 1
    )
    tab = tab_override if tab_override is not None else (
        state.tab if state and state.node == target_node else 1
    )
    return target_node, is_loc, ssh_host, max(1, win), max(1, tab)


def cast_session(
    *,
    url: str | None = None,
    to: str = "auto",
    from_tab: int | None = None,
    from_window: int = 1,
    new_tab: bool = False,
    move: bool = False,
    state_path: Path | None = None,
    audit_log: Path | None = None,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
) -> dict[str, Any]:
    """Cast a Safari co-working tab (explicit URL or local active tab) to the best screen."""
    me = local_node_id(node_id_path)
    target_req = validate_node_name(to)

    src_win: int | None = None
    src_tab: int | None = None
    target_url = url
    if not target_url:
        active = run_safari_driver(
            is_local=True,
            ssh_host=None,
            op="active_tab",
            payload={"window": from_window, "tab": from_tab},
        )
        target_url = str(active.get("url") or "")
        src_win = int(active.get("window") or from_window)
        src_tab = int(active.get("tab") or 1)
    clean_url = validate_cowork_url(target_url)

    nodes = probe_screens(instance_path=instance_path, node_id_path=node_id_path)
    if target_req == "auto":
        choice = pick_best_screen(nodes)
        dest = choice.chosen
        selection_reason = choice.reason
    elif target_req in ("local", me):
        dest = next((n for n in nodes if n.is_local), nodes[0])
        selection_reason = f"Pinned explicitly to local node {dest.node}."
    else:
        matched = next((n for n in nodes if n.node == target_req), None)
        if matched is None:
            roster = load_hive_nodes(instance_path)
            ssh_host = resolve_ssh_target(target_req, roster)
            dest = ScreenNode(
                node=target_req,
                ssh_host=ssh_host,
                is_local=False,
                reachable=True,
                display=None,
                locked=None,
                tb5_connected=False,
                same_lan=False,
                lan_subnets=[],
                safari_running=True,
                safari_js_ready=False,
                safari_tabs=0,
            )
        else:
            if not matched.reachable:
                raise NetworkError(
                    f"Target node {target_req!r} is unreachable: {matched.error or 'offline'}.",
                    fix="Check Tailscale/TB5 link or use --to local.",
                )
            dest = matched
        selection_reason = f"Explicitly cast to {dest.node} ({dest.display.label if dest.display else 'remote'})."

    opened = run_safari_driver(
        is_local=dest.is_local,
        ssh_host=dest.ssh_host,
        op="open",
        payload={"url": clean_url, "window": 1, "new_tab": new_tab, "activate": True},
    )

    source_closed = False
    if move and not dest.is_local and src_win is not None and src_tab is not None:
        close_res = run_safari_driver(
            is_local=True,
            ssh_host=None,
            op="close_tab",
            payload={"window": src_win, "tab": src_tab, "expected_url": clean_url},
        )
        source_closed = bool(close_res.get("closed"))

    now = datetime.now(UTC).isoformat()
    state = CoworkSessionState(
        node=dest.node,
        ssh_host=dest.ssh_host,
        window=int(opened["window"]),
        tab=int(opened["tab"]),
        url=str(opened.get("url") or clean_url),
        title=str(opened.get("title") or ""),
        display=dest.display.label if dest.display else dest.node,
        colocation=dest.colocation_label,
        source_node=me,
        source_window=src_win,
        source_tab=src_tab,
        pinned_at=now,
        updated_at=now,
    )
    saved_path = save_cowork_state(state, state_path=state_path)
    append_cowork_audit(
        action="cast",
        node=dest.node,
        ok=True,
        detail={
            "url": clean_url,
            "window": state.window,
            "tab": state.tab,
            "reused": bool(opened.get("reused")),
            "colocation": dest.colocation_label,
            "source_closed": source_closed,
        },
        audit_log=audit_log,
    )
    return {
        "ok": True,
        "state": state.to_dict(),
        "state_path": str(saved_path),
        "reused": bool(opened.get("reused")),
        "source_closed": source_closed,
        "reason": selection_reason,
        "safari_js_ready": dest.safari_js_ready,
    }


def pull_session(
    *,
    close_remote: bool = False,
    state_path: Path | None = None,
    audit_log: Path | None = None,
    node_id_path: Path | None = None,
) -> dict[str, Any]:
    """Pull the currently pinned remote co-working tab back to local Safari."""
    me = local_node_id(node_id_path)
    state = load_cowork_state(state_path=state_path)
    if state is None or state.node in ("local", me) or not state.ssh_host:
        raise UserError(
            "No active remote Safari co-working session to pull.",
            fix="Run 'sanctum safari cast' first to send a session to another Mac.",
        )

    remote_tab = run_safari_driver(
        is_local=False,
        ssh_host=state.ssh_host,
        op="active_tab",
        payload={"window": state.window, "tab": state.tab},
    )
    pull_url = validate_cowork_url(str(remote_tab.get("url") or state.url))
    opened = run_safari_driver(
        is_local=True,
        ssh_host=None,
        op="open",
        payload={"url": pull_url, "window": 1, "new_tab": False, "activate": True},
    )

    remote_closed = False
    if close_remote:
        closed = run_safari_driver(
            is_local=False,
            ssh_host=state.ssh_host,
            op="close_tab",
            payload={"window": state.window, "tab": state.tab, "expected_url": pull_url},
        )
        remote_closed = bool(closed.get("closed"))

    now = datetime.now(UTC).isoformat()
    new_state = CoworkSessionState(
        node=me,
        ssh_host=None,
        window=int(opened["window"]),
        tab=int(opened["tab"]),
        url=str(opened.get("url") or pull_url),
        title=str(opened.get("title") or ""),
        display=f"local ({me})",
        colocation="local",
        source_node=state.node,
        source_window=state.window,
        source_tab=state.tab,
        pinned_at=now,
        updated_at=now,
    )
    saved_path = save_cowork_state(new_state, state_path=state_path)
    append_cowork_audit(
        action="pull",
        node=me,
        ok=True,
        detail={
            "from_node": state.node,
            "url": pull_url,
            "remote_closed": remote_closed,
        },
        audit_log=audit_log,
    )
    return {
        "ok": True,
        "from_node": state.node,
        "remote_closed": remote_closed,
        "state": new_state.to_dict(),
        "state_path": str(saved_path),
    }


def pin_target(
    *,
    node: str = "auto",
    window: int = 1,
    tab: int | None = None,
    state_path: Path | None = None,
    audit_log: Path | None = None,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
) -> dict[str, Any]:
    """Pin co-working target node/window/tab without opening a new tab."""
    me = local_node_id(node_id_path)
    req_node = validate_node_name(node)

    if req_node == "auto":
        choice = pick_best_screen(
            probe_screens(instance_path=instance_path, node_id_path=node_id_path)
        )
        target = choice.chosen
        reason = choice.reason
    elif req_node in ("local", me):
        nodes = probe_screens(instance_path=instance_path, node_id_path=node_id_path)
        target = next((n for n in nodes if n.is_local), nodes[0])
        reason = f"Pinned to local node {target.node}."
    else:
        roster = load_hive_nodes(instance_path)
        ssh_host = resolve_ssh_target(req_node, roster)
        target = ScreenNode(
            node=req_node,
            ssh_host=ssh_host,
            is_local=False,
            reachable=True,
            display=None,
            locked=None,
            tb5_connected=False,
            same_lan=False,
            lan_subnets=[],
            safari_running=True,
            safari_js_ready=False,
            safari_tabs=0,
        )
        reason = f"Pinned to hive node {req_node}."

    active = run_safari_driver(
        is_local=target.is_local,
        ssh_host=target.ssh_host,
        op="active_tab",
        payload={"window": max(1, window), "tab": tab},
    )
    now = datetime.now(UTC).isoformat()
    state = CoworkSessionState(
        node=target.node,
        ssh_host=target.ssh_host,
        window=int(active["window"]),
        tab=int(active["tab"]),
        url=str(active.get("url") or ""),
        title=str(active.get("title") or ""),
        display=target.display.label if target.display else target.node,
        colocation=target.colocation_label,
        source_node=me,
        source_window=None,
        source_tab=None,
        pinned_at=now,
        updated_at=now,
    )
    saved_path = save_cowork_state(state, state_path=state_path)
    append_cowork_audit(
        action="target",
        node=target.node,
        ok=True,
        detail={"window": state.window, "tab": state.tab},
        audit_log=audit_log,
    )
    return {
        "ok": True,
        "reason": reason,
        "state": state.to_dict(),
        "state_path": str(saved_path),
    }


def list_tabs(
    *,
    node: str | None = None,
    window: int | None = None,
    state_path: Path | None = None,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
) -> dict[str, Any]:
    target_node, is_loc, ssh_host, win, pinned_tab = _resolve_active_target(
        node_override=node,
        window_override=window,
        state_path=state_path,
        instance_path=instance_path,
        node_id_path=node_id_path,
    )
    res = run_safari_driver(
        is_local=is_loc,
        ssh_host=ssh_host,
        op="tabs",
        payload={"window": win},
    )
    return {
        "ok": True,
        "node": target_node,
        "window": win,
        "pinned_tab": pinned_tab,
        "tabs": res.get("tabs", []),
    }


def eval_js(
    expr: str,
    *,
    node: str | None = None,
    window: int | None = None,
    tab: int | None = None,
    state_path: Path | None = None,
    audit_log: Path | None = None,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
) -> dict[str, Any]:
    if not expr or not expr.strip():
        raise UserError("JavaScript expression is empty.")
    encoded = expr.encode("utf-8")
    if len(encoded) > MAX_JS_BYTES:
        raise UserError(f"JavaScript payload exceeds {MAX_JS_BYTES} bytes.")
    target_node, is_loc, ssh_host, win, tab_idx = _resolve_active_target(
        node_override=node,
        window_override=window,
        tab_override=tab,
        state_path=state_path,
        instance_path=instance_path,
        node_id_path=node_id_path,
    )
    res = run_safari_driver(
        is_local=is_loc,
        ssh_host=ssh_host,
        op="js",
        payload={"expr": expr, "window": win, "tab": tab_idx},
    )
    # Audit hash + byte length only — never write raw form values or JS secrets to log.
    digest = hashlib.sha256(encoded).hexdigest()[:16]
    append_cowork_audit(
        action="js",
        node=target_node,
        ok=True,
        detail={"window": win, "tab": tab_idx, "bytes": len(encoded), "sha256_16": digest},
        audit_log=audit_log,
    )
    return {
        "ok": True,
        "node": target_node,
        "window": win,
        "tab": tab_idx,
        "result": str(res.get("result") or ""),
    }


def wait_js(
    expr: str,
    *,
    timeout: float = DEFAULT_WAIT_TIMEOUT_SEC,
    poll_interval: float = 0.8,
    node: str | None = None,
    window: int | None = None,
    tab: int | None = None,
    state_path: Path | None = None,
    audit_log: Path | None = None,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
) -> dict[str, Any]:
    wrapped = f"(function(){{try{{return (({expr}))?'true':'false'}}catch(e){{return 'false'}}}})()"
    deadline = time.monotonic() + max(1.0, timeout)
    started = time.monotonic()
    while True:
        res = eval_js(
            wrapped,
            node=node,
            window=window,
            tab=tab,
            state_path=state_path,
            audit_log=audit_log,
            instance_path=instance_path,
            node_id_path=node_id_path,
        )
        if res["result"].strip().lower() == "true":
            return {
                "ok": True,
                "node": res["node"],
                "window": res["window"],
                "tab": res["tab"],
                "elapsed_sec": round(time.monotonic() - started, 2),
            }
        if time.monotonic() >= deadline:
            raise LocalError(f"Timed out after {timeout:.0f}s waiting for JS condition on {res['node']}.")
        time.sleep(poll_interval)


def navigate_pinned(
    url: str,
    *,
    node: str | None = None,
    window: int | None = None,
    tab: int | None = None,
    state_path: Path | None = None,
    audit_log: Path | None = None,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
) -> dict[str, Any]:
    clean_url = validate_cowork_url(url)
    target_node, is_loc, ssh_host, win, tab_idx = _resolve_active_target(
        node_override=node,
        window_override=window,
        tab_override=tab,
        state_path=state_path,
        instance_path=instance_path,
        node_id_path=node_id_path,
    )
    res = run_safari_driver(
        is_local=is_loc,
        ssh_host=ssh_host,
        op="goto",
        payload={"url": clean_url, "window": win, "tab": tab_idx, "activate": True},
    )
    prev = load_cowork_state(state_path=state_path)
    if prev and prev.node == target_node:
        updated = CoworkSessionState(
            **{
                **prev.to_dict(),
                "window": win,
                "tab": tab_idx,
                "url": str(res.get("url") or clean_url),
                "title": str(res.get("title") or prev.title),
                "updated_at": datetime.now(UTC).isoformat(),
            }
        )
        save_cowork_state(updated, state_path=state_path)
    append_cowork_audit(
        action="goto",
        node=target_node,
        ok=True,
        detail={"window": win, "tab": tab_idx, "url": clean_url},
        audit_log=audit_log,
    )
    return {
        "ok": True,
        "node": target_node,
        "window": win,
        "tab": tab_idx,
        "url": str(res.get("url") or clean_url),
        "title": str(res.get("title") or ""),
    }


def focus_pinned(
    *,
    node: str | None = None,
    window: int | None = None,
    tab: int | None = None,
    state_path: Path | None = None,
    audit_log: Path | None = None,
    instance_path: Path | None = None,
    node_id_path: Path | None = None,
) -> dict[str, Any]:
    target_node, is_loc, ssh_host, win, tab_idx = _resolve_active_target(
        node_override=node,
        window_override=window,
        tab_override=tab,
        state_path=state_path,
        instance_path=instance_path,
        node_id_path=node_id_path,
    )
    res = run_safari_driver(
        is_local=is_loc,
        ssh_host=ssh_host,
        op="focus",
        payload={"window": win, "tab": tab_idx},
    )
    append_cowork_audit(
        action="focus",
        node=target_node,
        ok=True,
        detail={"window": win, "tab": tab_idx},
        audit_log=audit_log,
    )
    return {
        "ok": True,
        "node": target_node,
        "window": win,
        "tab": tab_idx,
        "url": str(res.get("url") or ""),
        "title": str(res.get("title") or ""),
    }
