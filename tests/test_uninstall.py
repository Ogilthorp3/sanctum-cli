"""The uninstall removes the programs, keeps the data, and names what stays."""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

from sanctum_cli import model_pins, service_user
from sanctum_cli.cli import app
from sanctum_cli.commands import council, haus_cmd, keys_backup, tailnet, uninstall, yoda
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.hive import tb5_autodock
from sanctum_cli.net import heal, link

if TYPE_CHECKING:
    from collections.abc import Iterator

runner = CliRunner()
PACKAGE = Path(uninstall.__file__).parents[1]
MODEL = model_pins.Model(
    "org/small",
    "rev",
    (model_pins.File("config.json", 2, ""), model_pins.File("model.safetensors", 3_000_000, "")),
)

# What Sanctum downloaded into ~/.sanctum. It goes.
PROGRAMS = {
    ".sanctum/bin/proxyd": "new proxyd",
    ".sanctum/bin/sanctum-mlx": "new brain",
    ".sanctum/bin/.proxyd.tmp": "half a proxyd",
    ".sanctum/state/rust-suite.json": "",  # written by the fixture
    ".sanctum/state/suite-before/proxyd": "old proxyd",
    ".sanctum/state/suite-before/rust-suite.json": "{}",
    ".sanctum/state/suite-before.new/proxyd": "half a copy",
    ".sanctum/dragon/.venv/bin/python": "python",
    ".sanctum/npm-global/lib/node_modules/openclaw/index.js": "openclaw",
}
# What Sanctum or the user wrote in ~/.sanctum. It stays until the user removes it.
DATA = {
    ".sanctum/bin/my-own-script": "echo mine",
    ".sanctum/dragon/manifest.json": '{"model_id": "org/python-dragon"}',
    ".sanctum/logs/proxyd.log": "a log",
    ".sanctum/memory/facts/cat.md": "the cat is called Mia",
    ".sanctum/secrets/token": "secret",
    ".sanctum/state/hive-pulse.json": '{"enabled": true}',
    ".sanctum/wifi-mac-stability.mobileconfig": "profile",
}
# What Sanctum left in other places of the home folder.
AROUND = {
    ".sanctum.purged-2026-01-01-101010/memory/dog.md": "the dog is called Rex",
    ".cache/huggingface/hub/models--org--python-dragon/blobs/1": "weights",
    ".cache/uv/wheels/mlx": "wheel",
    ".local/share/signal-cli/data/accounts.json": "signal keys",
    ".openclaw-sanctum-yoda/workspace-yoda/SOUL.md": "I am Yoda",
    ".openclaw/logs/proxyd.log.2026-12-01": "a log",
    ".openclaw/logs/sanctum-backup.log": "a log",
    ".ssh/sanctum_automation": "private key",
    ".ssh/sanctum_automation.pub": "public key",
    ".zfunc/_sanctum": "completion",
    "Library/Caches/restic/1": "cache",
    "Library/Fonts/BricolageGrotesque[opsz].ttf": "font",
    "models/adapters/dragon-3/adapters.safetensors": "training",
    "models/mlx/small/config.json": "{}",
    "models/mlx/small/model.safetensors": "x" * 3_000_000,
}
RENAMED = {
    "Applications/Sanctum Setup.app/Contents/Info.plist": "app",
    "Library/LaunchAgents/com.sanctum.wifi-stability.plist": "job from before 0.15.5",
    "Library/LaunchAgents/haus.sanctum.heartbeat.plist": "job",
    "Library/LaunchAgents/haus.sanctum.proxyd.plist": "job",
}
# What belongs to the user, next to it. Nothing may touch it.
MINE = {
    ".openclaw/logs/gateway.log": "my own OpenClaw",
    ".openclaw/openclaw.json": "my own OpenClaw",
    ".ssh/id_ed25519": "my own key",
    "Applications/Other.app/Contents/Info.plist": "my own app",
    "Library/Fonts/Mine.ttf": "my own font",
    "Library/LaunchAgents/com.example.mine.plist": "my own job",
    "Library/LaunchAgents/com.sanctum.other.plist": "a job of another Sanctum",
    "models/mlx/mine/model.safetensors": "my own model",
}
SHARED = {
    ".config/rclone/rclone.conf": "[work]\ntype = s3\n\n[gdrive-sanctum]\ntype = drive\n",
    ".ssh/authorized_keys": "ssh-ed25519 AAAA me@home\n"
    "ssh-ed25519 BBBB sanctum-automation-hub-2026-12-01\n",
}
BREW = "opt/homebrew"
SYSTEM = {
    f"{BREW}/Cellar/node/1/bin/node": "node",
    f"{BREW}/Cellar/sanctum-cli/1/bin/sanctum": "this program",
    f"{BREW}/Cellar/signal-cli/1/bin/signal-cli": "signal-cli",
    f"{BREW}/Cellar/uv/1/bin/uv": "uv",
    f"{BREW}/Caskroom/font-bricolage-grotesque/1/x": "cask",
    f"{BREW}/Library/Taps/sanctum-haus/homebrew-sanctum/Formula/sanctum-cli.rb": "formula",
    f"{BREW}/lib/node_modules/openclaw/index.js": "openclaw",
    "Library/Application Support/sanctum/net-heal.sh": "heal",
    "Library/Application Support/sanctum/net-heal.attempts": "1",
    "Library/LaunchDaemons/com.sanctum.net-heal.plist": "service from before 0.15.5",
    "Library/LaunchDaemons/haus.sanctum.proxyd.plist": "service",
    "etc/sudoers.d/sanctum-automation": "rule",
    "usr/local/bin/node": "node",
    "usr/local/lib/node_modules/npm/npm.js": "npm",
}
SYSTEM_MINE = {
    f"{BREW}/Cellar/git/1/bin/git": "my own git",
    "Library/Application Support/sanctum/Hands/app": "another app of Sanctum",
    "Library/LaunchDaemons/com.example.plist": "my own service",
    "etc/sudoers.d/mine": "my own rule",
    "usr/local/bin/mine": "my own program",
}

