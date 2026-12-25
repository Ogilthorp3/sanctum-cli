"""``sanctum backup schedule``: the daily backup that runs by itself.

One LaunchAgent starts ``sanctum backup tick`` every hour. A tick ends at once when the backup of
the day is there. So a Mac that was asleep, switched off or without a network catches up at the
next hour, and nothing has to wait or to count its retries.

Nobody looks at a backup that runs at night, so it has to prove itself. Once a week a tick checks
the store and reads some of the user's own files back. Only then does it remove old backups, and only
those that it made itself. Each run leaves its result in ``~/.sanctum/state/daily-backup.json``, where
``sanctum status`` and the self-test read it. A problem that needs the user also shows a message on
the screen, once a day.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import random
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.console import Console

from sanctum_cli import config, recipes, upkeep
from sanctum_cli.backends import b2
from sanctum_cli.commands import backup as backup_cmd
from sanctum_cli.errors import LocalError, SanctumError, UserError

if TYPE_CHECKING:
    from collections.abc import Iterator

console = Console()

LABEL = "haus.sanctum.daily-backup"
DEFAULT_AT = "02:00"
PROOF_EVERY = timedelta(days=7)
# A backup or a proof that is this old is a problem, also when the reason goes away by itself.
TOO_OLD = timedelta(hours=48)
PROOF_TOO_OLD = 3 * PROOF_EVERY
FILES_TO_READ_BACK = 5
BIGGEST_FILE_TO_READ_BACK = 20 * 1024 * 1024
# A folder that macOS protects does not answer until the user has clicked Allow or Don't Allow.
PERMISSION_TIMEOUT_S = 120
# launchd does not start a second run while one hangs. A first backup that needs longer goes on at
# the next hour, because restic keeps what it has sent.
RUN_TIMEOUT_S = 12 * 60 * 60
FIRST_RUN_TIMEOUT_S = 15 * 60
PERMISSION_FIX = (
    "Open System Settings > Privacy & Security > Files & Folders, and allow the folder for "
    "Python. macOS can ask again after an update of Homebrew."
)


@dataclass(slots=True)
class State:
    """What the last runs did. All times are ISO texts with a time zone, empty for never."""

    last_try: str = ""
    last_saved: str = ""
    last_proof: str = ""
    # What went wrong in the last run. Empty when all is well.
    problem: str = ""
    # True when the problem stays until the user does something.
    needs_you: bool = False
    told_on: str = ""
    # The folders of the backups, each with the time of its last one.
    folders: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Schedule:
    recipe: str
    at: str
    keep_all: bool


# ─── Places ─────────────────────────────────────────────────────────


def state_path() -> Path:
    return Path.home() / ".sanctum" / "state" / "daily-backup.json"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_path() -> Path:
    return Path.home() / ".sanctum" / "logs" / "daily-backup.log"


def load_state() -> State:
    state = State()
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    for f in fields(State) if isinstance(data, dict) else ():
        if isinstance(value := data.get(f.name), type(getattr(state, f.name))):
            setattr(state, f.name, value)
    return state


def save_state(state: State) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_suffix(".json.new")
    new.write_text(json.dumps(asdict(state), indent=2) + "\n", encoding="utf-8")
    new.replace(path)


def forget(slots: list[str]) -> None:
    """The settings let go of these stores. What the state says is about the backups in them."""
    with contextlib.suppress(UserError):  # the recipe is gone: the next run says so
        if (on := load_schedule()) and recipes.resolve(on.recipe, config.load().cli).target in slots:
            save_state(State(problem="it did not run since the settings let go of the old store"))


def load_schedule() -> Schedule | None:
    """The schedule that launchd has, read from its own file. None when the daily backup is off."""
    try:
        args = plistlib.loads(plist_path().read_bytes())["ProgramArguments"]
        return Schedule(
            recipe=args[args.index("--recipe") + 1],
            at=args[args.index("--at") + 1],
            keep_all="--keep-all" in args,
        )
    except (OSError, ValueError, KeyError, IndexError, plistlib.InvalidFileException):
        return None


# ─── Time ───────────────────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now().astimezone()


def _hour_minute(at: str) -> tuple[int, int]:
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", at)
    if match is None:
        msg = f"{at!r} is not a time of day"
        raise UserError(msg, fix="write it as hours and minutes, for example --at 02:00")
    return int(match[1]), int(match[2])


def _when(iso: str) -> datetime | None:
    try:
        return datetime.fromisoformat(iso).astimezone()
    except ValueError:
        return None


def is_due(state: State, at: str, now: datetime) -> bool:
    """True when no backup was saved since the last time of day ``at``."""
    hour, minute = _hour_minute(at)
    since = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if since > now:
        since -= timedelta(days=1)
    saved = _when(state.last_saved)
    # A date in the future comes from a wrong clock. It must not stop the backups until then.
    return saved is None or saved < since or saved > now + timedelta(hours=1)


def _proof_is_due(state: State, now: datetime) -> bool:
    proof = _when(state.last_proof)
    return proof is None or proof > now + timedelta(hours=1) or now - proof >= PROOF_EVERY


def age_words(iso: str, now: datetime) -> str:
    then = _when(iso)
    if then is None:
        return "never"
    hours = max(0, int((now - then).total_seconds() // 3600))
    return f"{hours} h ago" if hours < 48 else f"{hours // 24} days ago"


# ─── One run ────────────────────────────────────────────────────────


@contextlib.contextmanager
def _only_one() -> Iterator[bool]:
    """False when another run is busy."""
    lock = state_path().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _refuse_locked_folders(sources: list[Path]) -> None:
    """Stop when macOS does not let this job look into a folder.

    restic would save an empty folder instead, and the last good copy would be removed with the
    old backups one day."""
    for folder in sources:
        if not folder.is_dir():
            continue
        try:
            seen = subprocess.run(
                ["/bin/ls", "-A", str(folder)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=PERMISSION_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            msg = f"macOS waits for your permission to read {folder}"
            raise backup_cmd.NoPermissionError(
                msg, fix=f"Click Allow in the message of macOS. {PERMISSION_FIX}"
            ) from exc
        if seen.returncode != 0:
            msg = f"macOS does not let the backup read {folder}"
            raise backup_cmd.NoPermissionError(msg, fix=PERMISSION_FIX)


def _restic(repo: backup_cmd._Repo, env: dict[str, str], *args: str) -> None:
    cmd = backup_cmd.restic_command(repo, *args)
    done = subprocess.run(cmd, capture_output=True, text=True, check=False, env=env)
    if done.returncode != 0:
        why = backup_cmd.last_words(done.stderr)
        if why == backup_cmd.DAMAGED:
            raise _ProofError(why, fix=backup_cmd.DAMAGED_FIX)
        msg = f"restic {args[0]} failed: {why}"
        raise LocalError(msg)


def _own_tag() -> str:
    """The mark of the backups that this job makes, for this Mac and this user.

    Only backups with it are ever removed. The name of the Mac is not enough for that: a move to a
    new Mac copies it, and 2 Macs with 1 store can have the same name."""
    ask = ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]
    done = subprocess.run(ask, capture_output=True, text=True, timeout=30, check=False)
    mac = re.search(r'"IOPlatformUUID" = "([^"]+)"', done.stdout)
    if mac is None:
        msg = "macOS does not say which Mac this is"
        raise LocalError(msg)
    return "scheduled:" + hashlib.sha256(f"{mac[1]} {os.getuid()}".encode()).hexdigest()[:12]


def _own_snapshots(recipe: str) -> list[str]:
    """The options that select the backups that this job made with this recipe."""
    return ["--tag", f"{_own_tag()},{backup_cmd.recipe_tag(recipe)}"]


def _some_saved_files(repo: backup_cmd._Repo, env: dict[str, str], recipe: str) -> list[dict[str, Any]]:
    """Some files of the newest backup, chosen by chance.

    A backup can hold a million files, so only the chosen ones stay in memory."""
    chance, seen = random.SystemRandom(), 0
    chosen: list[dict[str, Any]] = []
    with subprocess.Popen(
        backup_cmd.restic_command(repo, "ls", "latest", "--json", *_own_snapshots(recipe)),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=env,
    ) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            node = json.loads(line)
            if node.get("type") != "file" or not 0 < node.get("size", 0) <= BIGGEST_FILE_TO_READ_BACK:
                continue
            seen += 1
            if len(chosen) < FILES_TO_READ_BACK * 10:
                chosen.append(node)
            elif (place := chance.randrange(seen)) < len(chosen):
                chosen[place] = node
    if proc.returncode != 0:
        msg = "the store does not list the files of the newest backup"
        raise LocalError(msg)
    chance.shuffle(chosen)
    return chosen


def _sha256_from_store(
    repo: backup_cmd._Repo, env: dict[str, str], recipe: str, path: str
) -> tuple[str, int]:
    """The checksum and the size of a file as the store gives it back. Nothing is written to disk."""
    digest, size = hashlib.sha256(), 0
    with subprocess.Popen(
        backup_cmd.restic_command(repo, "dump", "latest", path, *_own_snapshots(recipe)),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    ) as proc:
        assert proc.stdout is not None
        while chunk := proc.stdout.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    if proc.returncode != 0:
        msg = f"the store does not give {path} back"
        raise LocalError(msg)
    return digest.hexdigest(), size


def _same_as_saved(node: dict[str, Any]) -> bool:
    """True when the file on this Mac did not change since the backup."""
    try:
        now = Path(node["path"]).stat()
        saved = datetime.fromisoformat(node["mtime"])
    except (OSError, ValueError, KeyError):
        return False
    return now.st_size == node["size"] and int(now.st_mtime) == int(saved.timestamp())


def _checksum_here(node: dict[str, Any]) -> str | None:
    """The checksum of the file on this Mac. None when it changed since the backup, or is gone."""
    try:
        checksum = hashlib.sha256(Path(node["path"]).read_bytes()).hexdigest()
    except OSError:
        return None
    return checksum if _same_as_saved(node) else None


def read_back(repo: backup_cmd._Repo, env: dict[str, str], recipe: str) -> int:
    """Read files of the user back from the store and compare them. Returns how many.

    A file that did not change since the backup must come back with the same bytes. A file that
    changed in the meantime must at least come back with the size that was saved."""
    chosen = _some_saved_files(repo, env, recipe)
    if not chosen:
        msg = "the newest backup holds no files"
        raise _ProofError(msg)
    chosen.sort(key=_same_as_saved, reverse=True)
    for node in chosen[:FILES_TO_READ_BACK]:
        checksum, size = _sha256_from_store(repo, env, recipe, node["path"])
        here = _checksum_here(node)
        if size != node["size"] or (here is not None and here != checksum):
            msg = f"{node['path']} comes back from the store with other content"
            raise _ProofError(msg, fix=backup_cmd.DAMAGED_FIX)
    return min(len(chosen), FILES_TO_READ_BACK)


def _keep_words(keep: config.CloudBackupRetention) -> str:
    return (
        f"{keep.keep_daily} daily, {keep.keep_weekly} weekly and {keep.keep_monthly} monthly backups"
    )


def _retention(cfg: config.Config) -> config.CloudBackupRetention:
    """How many backups stay: the numbers of the settings."""
    backup = cfg.cli.cloud_backup
    return backup.retention if backup else config.CloudBackupRetention()


def _prove_and_tidy(
    repo: backup_cmd._Repo,
    env: dict[str, str],
    recipe: str,
    keep: config.CloudBackupRetention | None,
) -> str:
    """Check the store, read files back, and only then remove old backups. ``None`` keeps them all."""
    _restic(repo, env, "check")
    count = read_back(repo, env, recipe)
    words = f"files of yours that came back from the store and are right: {count}"
    if keep is None:
        return words
    rules = [f"--{rule.replace('_', '-')}={number}" for rule, number in keep.model_dump().items()]
    # Backups with other folders are another group. So a disk that is away for some weeks does not
    # lose the backups that have it.
    _restic(repo, env, "forget", *_own_snapshots(recipe), "--group-by", "paths", *rules, "--prune")
    return f"{words}. The store keeps {_keep_words(keep)}"


def _say(text: str) -> None:
    console.print(f"{_now():%Y-%m-%d %H:%M} {text}", markup=False, highlight=False, soft_wrap=True)


def tick(*, recipe: str, at: str, keep_all: bool = False) -> bool:
    """Make the backup of the day when it is due. Returns False when something is wrong."""
    try:
        return _tick(recipe=recipe, at=at, keep_all=keep_all)
    except Exception as exc:
        # It cannot read or write its own files, so it cannot remember either that it told so.
        if _now().hour % 4 == 0:
            upkeep.show_on_screen(f"The daily backup cannot work: {exc}", "Sanctum backup")
        raise


def _tick(*, recipe: str, at: str, keep_all: bool) -> bool:
    now = _now()
    if not is_due(load_state(), at, now):
        return True
    with _only_one() as mine:
        if not mine:
            return True
        state = load_state()  # the other run can have saved a backup in the meantime
        if not is_due(state, at, now):
            return True
        state.last_try = now.isoformat()
        save_state(state)
        with contextlib.suppress(OSError):
            upkeep.cut_if_large(log_path())  # 1 line for each file that it cannot read
            _hide_old_passwords(log_path())
        _say(f"the daily backup starts (recipe {recipe})")
        state.problem, state.needs_you = "", False
        try:
            _keep_awake()
            with _time_limit():
                _run(state, recipe=recipe, keep_all=keep_all)
        except (backup_cmd.NoPermissionError, _ProofError) as exc:
            state.problem, state.needs_you = exc.words, True
        except backup_cmd.IncompleteBackupError as exc:
            state.problem, state.needs_you = exc.words, exc.needs_you
        except SanctumError as exc:
            state.problem = exc.words
        except Exception as exc:  # a run that dies without a word would look healthy for 2 days
            # The error of a program that did not end names its command, with the store in it.
            print(config.redact_password(traceback.format_exc()), file=sys.stderr)
            state.problem = config.redact_password(f"{type(exc).__name__}: {exc}")
        _tell_once_a_day(state)
        save_state(state)
    _say(state.problem or "the daily backup is saved")
    return not state.problem


def _hide_old_passwords(log: Path) -> None:
    """Up to 1.0.25, this job wrote the address of the store into the log as it is."""
    text = log.read_text(encoding="utf-8", errors="surrogateescape")
    if (hidden := config.redact_password(text)) != text:
        log.write_text(hidden, encoding="utf-8", errors="surrogateescape")


class _ProofError(LocalError):
    """The store gave an answer that is wrong."""


@contextlib.contextmanager
def _time_limit() -> Iterator[None]:
    def stop(*_: object) -> None:
        msg = f"the run took longer than {RUN_TIMEOUT_S // 3600} hours and was stopped"
        raise LocalError(msg, fix="It goes on at the next hour.")

    before = signal.signal(signal.SIGALRM, stop)
    signal.alarm(RUN_TIMEOUT_S)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


def _keep_awake() -> None:
    """No idle sleep on mains power until this process ends."""
    with contextlib.suppress(OSError):
        subprocess.Popen(
            ["/usr/bin/caffeinate", "-s", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _run(state: State, *, recipe: str, keep_all: bool) -> None:
    cfg = config.load()
    chosen = recipes.resolve(recipe, cfg.cli)
    sources = recipes.expand_sources(chosen)
    _refuse_locked_folders(sources)
    incomplete: backup_cmd.IncompleteBackupError | None = None
    try:
        backup_cmd._backup_recipe(recipe, dry_run=False, tags=(_own_tag(),))
    except backup_cmd.IncompleteBackupError as exc:
        incomplete = exc  # the rest is in the store
    state.last_saved = _now().isoformat()
    state.folders.update({str(p): state.last_saved for p in sources if p.is_dir()})
    save_state(state)
    if _proof_is_due(state, _now()):
        repo = backup_cmd._resolve_recipe_target(cfg, chosen)
        # While the newest backup misses files, the older ones are the only copies of them.
        keep = None if keep_all or incomplete else _retention(cfg)
        try:
            _say(_prove_and_tidy(repo, backup_cmd._restic_env(cfg, repo), recipe, keep))
        except _ProofError as exc:
            msg = f"the backup is saved, but the weekly check failed: {exc.message}"
            raise _ProofError(msg, fix=exc.fix) from exc
        except LocalError as exc:  # no network, for example
            msg = f"the backup is saved, but the weekly check did not end: {exc.message}"
            raise LocalError(msg, fix="It runs again with the next backup.") from exc
        state.last_proof = _now().isoformat()
    if incomplete := incomplete or _folder_is_away(state, chosen):
        raise incomplete


def _folder_is_away(
    state: State, recipe: config.Recipe
) -> backup_cmd.IncompleteBackupError | None:
    """A folder that earlier backups have, and this one does not. The usual case is a disk."""
    wanted = {str(Path(source).expanduser()) for source in recipe.sources}
    away = [f for f, saved in state.folders.items() if f in wanted and saved != state.last_saved]
    if not away:
        return None
    since = _when(state.folders[away[0]])
    days = (_now().date() - since.date()).days if since else 0
    msg = (
        f"the backup is saved without {away[0]}, because this folder is not there. "
        f"Its last backup is {age_words(state.folders[away[0]], _now())}"
    )
    fix = "Connect its disk, or go on without it: sanctum backup schedule --on"
    return backup_cmd.IncompleteBackupError(msg, fix=fix, needs_you=days > 0 and days % 7 == 0)


def _too_old(state: State, now: datetime) -> bool:
    saved, proof = _when(state.last_saved), _when(state.last_proof)
    if saved is None or now - saved > TOO_OLD:
        return True
    # Without a proof and without a problem, the first run is still busy.
    return now - proof > PROOF_TOO_OLD if proof else bool(state.problem)


def _tell_once_a_day(state: State) -> None:
    """A problem that can go away by itself is told only when it stays for too long."""
    now = _now()
    if not state.problem or state.told_on == f"{now:%Y-%m-%d}":
        return
    if not state.needs_you and not _too_old(state, now):
        return
    upkeep.show_on_screen(state.problem, "Sanctum backup")
    state.told_on = f"{now:%Y-%m-%d}"


# ─── What the other commands ask ────────────────────────────────────


def health() -> tuple[bool, str] | None:
    """Is the daily backup well, and 1 line about it. None when it is off."""
    schedule = load_schedule()
    if schedule is None:
        return None
    state, now = load_state(), _now()
    saved = _when(state.last_saved)
    if saved is None:
        if state.problem:
            return False, f"the daily backup has not worked yet: {state.problem}"
        if time.time() - plist_path().stat().st_mtime > TOO_OLD.total_seconds():
            return False, f"the daily backup is on, but it never ran. Look at {log_path()}"
        return True, "the first daily backup did not end yet"
    line = f"last backup {age_words(state.last_saved, now)}"
    if state.last_proof:
        line += f", files read back {age_words(state.last_proof, now)}"
    if _too_old(state, now):
        return False, f"{line}. {state.problem or f'Look at {log_path()}'}"
    if state.problem:
        return not state.needs_you, f"{line}. The last run: {state.problem}"
    return True, line


# ─── On, off and show ───────────────────────────────────────────────


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def _unload() -> None:
    """Take the job out of launchd and wait until it is gone. A new one cannot load before that."""
    target = f"gui/{os.getuid()}/{LABEL}"
    _launchctl("bootout", target)
    for _ in range(50):
        if _launchctl("print", target).returncode != 0:
            return
        time.sleep(0.2)


def _program() -> str:
    """The stable address of ``sanctum``. An update of Homebrew replaces what is behind it."""
    found = shutil.which("sanctum") or "/opt/homebrew/bin/sanctum"
    if not Path(found).is_file():
        msg = "the program `sanctum` is not on your PATH"
        raise UserError(msg, fix="install it with Homebrew: brew install sanctum-haus/sanctum/sanctum-cli")
    return found


def _job(schedule: Schedule) -> dict[str, Any]:
    env = {
        "HOME": str(Path.home()),
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    if instance := os.environ.get("SANCTUM_INSTANCE_FILE"):
        env["SANCTUM_INSTANCE_FILE"] = instance
    args = [_program(), "backup", "tick", "--recipe", schedule.recipe, "--at", schedule.at]
    return {
        "Label": LABEL,
        "ProgramArguments": [*args, "--keep-all"] if schedule.keep_all else args,
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "StartCalendarInterval": {"Minute": _hour_minute(schedule.at)[1]},
        "ProcessType": "Background",
        "LowPriorityBackgroundIO": True,
        "StandardOutPath": str(log_path()),
        "StandardErrorPath": str(log_path()),
    }


def on_command(recipe: str) -> str:
    return f"sanctum backup schedule --on --recipe {recipe}"


def _planned(
    cfg: config.Config, recipe: str | None, at: str | None, keep_all: bool | None
) -> Schedule:
    """What the user asks for now, else what is on, else the settings."""
    before = load_schedule()
    if before and recipe and recipe != before.recipe:
        msg = f"the daily backup is on for the recipe {before.recipe}, and a Mac has only one"
        raise UserError(msg, fix=f"sanctum backup schedule --off, then: {on_command(recipe)}")
    if before is None:
        before = Schedule(recipes.default_name(cfg.cli), DEFAULT_AT, keep_all=False)
    return Schedule(
        recipe=recipe or before.recipe,
        at=at or before.at,
        keep_all=before.keep_all if keep_all is None else keep_all,
    )


def switch_on(
    *, recipe: str | None = None, at: str | None = None, keep_all: bool | None = None
) -> None:
    """Install the daily job, run it once while the user is there, and show what came out."""
    from sanctum_cli.commands import haus_cmd

    if haus_cmd.is_operator_haus():
        msg = "this Mac already has a backup job of its own"
        raise UserError(msg)
    cfg = config.load()
    schedule = _planned(cfg, recipe, at, keep_all)
    _hour_minute(schedule.at)
    chosen = recipes.resolve(schedule.recipe, cfg.cli)
    backup_cmd._resolve_recipe_target(cfg, chosen)
    sources = recipes.expand_sources(chosen)
    if not sources:
        msg = f"recipe {schedule.recipe!r} names no folder that exists on this Mac"
        raise UserError(msg, fix="sanctum backup recipes")
    if not shutil.which("restic"):
        msg = "restic is not installed"
        raise LocalError(msg, fix="brew install restic")
    if old := b2.old_restic():  # the backup itself works with most of them
        console.print(old.words, style="yellow", markup=False)
    job = _job(schedule)

    started = _now()
    save_state(State(last_proof=""))  # the first run does everything, also the weekly check
    log_path().parent.mkdir(parents=True, exist_ok=True)
    plist = plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    _unload()
    plist.write_bytes(plistlib.dumps(job))
    loaded = _launchctl("bootstrap", f"gui/{os.getuid()}", str(plist))
    if loaded.returncode != 0:
        plist.unlink(missing_ok=True)
        msg = f"launchd refused the daily job: {backup_cmd.last_words(loaded.stderr)}"
        raise LocalError(msg, fix="log out and in again, then try once more")

    console.print(
        f"[green]✓[/] The daily backup is on: every day at {schedule.at}, or as soon as this Mac is "
        f"awake again. {_stays(schedule, cfg)}"
    )
    saves = ", ".join(str(p).replace(str(Path.home()), "~", 1) for p in sources)
    console.print(f"  Recipe {schedule.recipe}, it saves: {saves}", markup=False, highlight=False)
    console.print(
        "  It runs for the first time now. macOS can ask if it may read your Documents and "
        "Desktop. Click [bold]Allow[/], or the backup cannot see them."
    )
    with console.status("The first daily backup runs…"):
        state = _wait_for_first_run(started)
    if state is None:
        console.print("  It still runs. See how it went with: [cyan]sanctum backup schedule[/]")
    elif state.problem and (state.needs_you or not state.last_saved):
        msg = f"the daily backup is on, but its first run failed: {state.problem}"
        again = "" if state.last_saved else "It tries again every hour. "
        raise LocalError(msg, fix=f"{again}See: sanctum backup schedule")
    elif state.problem:
        console.print(f"  The first run is done: {state.problem}", style="yellow", markup=False)
    else:
        console.print("  [green]✓[/] The first run is saved, and files of yours came back the same.")


def _wait_for_first_run(started: datetime) -> State | None:
    """The result of the run that began after ``started``. None when it takes too long."""
    deadline = time.monotonic() + FIRST_RUN_TIMEOUT_S
    while time.monotonic() < deadline:
        state = load_state()
        tried = _when(state.last_try)
        if tried is not None and tried >= started and (state.problem or state.last_proof):
            return state
        time.sleep(1)
    return None


def _stays(schedule: Schedule, cfg: config.Config) -> str:
    """What the store keeps, for the user."""
    if schedule.keep_all:
        return "Every backup stays in the store."
    return (
        f"The store keeps {_keep_words(_retention(cfg))}, and all that you make yourself. While files "
        "are missing from the newest backup, no old one goes away."
    )


def switch_off() -> None:
    was_on = plist_path().exists()
    _unload()
    plist_path().unlink(missing_ok=True)
    if was_on:
        console.print("[green]✓[/] The daily backup is off. Your backups stay in the store.")
    else:
        console.print("The daily backup was not on.")


def show(*, json_output: bool = False) -> bool:
    """Print the schedule and the last result. Returns False when something is wrong."""
    schedule, state = load_schedule(), load_state()
    verdict = health()
    if json_output:
        print(json.dumps(as_dict(), indent=2))
        return verdict is None or verdict[0]
    if schedule is None or verdict is None:
        console.print("The daily backup is off. Switch it on: [cyan]sanctum backup schedule --on[/]")
        return True
    good, line = verdict
    console.print(f"The daily backup is on: recipe {schedule.recipe}, every day at {schedule.at}.")
    console.print(_stays(schedule, config.load()))
    console.print(f"[{'green' if good else 'red'}]{'✓' if good else '✗'}[/] ", end="")
    console.print(line, markup=False, highlight=False)
    if state.last_try:
        console.print(f"[dim]log: {log_path()}[/]")
    return good


def as_dict() -> dict[str, Any]:
    """The schedule and the last result, for ``--json``."""
    schedule, verdict = load_schedule(), health()
    if schedule is None or verdict is None:
        return {"on": False}
    return {"on": True, "ok": verdict[0], "detail": verdict[1], **asdict(schedule), **asdict(load_state())}
