"""Install, update and self-test ask the local brain a real question. An open port is not enough."""

from __future__ import annotations

import http.server
import json
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from typer.testing import CliRunner

from sanctum_cli import brain, config, upkeep
from sanctum_cli.cli import app
from sanctum_cli.commands import agent, haus_cmd
from sanctum_cli.commands import dragon as dragon_cmd
from sanctum_cli.commands import self_test as st
from sanctum_cli.providers import make_provider

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

runner = CliRunner()
WORDS = {"choices": [{"message": {"content": "Ready."}}], "usage": {"completion_tokens": 2}}
THOUGHTS = {"choices": [{"message": {"content": "", "reasoning_content": "Hmm"}}]}
TOKENS = {"choices": [{"message": {"content": ""}}], "usage": {"completion_tokens": 32}}
NOTHING = {"choices": [{"message": {"content": " "}}], "usage": {"completion_tokens": 0}}


class Proxy:
    """A stand-in for the local proxy. It gives its replies in order and repeats the last."""

    def __init__(self) -> None:
        self.replies: list[tuple[int, Any]] = [(503, {"error": "the model is still loading"})]
        self.asked: list[dict[str, Any]] = []

    def next(self, headers: Any, body: Any) -> tuple[int, Any]:
        self.asked.append({"headers": {k.lower(): v for k, v in headers.items()}, "body": body})
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[Proxy]:
    state = Proxy()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status, reply = state.next(self.headers, body)
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args: object) -> None:
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        monkeypatch.setenv("SANCTUM_PROXYD_URL", f"http://127.0.0.1:{server.server_port}")
        yield state
        server.shutdown()


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A clock that only a sleep moves, so that 5 minutes of waiting take no time."""
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        if seconds > 0.05:  # Python itself naps for less, while it waits for a program to end
            slept.append(seconds)

    monkeypatch.setattr(time, "sleep", sleep)
    real = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + sum(slept))
    return slept


# ── The question itself ──────────────────────────────────────────────


@pytest.mark.parametrize("reply", [WORDS, THOUGHTS, TOKENS])
def test_words_or_tokens_are_an_answer(proxy: Proxy, reply: Any) -> None:
    from sanctum_cli import brain

    proxy.replies = [(200, reply)]
    assert brain.ask(timeout_s=5).seconds >= 0
    question = proxy.asked[0]
    assert question["body"]["model"] == "council-mlx"
    assert question["body"]["max_tokens"] <= 64
    # Without this header a cloud model could answer for a brain that is down.
    assert question["headers"]["x-sanctum-no-fallback"] == "1"


@pytest.mark.parametrize(
    ("status", "reply", "reason"),
    [
        (200, NOTHING, "the answer was empty"),
        (200, {}, "the answer was empty"),
        (200, ["what"], "the answer was empty"),
        (502, {"error": "no local seat"}, "HTTP 502.*no local seat"),
    ],
)
def test_everything_else_is_not(proxy: Proxy, status: int, reply: Any, reason: str) -> None:
    from sanctum_cli import brain

    proxy.replies = [(status, reply)]
    with pytest.raises(brain.BrainError, match=reason):
        brain.ask(timeout_s=5)


def test_a_silent_proxy_and_a_missing_certificate_are_explained(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sanctum_cli import brain

    with pytest.raises(brain.BrainError, match="did not answer"):
        brain.ask(timeout_s=1)

    def slow(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(brain.BrainError, match="no answer within 7 seconds"):
        brain.ask(timeout_s=7, transport=httpx.MockTransport(slow))
    monkeypatch.setenv("SANCTUM_PROXYD_CA", str(tmp_path / "missing.crt"))
    with pytest.raises(brain.BrainError, match="did not answer"):
        brain.ask(timeout_s=1)


@pytest.mark.parametrize(
    ("body", "words"),
    [
        ({"content": b'{"error": {"message": "the model\\n is away"}}'}, ": the model is away"),
        ({"content": b'{"error": "it loads"}'}, ": it loads"),
        ({"content": b"<p>Bad  gateway</p>"}, ": <p>Bad gateway</p>"),
        ({"content": b""}, ""),
        ({"stream": httpx.ByteStream(b"nobody read it")}, ""),
    ],
)
def test_the_reason_is_what_the_server_says(body: dict[str, Any], words: str) -> None:
    request = httpx.Request("POST", "http://127.0.0.1:1234")
    answer = httpx.Response(503, request=request, **body)
    error = httpx.HTTPStatusError("Server error for url", request=request, response=answer)
    assert brain.reason(error) == f"HTTP 503{words}"


def test_it_asks_again_while_the_model_loads(proxy: Proxy, clock: list[float]) -> None:
    from sanctum_cli import brain

    loading = (503, {"error": "loading"})
    proxy.replies = [loading, loading, (200, WORDS)]
    assert brain.wait_for_answer(timeout_s=300).text == "Ready."
    assert len(proxy.asked) == 3

    proxy.replies = [loading]
    with pytest.raises(brain.BrainError, match="loading"):
        brain.wait_for_answer(timeout_s=300)
    assert 280 <= sum(clock) <= 310


# ── sanctum self-test ────────────────────────────────────────────────


def test_an_open_port_without_an_answer_is_red(
    proxy: Proxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(st, "_tcp_reachable", lambda *_a, **_k: True)
    result = st.probe_yoda_cathedral()
    assert not result.passed
    assert "still loading" in result.detail
    # After an update by 1.0.22, or after a restart, the brain only needs more time.
    assert "Wait some minutes, then run `sanctum self-test` again" in result.detail
    proxy.replies = [(200, WORDS)]
    assert st.probe_yoda_cathedral().passed


def test_a_closed_port_is_red_at_once(clock: list[float]) -> None:
    result = st.probe_yoda_cathedral()
    assert not result.passed
    assert result.detail.startswith("no response on :1337")
    assert clock == []


@pytest.fixture
def suite() -> Path:
    """The programs of the suite are there, with the job of the coder. Gives their folder."""
    programs = haus_cmd.sanctum_root() / "bin"
    agents = haus_cmd.Path.home() / "Library/LaunchAgents"
    for file in (programs / "sanctum-mlx", agents / "haus.sanctum.mlx-coder.plist"):
        file.parent.mkdir(parents=True)
        file.touch()
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.12"})
    return programs


@pytest.mark.parametrize(
    "probe",
    [
        st.probe_yoda_cathedral,
        st.probe_coder_cathedral,
        st.probe_proxyd,
        st.probe_force_flow,
        st.probe_chitti_samskara,
        st.probe_r2d2_heartbeat,
    ],
)
def test_a_service_that_does_not_run_names_the_way_out(
    probe: Callable[[], st.ProbeResult], monkeypatch: pytest.MonkeyPatch, suite: Path
) -> None:
    assert "`sanctum haus start` starts it" in probe().detail
    # On the hub of a house this command would restart services that other tools look after.
    with monkeypatch.context() as patch:
        patch.setattr(haus_cmd, "is_operator_haus", lambda: True)
        assert "`sanctum haus" not in probe().detail

    (suite / "sanctum-mlx").unlink()
    said = probe().detail
    assert "There is no Rust suite on this Mac. `sanctum haus install` installs it" in said
    assert "haus start" not in said


@pytest.mark.usefixtures("suite")
@pytest.mark.parametrize(
    ("probe", "which"),
    [(st.probe_yoda_cathedral, "model_dir"), (st.probe_coder_cathedral, "coder_model_dir")],
)
def test_a_brain_is_no_fault_before_its_model_is_there(
    probe: Callable[[], st.ProbeResult], which: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``sanctum haus install --skip-model`` made the self-test red for good."""
    model = tmp_path / "model"
    haus_cmd.save_rust_state({"release_tag": "rust-v1.0.12", which: str(model)})
    result = probe()
    assert (result.passed, result.not_applicable) == (True, True)
    assert result.reason == (
        "there is no model on this Mac yet, and `sanctum haus install` downloads it"
    )
    with monkeypatch.context() as patch:  # other tools put the model somewhere else
        patch.setattr(haus_cmd, "is_operator_haus", lambda: True)
        assert not probe().passed

    model.mkdir()
    (model / "model.safetensors").touch()
    assert not probe().passed