# The programs that the uninstall and its printed commands start. Each one notes the call and does
# to the files of this fake Mac what the real one does.
TOOLS = {
    "launchctl": "",
    "sudo": 'exec "$@"',
    "brew": """
case "$1" in
  list) [ -d "$BREW/Cellar/sanctum-cli" ];;
  uninstall)
    [ "$2" = --cask ] && rm -f "$HOME"/Library/Fonts/Bricolage*
    [ -f "$ROOT/brew-refuses" ] && exit 1
    ls -A "$HOME/.sanctum/state" >> "$ROOT/state-at-the-end" 2>/dev/null
    for name in "$@"; do rm -rf "$BREW/Cellar/${name##*/}" "$BREW/Caskroom/${name##*/}"; done;;
  untap) rm -rf "$BREW/Library/Taps/sanctum-haus/homebrew-sanctum";;
esac""",
    "npm": '[ "$*" = "uninstall -g openclaw" ] && rm -rf "$BREW/lib/node_modules/openclaw"',
    "rclone": """
[ "$*" = "config delete gdrive-sanctum" ] || exit 1
sed -i.old '/gdrive-sanctum/,$d' "$HOME/.config/rclone/rclone.conf"
rm "$HOME/.config/rclone/rclone.conf.old" """,
    "security": """
verb=$1
while [ $# -gt 1 ]; do
  case "$1" in -a) account=$2;; -s) service=$2;; esac
  shift
done
entry="$ROOT/keychain/$service@$account"
[ -f "$entry" ] || exit 44
[ "$verb" = find-generic-password ] && exit 0
[ -f "$ROOT/keychain-is-locked" ] && exit 36
rm "$entry" """,
}


