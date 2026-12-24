"""The setup and the key file when something is missing: the whole Mac, its keys, or an account."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from rich.prompt import Prompt
from typer.testing import CliRunner

from sanctum_cli import config, keychain
from sanctum_cli.backends import b2, r2
from sanctum_cli.cli import app
from sanctum_cli.commands import backup, uninstall
from sanctum_cli.commands import keys_backup as kb
from sanctum_cli.errors import ExitCode, LocalError, UserError

ACCOUNT = "0123456789abcdef" * 2
OLD_STORE = f"s3:https://{ACCOUNT}.r2.cloudflarestorage.com/sanctum-restic-old-mac-ab12"
CREDS = r2._R2Creds(ACCOUNT, "a" * 32, "b" * 64)
OLD_KEY = "the key of the old store"
BACKUP_KEY = ("sanctum-backup", "sanctum-backup-key")
KEYS = {
    ("sanctum", "r2-access-key-id"): CREDS.access_key,
    ("sanctum", "r2-secret-access-key"): CREDS.secret_key,
    BACKUP_KEY: OLD_KEY,
}

# A stand-in for restic. A store is a folder, and only its own key and its own token open it.
FAKE_RESTIC = """#!/bin/sh
store="$STORES/$(printf %s "$2" | tr -c 'a-zA-Z0-9-' _)"
secrets="$RESTIC_PASSWORD $AWS_ACCESS_KEY_ID $AWS_SECRET_ACCESS_KEY"
shift 2
[ "$1" != --retry-lock ] || shift 2
echo "$1" >> "$STORES/calls"
[ "$1" != init ] || { mkdir -p "$store" && echo "$secrets" > "$store/key"; exit; }
[ -d "$store" ] || { echo "Fatal: repository does not exist" >&2; exit 10; }
[ "$(cat "$store/key")" = "$secrets" ] || { echo "Fatal: wrong password" >&2; exit 12; }
case "$1" in
  backup) for folder; do :; done
          mkdir -p "$store/files$folder" && cp -R "$folder/." "$store/files$folder" ;;
  snapshots) echo '[{"short_id": "1a2b3c4d", "time": "2026-12-22T02:00:00Z", "tags": ["daily"]}]' ;;
  restore) cp -R "$store/files/." "$4" ;;
