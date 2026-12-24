"""``sanctum uninstall`` — take the programs off this Mac, keep the data, name what stays.

User data never dies here. The default keeps it in place, and ``--purge`` only gives ``~/.sanctum``
another name. Everything that stays is named, with its size and the command that removes it: after
the last step there is no program left that could tell the user.

What it removes:
  - LaunchAgents: stops every ``haus.sanctum.*`` job, the only prefix that Sanctum writes since
    0.15.5, and the 1 job from before. Renames the plists with ``.uninstalled-YYYY-MM-DD-HHMMSS``
  - the Python server of ``sanctum dragon start``, when it runs
  - Keychain: the entries in ``KEYCHAIN_SERVICES``
  - the programs that Sanctum downloaded into ``~/.sanctum``. An install downloads them again
  - SanctumBridge.app, SanctumLauncher.app and Sanctum Setup.app: renamed like the plists
  - the Homebrew formula and tap. This comes last, because this program runs from there

What it only names: the data, the models, the chats with Yoda, packages that other programs can
need too, and everything that needs a password.

What it never touches: the backups in the cloud and the key that opens them.
"""

from __future__ import annotations

import contextlib
import os
import pwd
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from rich.console import Console
from rich.markup import escape
from rich.prompt import Confirm
from rich.table import Table

from sanctum_cli import hive_pulse, model_pins, service_user
from sanctum_cli.backends import gdrive
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.commands import haus_cmd, node
from sanctum_cli.commands import yoda as yoda_cmd
from sanctum_cli.net import heal, link

if TYPE_CHECKING:
    from collections.abc import Callable

console = Console()

# Everything outside the home folder is below this. The tests point it at a folder of their own.
SYSTEM = Path("/")
APPS = ("SanctumBridge.app", "SanctumLauncher.app", "Sanctum Setup.app")
TO_INSTALL_AGAIN = "brew install sanctum-haus/sanctum/sanctum-cli && sanctum onboard --recipe family"
# From https://github.com/Homebrew/install.
REMOVE_HOMEBREW = (
    '/bin/bash -c "$(curl -fsSL '
    'https://raw.githubusercontent.com/Homebrew/install/HEAD/uninstall.sh)"'
)

# (service, account). Names verified against the real write sites — the old
# list had drifted, so some keys SURVIVED 'uninstall': 'gemini-api-key' was
# never written (it's google-ai-api-key) and 'b2-application-key-id' should be
# 'b2-account-id'. 'firewalla-bridge-token' is a FILE (~/.sanctum/secrets), not
# a Keychain entry, so it's dropped here. The restic passphrase
# (sanctum-backup-key) is deliberately PRESERVED: uninstall keeps the cloud
# bucket + ~/.sanctum, and that passphrase is the only thing that decrypts the
# preserved backups — revoking it would strand them.
KEYCHAIN_SERVICES = [
    ("openrouter-api-key", "sanctum"),
    ("openrouter-mgmt-key", "sanctum"),
    ("openrouter-mgmt-key-backup", "sanctum"),
    ("anthropic-api-key", "sanctum"),
    ("google-ai-api-key", "sanctum"),   # was gemini-api-key (never written)
    ("r2-account-id", "sanctum"),
    ("r2-access-key-id", "sanctum"),
    ("r2-secret-access-key", "sanctum"),
    ("b2-account-id", "sanctum"),        # was b2-application-key-id
    ("b2-application-key", "sanctum"),
    ("tailscale-oauth-client-id", "sanctum"),
    ("tailscale-oauth-secret", "sanctum"),
    ("sanctum-proxy-client", "sanctum"),  # the token of the local proxy, made on this Mac
    ("bell-hub-admin", "admin"),         # default device-admin entries
    ("orbi-admin", "admin"),
]


# ─── Shared single-item teardown primitives ──────────────────────────
#
# These are the smallest reversible/destructive units. The global uninstall
# below calls them, and ``commands/module.py`` reuses them as the real
# adapters behind injected callables so the teardown logic lives in one place.