class Mac:
    """A Mac with a full Sanctum, and with files of the user next to it."""

    def __init__(self, root: Path) -> None:
        self.root, self.home, self.system = root, Path.home(), root / "system"
        self.brew = self.system / BREW
        self.model = self.home / "models/mlx/small"
        for name, text in {**PROGRAMS, **DATA, **AROUND, **RENAMED, **MINE, **SHARED}.items():
            self.write(self.home / name, text)
        for name, text in {**SYSTEM, **SYSTEM_MINE}.items():
            self.write(self.system / name, text)
        haus_cmd.save_rust_state(
            {
                "binaries": ["proxyd", "sanctum-mlx"],
                "adapter_dir": str(self.home / "models/adapters/dragon-3"),
                "model_dir": str(self.model),
            }
        )
        for service, account in uninstall.KEYCHAIN_SERVICES:
            self.write(root / f"keychain/{service}@{account}", "")
        for name in ("sanctum-automation-ssh@sanctum-automation", "sanctum-backup-key@sanctum-backup"):
            self.write(root / "keychain" / name, "")

    @staticmethod
    def write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def files(self) -> dict[str, str]:
        """Every file of the home folder and of the system, with what is in it."""
        return {
            str(path.relative_to(self.root)): path.read_text(encoding="utf-8")
            for top in (self.home, self.system)
            for path in top.rglob("*")
            if path.is_file()
        }

    def calls(self) -> list[str]:
        log = self.root / "calls"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def keychain(self) -> set[str]:
        return {path.name for path in (self.root / "keychain").iterdir()}

    def uninstall(self, *options: str, answer: str = "") -> str:
        result = runner.invoke(app, ["uninstall", *options], input=answer)
        self.exit_code = result.exit_code
        assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
        return result.output


def home(files: dict[str, str]) -> dict[str, str]:
    return {f"home/{name}": text for name, text in files.items()}


def system(files: dict[str, str]) -> dict[str, str]:
    return {f"system/{name}": text for name, text in files.items()}


def the_list(output: str) -> str:
    """What goes and what stays, without the time in the new names and without line ends."""
    listed = output.split("--dry-run")[0].split("Stopping the background jobs")[0]
    return " ".join(re.sub(r"\d{4}-\d\d-\d\d-\d{6}", "TIME", listed).split())


def commands(output: str) -> list[str]:
    return re.findall(r"^ {6}(\S.*)$", output, re.MULTILINE)


def nobody(name: str) -> pwd.struct_passwd:
    raise KeyError(name)


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mac:
    monkeypatch.setattr(uninstall, "SYSTEM", tmp_path / "system")
    monkeypatch.setattr(model_pins, "MODELS", {MODEL.repo: MODEL})
    monkeypatch.setattr(pwd, "getpwnam", nobody)
    monkeypatch.delenv("HF_HOME", raising=False)
    state = Mac(tmp_path)
    monkeypatch.setenv("ROOT", str(tmp_path))
    monkeypatch.setenv("BREW", str(state.brew))
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, script in TOOLS.items():
        text = f'#!/bin/sh\necho "{name} $*" >> "$ROOT/calls"\n{script}\n'
        (tools / name).write_text(text, encoding="utf-8")
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    return state


def run_as_typed(mac: Mac, command: str) -> None:
    """Run a printed command in the shell of a new Terminal window. ``~`` is the fake home."""
    assert mac.home.is_relative_to(mac.root)
    for path in re.findall(r"(?:^|[\s\"'])(/\w[^\s\"']*)", command):
        assert path.startswith(str(mac.root)), f"{command} leaves the test folder"
    env = {**os.environ, "HOME": str(mac.home)}
    done = subprocess.run(
        ["/bin/zsh", "-f", "-c", command], env=env, capture_output=True, text=True, check=False
    )
    assert (done.returncode, done.stderr) == (0, ""), command


@pytest.mark.parametrize("options", [[], ["--purge"]])
def test_the_dry_run_shows_the_list_of_the_real_run_and_changes_nothing(
    mac: Mac, options: list[str]
) -> None:
    before = mac.files()
    dry = mac.uninstall("--dry-run", *options)
    assert (mac.exit_code, mac.files(), mac.calls()) == (0, before, [])
    assert "Proceed?" not in dry
    assert "nothing changed" in dry

    real = mac.uninstall("--yes", *options)
    assert mac.exit_code == 0, real
    assert mac.files() != before
    assert the_list(real) == the_list(dry)