# ── sanctum haus install ─────────────────────────────────────────────


@pytest.fixture
def quick_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sanctum haus install`` without downloads, Keychain or LaunchAgents."""
    monkeypatch.setattr(haus_cmd.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(haus_cmd.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(haus_cmd, "detect_ram_gb", lambda: 16)
    monkeypatch.setattr(
        haus_cmd, "download_and_install_rust_suite", lambda *_a, **_k: ("a" * 64, ["sanctum-mlx"])
    )
    monkeypatch.setattr(haus_cmd, "download_hf_snapshot", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "ensure_local_tokens", lambda *_a, **_k: None)
    monkeypatch.setattr(haus_cmd, "write_and_bootstrap_launchagents", lambda *_a, **_k: [])
    monkeypatch.setattr(haus_cmd, "first_breath_greeting", lambda **_k: {"ok": False})


@pytest.mark.usefixtures("quick_install")
def test_an_install_without_an_answer_ends_with_an_error_and_the_next_step(proxy: Proxy) -> None:
    res = runner.invoke(app, ["haus", "install"])
    assert res.exit_code == 1, res.output
    text = " ".join(res.output.split())
    assert "the local brain does not answer" in text
    assert "the model is still loading" in text  # the reason
    for step in ("sanctum-mlx.log", "sanctum haus start", "sanctum self-test --only yoda"):
        assert step in text
    assert "Sanctum Rust Engine installed" not in text
    # The files are there, so `sanctum haus start` and `sanctum update` can go on.
    assert haus_cmd.load_rust_state()["release_tag"] == haus_cmd.DEFAULT_RUST_TAG
    assert haus_cmd.answers_on_this_mac("council-brain"), "the proxy has its settings"


@pytest.mark.usefixtures("quick_install")
def test_an_install_with_an_answer_is_green(proxy: Proxy) -> None:
    proxy.replies = [(503, {}), (200, WORDS)]
    for options in ([], ["--no-greeting"]):
        res = runner.invoke(app, ["haus", "install", *options])
        assert res.exit_code == 0, res.output
        assert "The local brain answered" in res.output
        assert "Sanctum Rust Engine installed" in res.output
    assert len(proxy.asked) == 3


@pytest.mark.usefixtures("quick_install")
@pytest.mark.parametrize("option", ["--skip-model", "--skip-boot"])
def test_an_install_without_a_brain_does_not_ask(proxy: Proxy, option: str) -> None:
    res = runner.invoke(app, ["haus", "install", option])
    assert res.exit_code == 0, res.output
    assert proxy.asked == []


# ── Updates ──────────────────────────────────────────────────────────

RELEASES = "https://github.com/sanctum-haus/homebrew-sanctum/releases/download"


@pytest.fixture
def feed() -> httpx.MockTransport:
    body = {
        "rust_tag": "rust-v99.0.0",
        "rust_url": f"{RELEASES}/rust-v99.0.0/s.tar.gz",
        "rust_sha256": "a" * 64,
        "dragon_tag": "dragon-99",
        "dragon_url": f"{RELEASES}/dragon-99/d.zip",
        "dragon_sha256": "b" * 64,
    }
    return httpx.MockTransport(lambda _r: httpx.Response(200, json=body))


def test_a_suite_update_asks_the_brain(
    proxy: Proxy, feed: httpx.MockTransport, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        haus_cmd, "download_and_install_rust_suite", lambda *_a, **_k: ("a" * 64, ["sanctum-mlx"])
    )
    (tmp_path / "model").mkdir()
    (tmp_path / "model" / "model.safetensors").touch()
    old = {"release_tag": "rust-v1.0.0", "tar_sha256": "old", "model_dir": str(tmp_path / "model")}

    haus_cmd.save_rust_state(old)
    ok, message = haus_cmd.update_rust_suite_if_needed(transport=feed)
    assert not ok, message
    assert "upgraded rust-v1.0.0 -> rust-v99.0.0" in message
    assert "does not answer" in message
    assert "sanctum haus start" in message

    haus_cmd.save_rust_state(old)
    proxy.replies = [(200, WORDS)]
    ok, message = haus_cmd.update_rust_suite_if_needed(transport=feed)
    assert ok, message
    assert "answered" in message

    # After `sanctum haus install --skip-model` there is no brain to ask.
    proxy.asked.clear()
    haus_cmd.save_rust_state({**old, "model_dir": str(tmp_path / "nothing")})
    assert haus_cmd.update_rust_suite_if_needed(transport=feed)[0]
    assert proxy.asked == []


@pytest.fixture
def launchd(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """A Mac with 3 services of the suite. The set holds the ones that launchd has."""
    agents = haus_cmd.Path.home() / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    labels = {"haus.sanctum.mlx", "haus.sanctum.proxyd", "haus.sanctum.chitti"}
    for label in labels:
        (agents / f"{label}.plist").touch()

    def launchctl(verb: str, target: str, *plist: str) -> int:
        label = target.rsplit("/", 1)[-1] if verb != "bootstrap" else haus_cmd.Path(plist[0]).stem
        known = label in labels
        labels.discard(label) if verb == "bootout" else None
        labels.add(label) if verb == "bootstrap" else None
        return 0 if known or verb == "bootstrap" else 113

    monkeypatch.setattr(haus_cmd, "_launchctl", launchctl)
    monkeypatch.setattr(upkeep, "restart", lambda names: dict.fromkeys(names, ""))
    return labels


@pytest.fixture
def same_suite(tmp_path: Path) -> httpx.MockTransport:
    """The suite of the feed is installed, with a model."""
    (tmp_path / "model").mkdir()
    (tmp_path / "model" / "model.safetensors").touch()
    release = {
        "rust_tag": "rust-v99.0.0",
        "rust_url": f"{RELEASES}/rust-v99.0.0/s.tar.gz",
        "rust_sha256": "a" * 64,
    }
    haus_cmd.save_rust_state(
        {"release_tag": "rust-v99.0.0", "tar_sha256": "a" * 64, "model_dir": str(tmp_path / "model")}
    )
    return httpx.MockTransport(lambda _r: httpx.Response(200, json=release))


def test_an_update_brings_back_a_brain_that_macos_lost(
    proxy: Proxy, launchd: set[str], same_suite: httpx.MockTransport
) -> None:
    """A second install with 1.0.22 ended without the brain, and no update repaired that."""
    launchd.discard("haus.sanctum.mlx")
    assert haus_cmd.update_rust_suite_if_needed(transport=same_suite, dry_run=True)[0]
    assert "haus.sanctum.mlx" not in launchd

    proxy.replies = [(503, {"error": "loading"}), (200, WORDS)]
    ok, said = haus_cmd.update_rust_suite_if_needed(transport=same_suite)

    assert ok, said
    assert said.startswith("already up-to-date (rust-v99.0.0). Started again, because macOS had ")
    assert "haus.sanctum.mlx. The local brain answered" in said
    assert "haus.sanctum.mlx" in launchd

    launchd.discard("haus.sanctum.mlx")
    proxy.replies = [(503, {"error": "loading"})]
    ok, said = haus_cmd.update_rust_suite_if_needed(transport=same_suite)
    assert not ok
    assert "tail -50 ~/.sanctum/logs/sanctum-mlx.log" in said


@pytest.mark.usefixtures("quick_install")
def test_an_update_asks_again_after_an_install_without_an_answer(proxy: Proxy) -> None:
    assert runner.invoke(app, ["haus", "install"]).exit_code == 1
    state = haus_cmd.load_rust_state()
    model = haus_cmd.Path(state["model_dir"])
    model.mkdir(parents=True)
    (model / "model.safetensors").touch()
    release = {
        "rust_tag": state["release_tag"],
        "rust_url": f"{RELEASES}/{state['release_tag']}/s.tar.gz",
        "rust_sha256": state["tar_sha256"],
    }
    feed = httpx.MockTransport(lambda _r: httpx.Response(200, json=release))

    ok, said = haus_cmd.update_rust_suite_if_needed(transport=feed)
    assert not ok
    assert "But the local brain does not answer" in said
    assert "tail -50 ~/.sanctum/logs/sanctum-mlx.log" in said

    proxy.replies = [(200, WORDS)]
    ok, said = haus_cmd.update_rust_suite_if_needed(transport=feed)
    assert ok
    assert "The local brain answered" in said
    proxy.asked.clear()
    assert haus_cmd.update_rust_suite_if_needed(transport=feed)[0]
    assert proxy.asked == []


def test_an_update_leaves_a_stopped_sanctum_stopped(
    proxy: Proxy, launchd: set[str], same_suite: httpx.MockTransport
) -> None:
    launchd.clear()  # `sanctum haus stop`
    ok, said = haus_cmd.update_rust_suite_if_needed(transport=same_suite)
    assert (ok, said) == (True, "already up-to-date (rust-v99.0.0)")
    assert (launchd, proxy.asked) == (set(), [])


@pytest.fixture
def old_dragon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dragon_cmd, "_download_and_verify_bundle", lambda *_a, **_k: "b" * 64)
    old = {"release_tag": "dragon-3", "zip_sha256": "old", "runtime": "sanctum-mlx-rust"}
    dragon_cmd.save_manifest(old)


@pytest.mark.usefixtures("old_dragon", "launchd")
def test_a_dragon_update_asks_the_brain(proxy: Proxy, feed: httpx.MockTransport) -> None:
    ok, message = dragon_cmd.update_dragon_if_needed(transport=feed)
    assert not ok, message
    assert "does not answer" in message
    dragon_cmd.save_manifest({**dragon_cmd.load_manifest(), "release_tag": "dragon-3"})
    dragon_cmd.save_manifest({**dragon_cmd.load_manifest(), "zip_sha256": "old"})
    proxy.replies = [(200, WORDS)]
    ok, message = dragon_cmd.update_dragon_if_needed(transport=feed)
    assert ok, message
    assert "upgraded dragon-3 -> dragon-99 (Rust sanctum-mlx restarted)" in message


@pytest.mark.usefixtures("old_dragon")
@pytest.mark.parametrize("who", ["user", "macos"])
def test_a_dragon_update_does_not_wait_for_a_brain_that_is_away(
    who: str,
    proxy: Proxy,
    feed: httpx.MockTransport,
    launchd: set[str],
    clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It waited 5 minutes for a brain that the user had stopped, and then named a fault."""
    launchd.discard("haus.sanctum.mlx")
    if who == "user":
        agent.save_stopped({"haus.sanctum.mlx"})
    monkeypatch.setattr(upkeep, "restart", lambda names: dict.fromkeys(names, upkeep.STOPPED))
    ok, message = dragon_cmd.update_dragon_if_needed(transport=feed)
    assert message.startswith("upgraded dragon-3 -> dragon-99. ")
    assert "`sanctum haus start`" in message
    assert ok is (who == "user"), message
    assert ("macOS did not start haus.sanctum.mlx" in message) is (who == "macos")
    assert proxy.asked == [] == clock