def bootout_label(label: str, domain: str | None = None) -> None:
    """Bootout one LaunchAgent/Daemon label from the given launchd domain.

    Args:
        label:  The launchd label (e.g. ``haus.sanctum.backup``).
        domain: The launchd domain prefix.  Defaults to ``gui/<uid>`` (the
                current user's GUI domain) when None — preserving the original
                global-uninstall behavior for existing call sites that omit it.

    Idempotent at the launchctl level: booting out a label that is not
    loaded is a no-op (non-zero rc, ignored). Touches launchd only — does
    NOT rename or delete any plist file.
    """
    resolved_domain = domain if domain is not None else f"gui/{os.getuid()}"
    subprocess.run(
        ["launchctl", "bootout", f"{resolved_domain}/{label}"],
        capture_output=True,
        text=True,
        check=False,
    )


def revoke_keychain_entry(account: str, service: str) -> bool:
    """Delete one generic-password entry. Returns True iff it existed + was
    deleted (rc==0). Missing entries return False (not an error)."""
    result = subprocess.run(
        ["security", "delete-generic-password", "-a", account, "-s", service],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def rename_with_suffix(path: Path, suffix: str) -> bool:
    """Rename *path* by appending *suffix* (recoverable, not a delete).

    Returns True iff the path existed and the rename succeeded. A
    ``{date}`` token in *suffix* is expanded to today's UTC YYYY-MM-DD.
    """
    if not path.exists():
        return False
    rendered = suffix.replace("{date}", datetime.now(UTC).strftime("%Y-%m-%d"))
    try:
        path.rename(path.with_name(path.name + rendered))
    except OSError as exc:
        console.print(f"  [yellow]could not rename {path}: {exc}[/]")
        return False
    return True


def _is_in_keychain(account: str, service: str) -> bool:
    """True unless the Keychain says that there is no such entry (44). It does not read the key."""
    result = subprocess.run(
        ["security", "find-generic-password", "-a", account, "-s", service],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode != 44


def _revoke_keychain_entries() -> list[str]:
    """Delete every known sanctum Keychain entry, each under its PAIRED account
    (not a hardcoded 'sanctum' — device-admin entries live under 'admin').
    Returns the services that are still there, for example because the Keychain
    is locked."""
    return [
        service
        for service, account in KEYCHAIN_SERVICES
        if not revoke_keychain_entry(account, service) and _is_in_keychain(account, service)
    ]


def _untap_homebrew() -> bool:
    """Uninstall ``sanctum-haus/sanctum/sanctum-cli`` if present, then untap ``sanctum-haus/sanctum``."""
    if not shutil.which("brew"):
        return False
    installed = subprocess.run(
        ["brew", "list", "--versions", "sanctum-haus/sanctum/sanctum-cli"],
        capture_output=True,
        text=True,
        check=False,
    )
    if installed.returncode == 0:
        uninstalled = subprocess.run(
            ["brew", "uninstall", "sanctum-haus/sanctum/sanctum-cli"],
            capture_output=True,
            text=True,
            check=False,
        )
        if uninstalled.returncode != 0:
            return False
    result = subprocess.run(
        ["brew", "untap", "sanctum-haus/sanctum"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


# ─── What is on this Mac ─────────────────────────────────────────────


@dataclass(frozen=True)
class Left:
    """Something that stays on this Mac, for the user."""

    what: str
    size: int | None = None  # None when there is no file to measure
    commands: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    """What the uninstall does. The dry run shows it, and the real run shows it and follows it."""

    agents: list[Path]
    dragon_server: bool
    programs: list[Path]
    apps: list[Path]
    ending: str  # what the files of the agents and the apps get behind their names
    purged: Path | None  # the new name of ~/.sanctum


def _sanctum() -> Path:
    return Path.home() / ".sanctum"


def _brew() -> Path:
    """The folder of Homebrew. It is ``/usr/local`` on a Mac with an Intel chip."""
    places = (SYSTEM / "opt/homebrew", SYSTEM / "usr/local")
    return next((place for place in places if (place / "Cellar").is_dir()), places[0])


def _size(*paths: Path) -> int:
    """The bytes of all files below these paths. It does not follow links."""
    total = 0
    for path in paths:
        files = [path]
        if path.is_dir() and not path.is_symlink():
            files = [Path(folder, name) for folder, _, names in os.walk(path) for name in names]
        for file in files:
            try:
                total += file.lstat().st_size
            except OSError:  # it is gone, or this user may not see it
                continue
    return total


def _human(size: int) -> str:
    """As the Finder counts."""
    if size >= 1_000_000_000:
        return f"{size / 1_000_000_000:.1f} GB"
    return f"{size / 1_000_000:.0f} MB" if size >= 1_000_000 else "under 1 MB"


def _count(things: list[str], word: str) -> str:
    return f"{len(things)} {word}{'' if len(things) == 1 else 's'}"


def _typed(*paths: Path) -> str:
    """The paths as a person types them in Terminal."""
    home = Path.home()
    return " ".join(
        "~/" + shlex.quote(str(path.relative_to(home)))
        if path.is_relative_to(home)
        else shlex.quote(str(path))
        for path in paths
    )


def _mentions(file: Path, text: str) -> bool:
    try:
        return text in file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _old_name(label: str) -> str:
    """The name of this job before version 0.15.5. Such a job can still run."""
    return label.replace("haus.", "com.", 1)


def _launchagents() -> list[Path]:
    folder = Path.home() / "Library/LaunchAgents"
    names = ("haus.sanctum.*.plist", f"{_old_name(link.SENTINEL_LABEL)}.plist")
    found = sorted(path for name in names for path in folder.glob(name))
    return [p for p in found if ".retired" not in p.name and ".disabled" not in p.name]


def _app_bundles(ending: str = "") -> list[Path]:
    folders = (Path.home() / "Applications", SYSTEM / "Applications")
    found = [app for name in APPS for folder in folders for app in folder.glob(name + ending)]
    return [app for app in found if app.is_dir()]


def _programs() -> list[Path]:
    """The programs in ``~/.sanctum`` that an install downloads again. Nothing that a person wrote.

    Only files that the state of the suite names, and folders that hold nothing else. A link is not
    ours. The state goes last, so that a second run finds the rest when the first one stops in the
    middle. On an operator hub and on a satellite another tool put the programs there.
    """
    if not haus_cmd.has_daily_upkeep():
        return []
    root, kept = _sanctum(), haus_cmd.kept_suite_dir()
    names = haus_cmd.suite_files(haus_cmd.load_rust_state())
    ours = [root / "bin" / f for name in names for f in (name, f".{name}.tmp", f".{name}.back")]
    ours += [kept, kept.with_name(f"{kept.name}.new"), root / "dragon/.venv", root / "npm-global"]
    ours.append(haus_cmd.rust_state_path())
    return [path for path in ours if path.exists() and not path.is_symlink()]


def _make_plan(*, purge: bool) -> Plan:
    now = f"{datetime.now(UTC):%Y-%m-%d-%H%M%S}"
    return Plan(
        agents=_launchagents(),
        dragon_server=dragon_cmd._pid_file().is_file() and dragon_cmd._dragon_health() is not None,
        programs=_programs(),
        apps=_app_bundles(),
        ending=f".uninstalled-{now}",
        purged=Path.home() / f".sanctum.purged-{now}" if purge and _sanctum().is_dir() else None,
    )


# ─── What stays, for the user ────────────────────────────────────────


def _left(what: str, *paths: Path, commands: tuple[str, ...] = ()) -> list[Left]:
    """The entry for these paths, with ``rm`` as the command. Nothing when none of them exists."""
    there = [path for path in paths if path.exists()]
    return [Left(what, _size(*there), commands or (f"rm -rf {_typed(*there)}",))] if there else []


def _what_stays(plan: Plan) -> list[Left]:
    """Everything of Sanctum that is still on this Mac after the uninstall.

    The order counts for somebody who runs the commands from the top: ``npm`` needs Node.js, and
    ``brew`` needs Homebrew.
    """
    return [
        *_data(plan),
        *_models(),
        *_yoda(),
        *_access(),
        *_packages(),
        *_services_of_the_system(),
        *_renamed(plan),
    ]


def _data(plan: Plan) -> list[Left]:
    home, root = Path.home(), _sanctum()
    stays: list[Left] = []
    if root.is_dir():
        what = "Your data: logs, memory, secrets and settings"
        size = max(0, _size(root) - _size(*plan.programs))
        stays.append(Left(what, size, (f"rm -rf {_typed(plan.purged or root)}",)))
    stays += _left("Your data from an earlier uninstall", *sorted(home.glob(".sanctum.purged-*")))
    stays += _left("The cache of your backups", home / "Library/Caches/restic")
    stays += _left("The help of the Tab key in your shell", home / ".zfunc/_sanctum")
    claw = home / ".openclaw"
    if {path.name for path in claw.glob("*")} <= {"logs", "state", ".DS_Store"}:
        return stays + _left("Logs of the services", claw)
    # OpenClaw itself uses this folder too.
    ours = [name for name in ("proxyd.log*", "sanctum-*") if any(claw.glob(f"logs/{name}"))]
    command = "rm " + " ".join(f"~/.openclaw/logs/{name}" for name in ours)
    files = [file for name in ours for file in claw.glob(f"logs/{name}")]
    return stays + _left("Logs of the services", *files, commands=(command,))


def _is_our_model(folder: Path, model: model_pins.Model) -> bool:
    """True when the folder holds nothing but files with the names that Sanctum downloads.

    A half download counts. The sizes do not: an older version of Sanctum took the files of its day.
    """
    if folder.is_symlink() or not folder.is_dir():
        return False
    names = {name for file in model.files for name in (file.name, f"{file.name}.part")}
    there = [path for path in folder.glob("*") if path.name != ".DS_Store"]
    return bool(there) and all(path.is_file() and path.name in names for path in there)


def _had_python_dragon() -> bool:
    """True after ``sanctum dragon install --runtime python``: uv, and a model in a shared folder.

    The programs of this Dragon go. Its record stays, so a second run still knows.
    """
    record = dragon_cmd.load_manifest()
    return (_sanctum() / "dragon/.venv").is_dir() or (
        bool(record) and record.get("runtime") != "sanctum-mlx-rust"
    )


def _models() -> list[Left]:
    home, dragon, suite = Path.home(), dragon_cmd.load_manifest(), haus_cmd.load_rust_state()
    used = [state.get(key) for state in (suite, dragon) for key in ("model_dir", "coder_model_dir")]
    stays: list[Left] = []
    for repo, model in model_pins.MODELS.items():
        folder = home / "models/mlx" / repo.split("/")[-1]
        what = f"The model {folder.name}"
        if _is_our_model(folder, model):
            stays += _left(what, folder)
        elif folder.is_dir() and str(folder) in used:
            what += " in ~/models/mlx. Look into the folder: not everything there is from Sanctum"
            stays.append(Left(what, _size(folder.resolve())))
    adapters = {str(state.get("adapter_dir") or "") for state in (suite, dragon)}
    for folder in sorted(Path(path) for path in adapters if path):
        if folder.parent == home / "models/adapters":
            stays += _left(f"The Dragon: {folder.name}", folder)
    if _had_python_dragon():
        cache = Path(os.environ.get("HF_HOME") or home / ".cache/huggingface") / "hub"
        for repo in sorted({*model_pins.MODELS, str(dragon.get("model_id") or "")} - {""}):
            stays += _left(
                f"The model {repo.split('/')[-1]}. Other programs can use this copy too",
                cache / f"models--{repo.replace('/', '--')}",
            )
    return stays


def _yoda_folder() -> Path:
    return Path.home() / f".openclaw-{yoda_cmd.YODA_PROFILE}"


def _yoda() -> list[Left]:
    if not _yoda_folder().is_dir():
        return []  # signal-cli and OpenClaw can be here without Sanctum
    return [
        *_left("Yoda on Signal: chats, memory and settings", _yoda_folder()),
        *_left(
            "The keys of the Signal numbers on this Mac. Without them you connect each number again",
            Path.home() / ".local/share/signal-cli",
        ),
        *_left(
            "OpenClaw. Yoda runs in it, and so can other assistants",
            _brew() / "lib/node_modules/openclaw",
            SYSTEM / "usr/local/lib/node_modules/openclaw",
            commands=("npm uninstall -g openclaw",),
        ),
    ]


def _access() -> list[Left]:
    """What lets this Mac into other places, and what lets another Mac in here."""
    home = Path.home()
    stays: list[Left] = []
    if _mentions(home / ".config/rclone/rclone.conf", f"[{gdrive.RCLONE_REMOTE}]"):
        command = f"rclone config delete {gdrive.RCLONE_REMOTE}"
        stays.append(Left("The sign-in to your Google Drive", None, (command,)))
    key = home / ".ssh/sanctum_automation"
    phrase = f"-s {node._AUTOMATION_KEYCHAIN_SERVICE} -a {node._AUTOMATION_KEYCHAIN_ACCOUNT}"
    stays += _left(
        "The SSH key for your other Macs",
        key,
        commands=(
            f"rm -f {_typed(key, key.with_suffix('.pub'))}",
            f"security delete-generic-password {phrase}",
        ),
    )
    commands: list[str] = []
    if _mentions(home / ".ssh/authorized_keys", " sanctum-automation-"):
        commands.append("sed -i.before '/ sanctum-automation-/d' ~/.ssh/authorized_keys")
    rule = SYSTEM / "etc/sudoers.d/sanctum-automation"
    if rule.is_file():
        commands.append(f"sudo rm {_typed(rule)}")
    if commands:
        stays.append(Left("Your hub can sign in to this Mac over SSH", None, tuple(commands)))
    return stays


def _packages() -> list[Left]:
    """Programs that Sanctum installs. The user can have them from before, or need them too.

    ``restic`` is not here: it comes with the formula, and Homebrew removes what only came along.
    """
    home, brew, local = Path.home(), _brew(), SYSTEM / "usr/local"
    stays: list[Left] = []
    names = ["signal-cli", "node"] if _yoda_folder().is_dir() else []
    if _had_python_dragon():
        names.append("uv")
        stays += _left("What uv downloaded, also for other programs", home / ".cache/uv")
    formulas = [brew / "Cellar" / name for name in names if (brew / "Cellar" / name).is_dir()]
    stays += _left(
        "Packages from Homebrew. Other programs can need them too",
        *formulas,
        commands=("brew uninstall " + " ".join(path.name for path in formulas),),
    )
    casks = [n for n in haus_cmd.SANCTUM_FONT_CASKS if (brew / "Caskroom" / n).is_dir()]
    if casks:
        starts = ("bricolage", "instrumentsans", "ibmplexmono")
        fonts = (home / "Library/Fonts").glob("*")
        size = _size(*(font for font in fonts if font.name.lower().startswith(starts)))
        command = "brew uninstall --cask " + " ".join(casks)
        stays.append(Left(_count(casks, "font"), size, (command,)))
    if (local / "bin/node").is_file() and not (local / "bin/node").is_symlink():
        parts = ("bin/node", "bin/npm", "bin/npx", "include/node", "lib/node_modules/npm")
        paths = [local / part for part in parts if (local / part).exists()]
        what = "Node.js from nodejs.org. Other programs can need it too"
        stays += _left(what, *paths, commands=(f"sudo rm -rf {_typed(*paths)}",))
    if _mentions(home / ".zprofile", "Added by Sanctum installer"):
        what = "Homebrew, with everything in it. The installer of Sanctum put it on this Mac"
        stays += _left(what, brew, commands=(REMOVE_HOMEBREW,))
    return stays


def _services_of_the_system() -> list[Left]:
    """What ``net heal`` and ``service-user`` gave to the system. It needs a password."""
    folder = SYSTEM / "Library/LaunchDaemons"
    known = (heal.HEAL_DAEMON_LABEL, *service_user.WAVE1_LABELS)
    labels = [
        label
        for label in (*known, *map(_old_name, known))
        if (folder / f"{label}.plist").is_file()
    ]
    stays: list[Left] = []
    if labels:
        plists = [folder / f"{label}.plist" for label in labels]
        commands = [f"sudo launchctl bootout system/{label}" for label in labels]
        commands.append(f"sudo rm {_typed(*plists)}")
        if any(label.endswith(".net-heal") for label in labels):
            # Only root can see these files, and the folder can hold other apps of Sanctum.
            files = SYSTEM / "Library/Application Support/sanctum/net-heal."
            commands.append(f"""sudo sh -c 'rm -f "{files}"*'""")
        names = ", ".join(label.removeprefix("haus.sanctum.") for label in labels)
        what = f"Services of the system: {names}. macOS starts them again until you do this"
        stays += _left(what, *plists, commands=tuple(commands))
    with contextlib.suppress(KeyError):  # there is no such user
        user = pwd.getpwnam(service_user.SERVICE_USERNAME)
        if user.pw_shell == "/usr/bin/false":  # the account of a person has a shell
            where = "System Settings > Users & Groups"
            stays.append(Left(f"The macOS user {user.pw_name}. Remove it in {where}"))
    if (_sanctum() / "wifi-mac-stability.mobileconfig").is_file():
        where = "System Settings > General > Device Management"
        stays.append(Left(f"The Wi-Fi profile, if you installed it. Remove it in {where}"))
    return stays


def _renamed(plan: Plan) -> list[Left]:
    """What this uninstall and earlier ones gave another name."""
    apps = [(app, app.with_name(app.name + plan.ending)) for app in plan.apps]
    apps += [(app, app) for app in _app_bundles(".uninstalled-*")]
    stays: list[Left] = []
    for app, new in apps:
        what = f"The app {app.name.split('.uninstalled-')[0]}, renamed"
        stays += _left(what, app, commands=(f"rm -rf {_typed(new)}",))
    return stays + _left(
        "The files of the background jobs, renamed",
        *plan.agents,
        *(Path.home() / "Library/LaunchAgents").glob("*.sanctum.*.uninstalled-*"),
        commands=("rm ~/Library/LaunchAgents/*.sanctum.*.uninstalled-*",),
    )


# ─── The command ─────────────────────────────────────────────────────


def _point(text: str) -> None:
    line = Table.grid(padding=(0, 1))
    line.add_row(" ", "·", text)
    console.print(line)


def _type(command: str, *, indent: int) -> None:
    """A command on its own line, in 1 piece for copy and paste."""
    console.print(f"{' ' * indent}[cyan]{escape(command)}[/]", soft_wrap=True)


def _show(plan: Plan) -> None:
    console.print("[bold]This goes:[/]")
    if plan.agents:
        jobs = [path.stem.removeprefix("haus.sanctum.") for path in plan.agents]
        _point(f"{_count(jobs, 'background job')}: {', '.join(jobs)}")
    if plan.dragon_server:
        _point("The Dragon server that runs in the background")
    _point(
        "The keys that Sanctum saved in your Keychain: OpenRouter, Anthropic, Google, R2, B2, "
        "Tailscale, the local proxy and your router"
    )
    if plan.programs:
        _point(f"The programs in ~/.sanctum ({_human(_size(*plan.programs))})")
    for app in plan.apps:
        _point(f"The app {app.name}")
    if plan.purged:
        _point(f"The folder ~/.sanctum. It is not deleted, and its new name is {_typed(plan.purged)}")
    _point("The program itself: uninstall sanctum-cli, then untap sanctum-haus/sanctum")
    _point("Packages that only Sanctum needed, such as restic. Homebrew removes them itself")

    if stays := _what_stays(plan):
        console.print("\n[bold]This stays.[/] The command below each line removes it:")
    for left in stays:
        size = "" if left.size is None else f" [dim]({_human(left.size)})[/]"
        _point(f"{escape(left.what)}{size}")
        for command in left.commands:
            _type(command, indent=6)

    console.print(
        "\nIf you made backups, they stay too, and so does their key: `sanctum-backup-key` in "
        "your Keychain. Only this key opens them. To save a copy of the key in a file, run this "
        "before you go on:"
    )
    _type("sanctum keys backup ~/Desktop/sanctum-keys.enc", indent=2)
    if hive_pulse.load_state().get("enabled"):
        console.print("\nThe Hive still counts this Mac. To end that, run this before you go on:")
        _type("sanctum hive leave", indent=2)
    console.print()


def _follow(plan: Plan) -> list[str]:
    """Do what the plan says. Returns what did not work, for the user."""
    problems: list[str] = []

    def attempt(change: Callable[[Path], object], path: Path) -> None:
        try:
            change(path)
        except OSError as exc:
            problems.append(f"{_typed(path)}: {exc.strerror or exc}")

    def rename(path: Path) -> Path:
        return path.rename(path.with_name(path.name + plan.ending))

    console.print("Stopping the background jobs…")
    for plist in plan.agents:
        bootout_label(plist.stem)
        attempt(rename, plist)
    if plan.dragon_server:
        dragon_cmd._stop_server_process()
    console.print("Deleting the keys and the programs…")
    if kept := _revoke_keychain_entries():
        names = ", ".join(kept)
        problems.append(f"Your Keychain kept {names}. Delete them in the app Keychain Access")
    for path in plan.programs:
        attempt(shutil.rmtree if path.is_dir() else Path.unlink, path)
    for app in plan.apps:
        attempt(rename, app)
    if plan.purged:
        attempt(lambda path: path.rename(str(plan.purged)), _sanctum())
    console.print("Uninstalling sanctum-cli from Homebrew…")
    _untap_homebrew()
    for folder, command in (
        ("Cellar/sanctum-cli", "brew uninstall sanctum-cli"),
        ("Library/Taps/sanctum-haus/homebrew-sanctum", "brew untap sanctum-haus/sanctum"),
    ):
        if (_brew() / folder).is_dir():
            problems.append(f"Homebrew kept {folder}. Run this: {command}")
    return problems


def uninstall_command(*, purge: bool = False, yes: bool = False, dry_run: bool = False) -> None:
    """Remove sanctum from this machine. Preserve user data by default."""
    if haus_cmd.is_operator_haus() and not dry_run:
        console.print(
            "[red]This Mac is the operator hub of a house, and other tools look after its services. "
            "So `sanctum uninstall` changes nothing here.[/]"
        )
        raise typer.Exit(code=1)
    plan = _make_plan(purge=purge)
    _show(plan)
    if dry_run:
        console.print("[dim]--dry-run: nothing changed.[/]")
        raise typer.Exit(code=0)
    if not yes and not Confirm.ask("Proceed?", default=False):
        console.print("[dim]aborted[/]")
        raise typer.Exit(code=0)

    problems = _follow(plan)
    if problems:
        console.print("\n[bold red]This did not work:[/]")
        for problem in problems:
            _point(escape(problem))
        raise typer.Exit(code=1)
    console.print("\n[bold green]Sanctum is uninstalled.[/] The list above names what stays.")
    console.print("To install it again:")
    _type(TO_INSTALL_AGAIN, indent=2)
    console.print(
        "[cyan]sanctum onboard[/] sets it up again, and [cyan]sanctum haus install[/] brings the "
        "local brain back."
    )