def test_a_no_changes_nothing(mac: Mac) -> None:
    before = mac.files()
    output = mac.uninstall(answer="n\n")
    assert (mac.exit_code, mac.files(), mac.calls()) == (0, before, [])
    assert output.index("This stays.") < output.index("Proceed?")


@pytest.mark.parametrize("purge", [False, True])
def test_the_programs_go_and_everything_else_stays(mac: Mac, purge: bool) -> None:
    before = mac.files()
    output = mac.uninstall("--yes", *(["--purge"] if purge else []))
    assert mac.exit_code == 0, output
    assert "Sanctum is uninstalled." in output
    assert " ".join(output.split()).endswith(
        "sanctum onboard sets it up again, and sanctum haus install brings the local brain back."
    )

    after = {re.sub(r"-\d{4}-\d\d-\d\d-\d{6}", "-TIME", k): v for k, v in mac.files().items()}
    gone = {*home(PROGRAMS), *(name for name in system(SYSTEM) if "sanctum-cli" in name)}
    expected = {}
    for name, text in before.items():
        new = name
        if name in home(RENAMED):
            new = re.sub(r"(\.app|\.plist)(?=/|$)", r"\1.uninstalled-TIME", name, count=1)
        elif purge and name.startswith("home/.sanctum/"):
            new = name.replace("/.sanctum/", "/.sanctum.purged-TIME/")
        if name not in gone:
            expected[new.replace("purged-2026-01-01-101010", "purged-TIME")] = text
    assert after == expected
    assert mac.keychain() == {
        "sanctum-automation-ssh@sanctum-automation",
        "sanctum-backup-key@sanctum-backup",
    }


@pytest.mark.parametrize("purge", [False, True])
def test_the_printed_commands_remove_the_rest_and_nothing_of_the_user(mac: Mac, purge: bool) -> None:
    output = mac.uninstall("--yes", *(["--purge"] if purge else []))
    for command in commands(output):
        run_as_typed(mac, command)
    assert mac.files() == {
        **home(MINE),
        **system(SYSTEM_MINE),
        "home/.config/rclone/rclone.conf": "[work]\ntype = s3\n\n",
        "home/.ssh/authorized_keys": "ssh-ed25519 AAAA me@home\n",
        "home/.ssh/authorized_keys.before": SHARED[".ssh/authorized_keys"],
    }
    assert mac.keychain() == {"sanctum-backup-key@sanctum-backup"}


def test_everything_that_stays_has_a_name_a_size_and_a_command(mac: Mac) -> None:
    output = mac.uninstall("--dry-run")
    listed = the_list(output)
    for text in (
        "Your data: logs, memory, secrets and settings (under 1 MB) rm -rf ~/.sanctum ",
        "The model small (3 MB) rm -rf ~/models/mlx/small ",
        "The Dragon: dragon-3 (under 1 MB) rm -rf ~/models/adapters/dragon-3 ",
        "models--org--python-dragon ",
        "The sign-in to your Google Drive rclone config delete gdrive-sanctum ",
        "Yoda on Signal: chats, memory and settings (under 1 MB) rm -rf ~/.openclaw-sanctum-yoda ",
        "1 font (under 1 MB) brew uninstall --cask font-bricolage-grotesque ",
        "The Wi-Fi profile, if you installed it. Remove it in System Settings",
        "sanctum-backup-key` in your Keychain. Only this key opens them.",
        "sanctum keys backup ~/Desktop/sanctum-keys.enc",
        "sanctum hive leave",
    ):
        assert text in listed, f"{text!r} is not in {output}"
    assert "3 background jobs: com.sanctum.wifi-stability, heartbeat, proxyd" in listed
    # The key that opens the backups has no command that deletes it.
    assert not [command for command in commands(output) if "sanctum-backup" in command]