esac
"""


class Mac:
    """A Mac with 1 folder to back up, a Keychain, and a restic that keeps the stores elsewhere."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.keychain: dict[tuple[str, str], str] = {}
        self.settings = Path(os.environ["SANCTUM_INSTANCE_FILE"])
        self.docs = tmp_path / "home" / "Documents"
        self.stores = tmp_path / "stores"
        self.stick = tmp_path / "stick.enc"
        self.stores.mkdir()
        restic = tmp_path / "bin" / "restic"
        restic.parent.mkdir()
        restic.write_text(FAKE_RESTIC, encoding="utf-8")
        restic.chmod(0o755)
        monkeypatch.setenv("PATH", f"{restic.parent}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("STORES", str(self.stores))
        monkeypatch.setattr(keychain, "read", self._read)
        monkeypatch.setattr(
            keychain, "exists", lambda account, service: (account, service) in self.keychain
        )
        monkeypatch.setattr(
            keychain,
            "write",
            lambda account, service, value, update=True: self.keychain.update(
                {(account, service): value}
            ),
        )
        monkeypatch.setattr(kb.getpass, "getpass", lambda *_a: "correct-horse-staple")
        monkeypatch.setattr(backup, "host_name", lambda: "Old-Mac.local")
        ask = Prompt.ask
        monkeypatch.setattr(  # Enter for each hidden answer
            Prompt, "ask", lambda *a, **kw: "" if kw.get("password") else ask(*a, **kw)
        )

    def _read(self, account: str, service: str) -> str:
        if (account, service) not in self.keychain:
            raise keychain.KeychainEntryMissingError(f"Keychain entry missing: {service}")
        return self.keychain[account, service]

    def uses(self, store: str, more: str = "") -> None:
        """The settings as the setup leaves them."""
        self.settings.write_text(
            "instance:\n  name: Test\n  slug: test\n"
            "cli:\n"
            f"  recipes:\n    family:\n      sources: ['{self.docs}']\n"
            f"  cloud_backup:\n    primary:\n      repo: '{store}'\n"
            f"      keychain: {{service: sanctum-backup-key, account: sanctum-backup}}\n{more}",
            encoding="utf-8",
        )

    def has_a_letter(self) -> None:
        self.docs.mkdir()
        (self.docs / "letter.txt").write_text("dear all", encoding="utf-8")

    def is_new(self) -> None:
        """Nothing of the old Mac is here."""
        self.keychain.clear()
        self.settings.unlink()
        shutil.rmtree(self.docs, ignore_errors=True)

    def sanctum(self, *args: str, answers: str | None = None) -> str:
        """Run a command that works. Returns its words, without the frames."""
        result = CliRunner().invoke(app, [*args], input=answers)
        assert result.exit_code == 0, f"{result.output}\n{result.exception}"
        return " ".join(result.output.replace("│", " ").split())


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mac:
    return Mac(tmp_path, monkeypatch)


@pytest.fixture
def old_mac(mac: Mac) -> Mac:
    """A Mac with 1 backup in its store, and the key file on a stick."""
    mac.uses(OLD_STORE, "    retention: {keep_daily: 30}\n")
    mac.keychain.update(KEYS)
    mac.has_a_letter()
    r2._restic_init(OLD_STORE, r2._restic_env(CREDS, OLD_KEY))
    mac.sanctum("backup", "run", "--recipe", "family")
    mac.sanctum("keys", "backup", str(mac.stick), "--yes")
    return mac


# ─── The whole road ─────────────────────────────────────────────────


def test_the_files_come_back_with_only_the_key_file(old_mac: Mac, tmp_path: Path) -> None:
    before = config.load().cli.cloud_backup
    old_mac.is_new()

    said = old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.keychain == KEYS
    assert config.load().cli.cloud_backup == before
    # The words name the road, in the order that works: after a new backup, `latest` is another one.
    steps = ["sanctum backup snapshots", "sanctum backup restore latest ~/Restored", "sanctum onboard"]
    assert sorted(steps, key=said.index) == steps

    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")
    old_mac.sanctum("backup", "restore", "latest", str(tmp_path / "Restored"))
    letter = Path(f"{tmp_path}/Restored{old_mac.docs}/letter.txt")
    assert letter.read_text(encoding="utf-8") == "dear all"


# ─── The key file ───────────────────────────────────────────────────


def test_a_mac_with_a_store_of_its_own_keeps_it(old_mac: Mac) -> None:
    """Somebody found the stick after the setup of the new Mac."""
    old_mac.is_new()
    old_mac.uses(OLD_STORE.replace("old-mac-ab12", "new-mac-cd34"))
    old_mac.keychain[BACKUP_KEY] = "the key of the new store"
    before = old_mac.settings.read_text(encoding="utf-8")

    said = old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.settings.read_text(encoding="utf-8") == before
    assert old_mac.keychain[BACKUP_KEY] == "the key of the new store"
    assert "needs them: sanctum-backup-key" in said
    assert "Remove the part cloud_backup:" in said

    old_mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.keychain == KEYS
    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")


@pytest.mark.parametrize("store", [None, {"primary": {"kind": "something new"}}])
def test_a_file_without_a_known_store_gives_the_keys_and_the_next_step(
    old_mac: Mac, monkeypatch: pytest.MonkeyPatch, store: object
) -> None:
    monkeypatch.setattr(kb, "_store_for_the_file", lambda: store)
    old_mac.stick.unlink()
    old_mac.sanctum("keys", "backup", str(old_mac.stick), "--yes")
    old_mac.is_new()

    said = old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert old_mac.keychain == KEYS
    assert "sanctum onboard looks for one" in said
    assert "backup snapshots" not in said
    assert not old_mac.settings.exists()


def test_a_store_on_google_drive_needs_the_login_first(mac: Mac) -> None:
    mac.uses("rclone:gdrive-sanctum:sanctum-restic")
    mac.keychain[BACKUP_KEY] = OLD_KEY
    mac.sanctum("keys", "backup", str(mac.stick), "--yes")
    mac.is_new()

    said = mac.sanctum("keys", "restore", str(mac.stick))
    steps = ["sanctum cloud setup --backend gdrive", "backup snapshots", "backup restore latest"]
    assert sorted(steps, key=said.index) == steps
    store = config.load().cli.cloud_backup
    assert store is not None
    assert store.primary is None  # else the setup says that everything is there


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_settings_that_nobody_can_read_stop_the_command(old_mac: Mac, command: str) -> None:
    """Without the settings nobody knows which store this Mac has, and which key it needs."""
    old_mac.settings.write_text("cli: [broken\n", encoding="utf-8")
    old_mac.keychain[BACKUP_KEY] = "the key of the new store"
    file = old_mac.stick if command == "restore" else old_mac.stick.with_name("second.enc")
    result = CliRunner().invoke(app, ["keys", command, str(file)], input="y\n")
    assert result.exit_code == ExitCode.CONFIG_ERROR, result.exception
    assert "error: YAML parse error in" in result.output
    assert "fix: fix the YAML syntax error noted above, then re-run" in result.output
    assert old_mac.keychain[BACKUP_KEY] == "the key of the new store"
    assert not old_mac.stick.with_name("second.enc").exists()


def test_settings_that_nobody_can_change_get_the_store_at_the_second_try(old_mac: Mac) -> None:
    old_mac.is_new()
    old_mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    old_mac.settings.chmod(0o444)
    result = CliRunner().invoke(app, ["keys", "restore", str(old_mac.stick)])
    assert result.exit_code == ExitCode.CONFIG_ERROR, result.exception
    assert "fix: make it writable (chmod u+w" in result.output
    old_mac.settings.chmod(0o644)
    old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")


def test_a_password_in_the_address_stays_out_of_the_file(mac: Mac) -> None:
    mac.uses("rest:https://me:secret@example.com/")
    mac.keychain[BACKUP_KEY] = OLD_KEY
    mac.sanctum("keys", "backup", str(mac.stick), "--yes")
    files = kb._extract_in_memory_bundle(
        kb._decrypt_v2(mac.stick.read_bytes(), "correct-horse-staple")
    )
    assert b"secret" not in files["MANIFEST.json"]


def _no_answer(**_kw: object) -> str:
    raise LocalError("security CLI timed out")


def test_no_answer_of_the_keychain_does_not_cost_this_mac_its_key(
    old_mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = "the key that opens the store of this Mac"
    old_mac.keychain[BACKUP_KEY] = mine
    monkeypatch.setattr(keychain, "read", _no_answer)
    result = CliRunner().invoke(app, ["keys", "restore", str(old_mac.stick)])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    assert "timed out" in result.output
    assert old_mac.keychain[BACKUP_KEY] == mine


def test_a_file_with_only_some_of_the_keys_is_not_made(
    old_mac: Mac, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(keychain, "read", _no_answer)
    result = CliRunner().invoke(app, ["keys", "backup", str(tmp_path / "new.enc"), "--yes"])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    assert "timed out" in result.output
    assert not (tmp_path / "new.enc").exists()


# ─── The setup finds the store of the old Mac ───────────────────────


class Cloud:
    """The account at Cloudflare or at Backblaze: which buckets it has, and which ones are new."""

    def __init__(self, backend: str, mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mac, self.backend, self.made = mac, backend, []
        self.wizard = r2 if backend == "r2" else b2
        self.address = OLD_STORE.removesuffix("sanctum-restic-old-mac-ab12") if backend == "r2" else "b2:"
        self.buckets = ["holiday-photos", "sanctum-restic-old-mac-ab12"]
        self.key = [CREDS.access_key, CREDS.secret_key] if backend == "r2" else ["id", "key"]
        self.typed = [ACCOUNT, *self.key] if backend == "r2" else self.key[:]
        monkeypatch.setattr(self.wizard, "_prompt_validated", lambda *_a, **_k: self.typed.pop(0))
        monkeypatch.setattr(b2, "_b2_authorize", lambda *_a: b2._B2AuthResult("me", "https://x"))
        monkeypatch.setattr(self.wizard, "_round_trip", lambda *_a: None)
        monkeypatch.setattr(httpx, "get", self.get)
        monkeypatch.setattr(httpx, "put", self.make)
        monkeypatch.setattr(httpx, "post", self.post)

    def get(self, url: str, **_kw: object) -> httpx.Response:
        names = "".join(f"<Name>{name}</Name>" for name in self.buckets)
        return httpx.Response(
            200,
            content=names if self.backend == "r2" else b'{"authorizationToken": "token"}',
            request=httpx.Request("GET", url),
        )

    def make(self, url: str, **_kw: object) -> httpx.Response:
        self.made.append(url.rsplit("/", 1)[1])
        return httpx.Response(200, request=httpx.Request("PUT", url))

    def post(self, url: str, *, json: dict[str, str], **_kw: object) -> httpx.Response:
        if url.endswith("b2_create_bucket"):
            return self.make(f"/{json['bucketName']}")
        answer = {"buckets": [{"bucketName": name} for name in self.buckets]}
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))

    def has_the_store_of(self, key: str) -> str:
        """The old Mac made its store with this key. Returns the address."""
        store = f"{self.address}sanctum-restic-old-mac-ab12"
        token = r2._restic_env(CREDS, key) if self.backend == "r2" else b2._restic_env("id", "key", key)
        self.wizard._restic_init(store, token)
        (self.mac.stores / "calls").unlink()
        return store

    def setup(self, answers: str) -> str:
        return self.mac.sanctum("cloud", "setup", "--backend", self.backend, "--no-open", answers=answers)

    def store_in_the_settings(self) -> str | None:
        store = config.load().cli.cloud_backup
        return store.primary.repo if store and store.primary else None


@pytest.fixture(params=["r2", "b2"])
def cloud(request: pytest.FixtureRequest, mac: Mac, monkeypatch: pytest.MonkeyPatch) -> Cloud:
    mac.settings.write_text("instance: {name: Test, slug: test}\n", encoding="utf-8")
    return Cloud(request.param, mac, monkeypatch)


def test_the_setup_uses_the_old_store_again(cloud: Cloud) -> None:
    store = cloud.has_the_store_of(OLD_KEY)
    cloud.mac.keychain[BACKUP_KEY] = OLD_KEY
    said = cloud.setup("\n\n")
    assert "Your account has a store from Sanctum: sanctum-restic-old-mac-ab12. Use it again?" in said
    assert "holiday-photos" not in said
    assert cloud.store_in_the_settings() == store
    assert cloud.made == []
    # It only looks: the store of the old Mac gets no test backup.
    assert (cloud.mac.stores / "calls").read_text(encoding="utf-8") == "cat\n"
    assert "1a2b3c4d" in cloud.mac.sanctum("backup", "snapshots")


def test_a_no_makes_a_new_store(cloud: Cloud) -> None:
    old = cloud.has_the_store_of(OLD_KEY)
    cloud.mac.keychain[BACKUP_KEY] = OLD_KEY
    cloud.setup("n\n\n")
    assert len(cloud.made) == 1
    assert cloud.store_in_the_settings() == f"{cloud.address}{cloud.made[0]}" != old


@pytest.mark.parametrize("key", [None, "the key of another store"])
def test_without_its_key_the_old_store_cannot_be_used(cloud: Cloud, key: str | None) -> None:
    cloud.has_the_store_of(OLD_KEY)
    if key:
        cloud.mac.keychain[BACKUP_KEY] = key
    said = cloud.setup("y\n")
    assert "Its key is not on this Mac, and nobody can open the store without the key." in said
    assert "sanctum keys restore FILE" in said
    assert (cloud.made, cloud.store_in_the_settings()) == ([], None)


@pytest.mark.parametrize("key", [None, "the key of the empty one"])
@pytest.mark.parametrize("another", [False, True])
def test_an_empty_bucket_is_no_lost_store(cloud: Cloud, another: bool, key: str | None) -> None:
    """The first setup ended after it made the bucket, and before the store was in it."""
    cloud.buckets.append("sanctum-restic-empty-cd34")
    if key:
        cloud.mac.keychain[BACKUP_KEY] = key
    if another:
        cloud.has_the_store_of(OLD_KEY)
    said = cloud.setup("\n\n")
    assert "empty" not in said
    assert ("Its key is not on this Mac" in said) is another
    assert cloud.store_in_the_settings() == f"{cloud.address}{cloud.made[0]}"


def test_without_the_key_file_there_is_a_new_store(cloud: Cloud) -> None:
    cloud.has_the_store_of(OLD_KEY)
    said = cloud.setup("\n\n")
    assert "Then Sanctum makes a new store. The old one stays in your account." in said
    assert cloud.store_in_the_settings() == f"{cloud.address}{cloud.made[0]}"


def test_a_store_that_does_not_answer_gets_no_second_one(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud.mac.keychain[BACKUP_KEY] = OLD_KEY
    monkeypatch.setattr(
        b2.subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(cmd, 1, "", "no network")
    )
    result = CliRunner().invoke(app, ["cloud", "setup", "--backend", cloud.backend, "--no-open"])
    assert result.exit_code == 1
    assert "could not look into your store" in " ".join(result.output.split())
    assert (cloud.made, cloud.store_in_the_settings()) == ([], None)


def test_a_locked_keychain_gets_no_new_store(cloud: Cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    cloud.has_the_store_of(OLD_KEY)
    monkeypatch.setattr(keychain, "read", _no_answer)
    result = CliRunner().invoke(app, ["cloud", "setup", "--backend", cloud.backend, "--no-open"])
    assert result.exit_code == ExitCode.LOCAL_ERROR
    assert "timed out" in result.output
    assert "Its key is not on this Mac" not in result.output
    assert (cloud.made, cloud.store_in_the_settings()) == ([], None)


def test_the_store_that_this_mac_uses_is_not_offered_as_a_second_one(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = Cloud("r2", mac, monkeypatch)
    mac.uses(cloud.has_the_store_of(OLD_KEY))
    mac.keychain[BACKUP_KEY] = OLD_KEY
    assert "Use it again?" not in cloud.setup("\n")
    assert len(cloud.made) == 1


# ─── The settings are here, and the keys are gone ───────────────────


@pytest.fixture
def after_uninstall(cloud: Cloud) -> Cloud:
    cloud.mac.has_a_letter()
    cloud.mac.uses(cloud.has_the_store_of(OLD_KEY))
    names = ("r2-access-key-id", "r2-secret-access-key", "b2-account-id", "b2-application-key")
    cloud.mac.keychain.update({("sanctum", name): "old" for name in names})
    cloud.mac.keychain[BACKUP_KEY] = OLD_KEY
    for service, account in uninstall.KEYCHAIN_SERVICES:
        cloud.mac.keychain.pop((account, service), None)
    assert cloud.mac.keychain == {BACKUP_KEY: OLD_KEY}
    return cloud


GONE = "Your backup store is in the settings, but its keys are not on this Mac any more."


def test_after_an_uninstall_the_setup_takes_a_new_key(after_uninstall: Cloud) -> None:
    cloud, mac = after_uninstall, after_uninstall.mac
    cloud.typed = cloud.key[:]  # nobody has to look for the account ID again
    said = mac.sanctum("onboard", "--no-open", answers="\n" * 60)
    assert GONE in said
    assert sorted(mac.keychain.values()) == sorted([*cloud.key, OLD_KEY])
    assert "backup\n" in (mac.stores / "calls").read_text(encoding="utf-8")
    assert "No backup yet" not in said


def test_a_key_that_does_not_reach_the_store_is_not_saved(after_uninstall: Cloud) -> None:
    cloud = after_uninstall
    cloud.typed, cloud.buckets = cloud.key[:], ["holiday-photos"]
    result = CliRunner().invoke(app, ["onboard", "--no-open"], input="\n" * 60)
    assert result.exit_code == 1
    assert "the account of this key does not have your store" in " ".join(result.output.split())
    assert cloud.mac.keychain == {BACKUP_KEY: OLD_KEY}


@pytest.mark.parametrize("folder", ["", "/folder"])
def test_the_store_can_be_a_folder_in_its_bucket(folder: str) -> None:
    for repo in (OLD_STORE + folder, f"b2:sanctum-restic-old-mac-ab12{folder.replace('/', ':')}"):
        b2.check_the_store_is_there(repo, ["holiday-photos", "sanctum-restic-old-mac-ab12"])
        with pytest.raises(UserError, match="does not have your store"):
            b2.check_the_store_is_there(repo, ["holiday-photos", "sanctum-restic-old-mac"])


@pytest.mark.parametrize("options", [["--yes"], []], ids=["yes", "later"])
def test_without_a_new_key_the_setup_goes_on(
    after_uninstall: Cloud, monkeypatch: pytest.MonkeyPatch, options: list[str]
) -> None:
    def later(*_a: object, **_k: object) -> str:
        assert options == [], "--yes asks nothing"
        raise b2.NoAccountYetError("no backup yet")

    monkeypatch.setattr(after_uninstall.wizard, "_prompt_validated", later)
    said = after_uninstall.mac.sanctum("onboard", "--no-open", *options, answers="\n" * 60)
    assert GONE in said
    assert "Your Data no backup yet" in said
    assert "Bring them back with `sanctum keys restore FILE`, or run `sanctum onboard` again." in said


def test_without_the_key_of_the_store_no_new_key_helps(after_uninstall: Cloud) -> None:
    after_uninstall.mac.keychain.clear()
    said = after_uninstall.mac.sanctum("onboard", "--no-open", answers="\n" * 60)
    assert "Nobody can open the store without its own key." in said
    assert "Your Data no backup yet" in said
    assert after_uninstall.typed  # it did not ask for a key that opens nothing


def test_the_key_file_brings_the_keys_back_after_an_uninstall(old_mac: Mac) -> None:
    del old_mac.keychain["sanctum", "r2-access-key-id"]
    said = old_mac.sanctum("onboard", "--no-open", answers="\ny\n")
    assert GONE in said
    assert "sanctum keys restore FILE" in said
    old_mac.sanctum("keys", "restore", str(old_mac.stick))
    assert "1a2b3c4d" in old_mac.sanctum("backup", "snapshots")


# ─── No account yet ─────────────────────────────────────────────────


@pytest.mark.no_haus_stub
@pytest.mark.parametrize("backend", ["r2", "b2"])
@pytest.mark.parametrize("answer", ["", "later"])
def test_the_setup_goes_on_without_an_account(mac: Mac, backend: str, answer: str) -> None:
    mac.has_a_letter()
    answers = f"\n{answer}\n" + "\n" * 60
    said = mac.sanctum("onboard", "--backend", backend, "--no-open", answers=answers)
    assert "No account yet? Type later." in said
    assert ("invalid format" in said) == (answer == "")
    assert "Step 5 of 5" in said
    assert "Your Data no backup yet" in said
    assert "No backup yet. Run `sanctum onboard` again when you have an account." in said
    assert "list your backup history" not in said
    assert "Backups do not run by themselves yet" not in said
    assert "Daily backup" not in said
    assert "Setup verified" not in said
    assert config.load().cli.cloud_backup is None


def test_without_restic_the_last_screen_names_it(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
    mac.has_a_letter()
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: name != "restic" and which(name, **kw))
    said = mac.sanctum("onboard", "--no-open", answers="\n" * 60)
    assert "Your Data no backup yet" in said
    assert "No backup yet. Run `brew install restic`, then `sanctum onboard` again." in said


def test_a_store_that_restic_cannot_make_is_no_missing_restic(cloud: Cloud) -> None:
    cloud.mac.has_a_letter()
    cloud.buckets = []
    cloud.mac.stores.chmod(0o555)
    result = CliRunner().invoke(
        app, ["onboard", "--backend", cloud.backend, "--no-open"], input="\n" * 60
    )
    assert result.exit_code == 1
    assert "restic init failed" in result.output
    assert "restic not installed" not in result.output