@pytest.mark.usefixtures("old_dragon")
def test_a_dragon_update_does_not_wait_for_a_proxy_that_the_user_stopped(
    proxy: Proxy, feed: httpx.MockTransport, launchd: set[str], clock: list[float]
) -> None:
    launchd.discard("haus.sanctum.proxyd")
    agent.save_stopped({"haus.sanctum.proxyd"})
    ok, message = dragon_cmd.update_dragon_if_needed(transport=feed)
    assert ok, message
    assert "nobody to ask" in message
    assert proxy.asked == [] == clock


@pytest.mark.usefixtures("old_dragon", "launchd")
def test_a_dragon_update_says_when_macos_does_not_restart_the_brain(
    proxy: Proxy, feed: httpx.MockTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old Dragon ran on, and the update said that all is well."""
    monkeypatch.setattr(upkeep, "restart", lambda names: dict.fromkeys(names, "no permission"))
    ok, message = dragon_cmd.update_dragon_if_needed(transport=feed)
    assert not ok
    assert message.endswith("but macOS did not restart the brain: no permission")
    assert proxy.asked == []


@pytest.mark.usefixtures("launchd")
@pytest.mark.parametrize("part", ["suite", "dragon"])
def test_an_update_says_that_the_first_answer_can_take_minutes(
    part: str,
    feed: httpx.MockTransport,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """It waits up to 5 minutes, and a program that says nothing looks broken."""
    on_screen: list[str] = []

    def wait(**_k: Any) -> brain.Answer:
        on_screen.append(capsys.readouterr().out)
        return brain.Answer(text="ready", seconds=170.0)

    monkeypatch.setattr(brain, "wait_for_answer", wait)
    monkeypatch.setattr(dragon_cmd, "_download_and_verify_bundle", lambda *_a, **_k: "b" * 64)
    monkeypatch.setattr(
        haus_cmd, "download_and_install_rust_suite", lambda *_a, **_k: ("a" * 64, ["sanctum-mlx"])
    )
    (tmp_path / "model").mkdir()
    (tmp_path / "model" / "model.safetensors").touch()
    haus_cmd.save_rust_state(
        {"release_tag": "rust-v1.0.0", "tar_sha256": "old", "model_dir": str(tmp_path / "model")}
    )
    dragon_cmd.save_manifest(
        {"release_tag": "dragon-3", "zip_sha256": "old", "runtime": "sanctum-mlx-rust"}
    )
    if part == "suite":
        ok, message = haus_cmd.update_rust_suite_if_needed(transport=feed)
    else:
        ok, message = dragon_cmd.update_dragon_if_needed(transport=feed)
    assert ok, message
    assert len(on_screen) == 1
    assert "can take some minutes" in on_screen[0]


def test_doctor_asks_the_brain_and_not_the_list_of_models(proxy: Proxy) -> None:
    """The proxy sends ``/v1/models`` to Anthropic. `sanctum doctor` got a 401 from there, and
    called the brain of each normal install failed."""
    provider = make_provider("mlx_local", config.CliConfig().providers)
    proxy.replies = [(200, WORDS)]
    snap = provider.health()
    assert (snap.ok, snap.detail) == (True, None)
    assert snap.latency_ms is not None
    assert [asked["body"]["model"] for asked in proxy.asked] == [brain.MODEL]
    assert proxy.asked[0]["headers"]["x-sanctum-no-fallback"] == "1"

    proxy.replies = [(503, {"error": "the model is still loading"})]
    snap = provider.health()
    assert not snap.ok
    assert "HTTP 503" in str(snap.detail)
    provider.close()


def test_the_look_at_the_proxy_stays_on_this_mac(
    monkeypatch: pytest.MonkeyPatch, proxy: Proxy
) -> None:
    asked: list[str] = []
    monkeypatch.setattr(st, "_tcp_reachable", lambda *_a: True)
    monkeypatch.setattr(
        st.urllib.request, "urlopen", lambda req, **_k: asked.append(req.full_url)
    )
    assert st.probe_proxyd().passed
    assert [url.rsplit("/", 1)[1] for url in asked] == ["health"]