def test_the_command_of_homebrew_is_only_there_when_our_installer_brought_it(mac: Mac) -> None:
    assert uninstall.REMOVE_HOMEBREW not in commands(mac.uninstall("--dry-run"))
    mac.write(mac.home / ".zprofile", "\n# Added by Sanctum installer (Homebrew)\n")
    listed = commands(mac.uninstall("--dry-run"))
    assert uninstall.REMOVE_HOMEBREW in listed
    # The commands above it still need Homebrew.
    assert not [c for c in listed[listed.index(uninstall.REMOVE_HOMEBREW) :] if c.startswith("brew")]


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "under 1 MB"),
        (999_999, "under 1 MB"),
        (350_000_000, "350 MB"),
        (19_840_000_000, "19.8 GB"),
    ],
)
def test_sizes_are_for_people(size: int, text: str) -> None:
    assert uninstall._human(size) == text


@pytest.mark.parametrize("in_use", [True, False])
@pytest.mark.parametrize(
    ("change", "ours"),
    [
        ("nothing", True),
        ("half-a-download", True),
        ("files-of-an-older-version", True),
        ("another-file", False),
        ("another-folder", False),
        ("a-link", False),
    ],
)
def test_only_a_model_that_sanctum_downloaded_has_a_command(
    mac: Mac, change: str, ours: bool, in_use: bool
) -> None:
    weights = mac.model / "model.safetensors"
    if change == "half-a-download":
        weights.rename(mac.model / "model.safetensors.part")
    elif change == "files-of-an-older-version":
        weights.write_text("x" * 2_900_000, encoding="utf-8")
    elif change == "another-file":
        mac.write(mac.model / "my-notes.txt", "mine")
    elif change == "another-folder":
        mac.write(mac.model / "checkpoints/1", "mine")
    elif change == "a-link":
        mac.model.rename(mac.home / "elsewhere")
        mac.model.symlink_to(mac.home / "elsewhere")
    if not in_use:
        haus_cmd.save_rust_state({"binaries": []})
    output = mac.uninstall("--dry-run")
    assert ("rm -rf ~/models/mlx/small" in commands(output)) is ours
    # Sanctum uses this folder, so the user hears about it, and decides without a command.
    text = "The model small in ~/models/mlx. Look into the folder: not everything there is from Sanctum"
    assert (f"{text} (3 MB)" in the_list(output)) is (in_use and not ours)


def test_a_model_that_is_gone_is_not_named(mac: Mac) -> None:
    shutil.rmtree(mac.model)
    assert "The model small" not in mac.uninstall("--dry-run")


def use_the_rust_dragon(mac: Mac) -> None:
    """The record that ``sanctum haus install`` writes."""
    record = {
        "runtime": "sanctum-mlx-rust",
        "model_id": MODEL.repo,
        "model_dir": str(mac.model),
        "adapter_dir": str(mac.home / "models/adapters/dragon-3"),
    }
    mac.write(mac.home / ".sanctum/dragon/manifest.json", json.dumps(record))


@pytest.mark.parametrize("had_the_python_dragon", [True, False])
def test_the_shared_copy_of_a_model_is_named_when_the_python_dragon_fetched_it(
    mac: Mac, had_the_python_dragon: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    large = model_pins.Model("org/large", "rev", MODEL.files)
    monkeypatch.setattr(model_pins, "MODELS", {MODEL.repo: MODEL, large.repo: large})
    mac.write(mac.home / ".cache/huggingface/hub/models--org--large/blobs/1", "weights")
    use_the_rust_dragon(mac)  # after the Python one, with a smaller model
    if not had_the_python_dragon:  # then another program fetched it
        shutil.rmtree(mac.home / ".sanctum/dragon/.venv")
    listed = commands(mac.uninstall("--dry-run"))
    command = "rm -rf ~/.cache/huggingface/hub/models--org--large"
    assert (command in listed) is had_the_python_dragon


@pytest.mark.parametrize("dragon", ["rust", "python"])
def test_a_second_run_names_the_same_things_as_the_first_one(mac: Mac, dragon: str) -> None:
    if dragon == "rust":
        use_the_rust_dragon(mac)
        shutil.rmtree(mac.home / ".sanctum/dragon/.venv")
        mac.write(mac.model / "my-notes.txt", "mine")
    else:
        haus_cmd.rust_state_path().unlink()
    mac.write(mac.root / "brew-refuses", "")  # so that the user runs it again
    lists = [mac.uninstall("--yes").split("This stays.")[1].split("Stopping")[0] for _ in range(2)]
    assert lists[1] == lists[0]


def test_a_mac_with_nothing_left_shows_no_empty_list(mac: Mac) -> None:
    for folder in (mac.home, mac.system):
        shutil.rmtree(folder)
        folder.mkdir()
    output = mac.uninstall("--dry-run")
    assert "This goes:" in output
    assert "This stays." not in output


@pytest.mark.parametrize(("shell", "named"), [("/usr/bin/false", True), ("/bin/zsh", False)])
def test_the_account_of_a_person_with_the_name_sanctum_is_not_named(
    mac: Mac, shell: str, named: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = SimpleNamespace(pw_name="sanctum", pw_shell=shell)
    monkeypatch.setattr(pwd, "getpwnam", lambda _name: user)
    assert ("The macOS user sanctum." in mac.uninstall("--dry-run")) is named


def test_without_yoda_nobody_hears_that_signal_can_go(mac: Mac) -> None:
    shutil.rmtree(mac.home / ".openclaw-sanctum-yoda")
    listed = commands(mac.uninstall("--dry-run"))
    assert not [command for command in listed if "signal" in command or "npm uninstall" in command]
    assert "brew uninstall uv" in listed


def test_the_programs_of_an_operator_hub_stay(mac: Mac) -> None:
    mac.write(mac.home / ".sanctum/secrets/ha-token", "x")
    mac.write(mac.home / ".sanctum/launchagents/live/haus.sanctum.signal-cli.plist", "x")
    assert haus_cmd.is_operator_haus()
    output = mac.uninstall("--yes")
    assert "The programs in" not in output
    after = mac.files()
    assert {name: after.get(name) for name in home(PROGRAMS)} == {
        **home(PROGRAMS),
        "home/.sanctum/state/rust-suite.json": after["home/.sanctum/state/rust-suite.json"],
    }


def test_a_link_in_the_place_of_a_program_stays(mac: Mac) -> None:
    mine = mac.home / "my-proxyd"
    mac.write(mine, "mine")
    program = mac.home / ".sanctum/bin/proxyd"
    program.unlink()
    program.symlink_to(mine)
    mac.uninstall("--yes")
    assert mac.exit_code == 0
    assert program.read_text(encoding="utf-8") == "mine"


def test_homebrew_comes_last_because_this_program_runs_from_there(mac: Mac) -> None:
    mac.uninstall("--yes")
    assert mac.calls()[-3:] == [
        "brew list --versions sanctum-haus/sanctum/sanctum-cli",
        "brew uninstall sanctum-haus/sanctum/sanctum-cli",
        "brew untap sanctum-haus/sanctum",
    ]
    state = (mac.root / "state-at-the-end").read_text(encoding="utf-8").split()
    assert state == ["hive-pulse.json"]


@pytest.mark.parametrize("removed", [0, 1, 4])
def test_a_second_run_finishes_what_the_first_one_began(
    mac: Mac, removed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_unlink, real_rmtree, steps = Path.unlink, shutil.rmtree, iter(range(removed))

    def step(path: Path) -> None:
        if next(steps, None) is None:
            raise KeyboardInterrupt
        (real_rmtree if path.is_dir() else real_unlink)(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", step)
        patch.setattr(uninstall.shutil, "rmtree", step)
        assert runner.invoke(app, ["uninstall", "--yes"]).exit_code != 0
    left = set(home(PROGRAMS)) & set(mac.files())
    assert len(left) == len(PROGRAMS) - removed - (removed > 3)  # suite-before holds 2 files
    mac.uninstall("--yes")
    assert not set(home(PROGRAMS)) & set(mac.files())


def test_what_does_not_work_is_shown(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
    mac.write(mac.root / "keychain-is-locked", "")
    mac.write(mac.root / "brew-refuses", "")
    applications = mac.home / "Applications"
    applications.chmod(0o500)
    try:
        output = mac.uninstall("--yes")
    finally:
        applications.chmod(0o755)
    assert mac.exit_code == 1
    assert "Sanctum is uninstalled" not in output
    problems = " ".join(output.split("This did not work:")[1].split())
    assert "Your Keychain kept openrouter-api-key, " in problems
    assert "Sanctum Setup.app': Permission denied" in problems
    assert "Run this: brew uninstall sanctum-cli" in problems
    # One problem does not stop the rest.
    assert not set(home(PROGRAMS)) & set(mac.files())


@pytest.fixture
def server(mac: Mac) -> Iterator[subprocess.Popen[bytes]]:
    """A process with its number in the file of the Python Dragon."""
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as process:
        mac.write(mac.home / ".sanctum/dragon/dragon.pid", str(process.pid))
        yield process
        process.kill()


@pytest.mark.parametrize("answers", [True, False])
def test_the_dragon_server_stops_only_when_it_is_the_dragon(
    mac: Mac, server: subprocess.Popen[bytes], answers: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    health: dict[str, Any] | None = {"status": "ok"} if answers else None
    monkeypatch.setattr(dragon_cmd, "_dragon_health", lambda: health)
    output = mac.uninstall("--yes")
    assert ("The Dragon server" in output) is answers
    if answers:
        assert server.wait(timeout=10) != 0
    else:  # an old file: this number belongs to another program now
        assert server.poll() is None


def test_every_key_that_sanctum_writes_goes_except_the_key_of_the_backups() -> None:
    listed = set(uninstall.KEYCHAIN_SERVICES)
    written = {
        *keys_backup.KEYCHAIN_SERVICES,
        (council._KEYCHAIN_SERVICE, "sanctum"),
        (tailnet._KC_OAUTH_ID, "sanctum"),
        (tailnet._KC_OAUTH_SECRET, "sanctum"),
    }
    assert {service for service, _ in written - listed} == {keys_backup.BACKUP_KEY}


def test_every_job_that_sanctum_writes_has_the_prefix_that_the_uninstall_looks_for() -> None:
    labels = {
        *(label for label, _ in haus_cmd.CORE_LAUNCHAGENTS),
        *service_user.WAVE1_LABELS,
        heal.HEAL_DAEMON_LABEL,
        link.SENTINEL_LABEL,
        tb5_autodock.AUTODOCK_AGENT_LABEL,
        yoda.YODA_PLIST_LABEL,
    }
    pattern = r"""(?:<key>Label</key>\s*<string>|"Label":\s*")([^<"{]+)"""
    in_files: set[str] = set()
    for path in PACKAGE.rglob("*"):
        if path.suffix in {".py", ".plist", ".tmpl"}:
            in_files.update(re.findall(pattern, path.read_text(encoding="utf-8")))
    assert "haus.sanctum.memory-vault" in in_files  # the search in the files works
    assert {x for x in labels | in_files if not x.startswith("haus.sanctum.")} == set()


def test_the_hub_of_a_house_is_not_uninstalled(mac: Mac) -> None:
    """Other tools look after the services there, and `uninstall` would stop them all."""
    mac.write(mac.home / ".sanctum/secrets/ha-token", "token")
    mac.write(mac.home / ".sanctum/launchagents/live/haus.sanctum.signal-cli.plist", "job")
    before = mac.files()

    said = mac.uninstall("--yes")

    assert mac.exit_code == 1
    assert "`sanctum uninstall` changes nothing here" in " ".join(said.split())
    assert (mac.files(), mac.calls()) == (before, [])
    mac.uninstall("--dry-run")
    assert mac.exit_code == 0


def test_a_state_that_nobody_can_read_removes_no_program(mac: Mac) -> None:
    (mac.home / ".sanctum/state/rust-suite.json").write_text("{", encoding="utf-8")
    mac.uninstall("--yes")
    assert (mac.home / ".sanctum/bin/proxyd").is_file()
    assert json.loads((mac.home / ".sanctum/state/hive-pulse.json").read_text())["enabled"]
