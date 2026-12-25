"""BridgeClient — HMAC signing + HTTP layer."""

from __future__ import annotations

import hashlib
import hmac
from unittest.mock import patch

import httpx
import pytest
import respx

from sanctum_cli.bridge_client import (
    BridgeClient,
    BridgeCreds,
    base_url_from_env,
    encode_file,
)
from sanctum_cli.errors import NetworkError, ProviderError, UserError

CREDS = BridgeCreds(
    cf_access_id="cfid.access",
    cf_access_secret="cfsecret-x",
    hmac_secret="hmac-secret-deadbeef",
)


def _client_with(http: httpx.Client) -> BridgeClient:
    return BridgeClient(CREDS, base_url="https://bridge.test", http=http)


# ---------------------------------------------------------------- signing


def test_sign_includes_all_required_headers():
    c = BridgeClient(CREDS, base_url="https://bridge.test")
    h = c._sign(method="GET", path="/_manifest", body=b"")
    for name in (
        "User-Agent",
        "CF-Access-Client-Id",
        "CF-Access-Client-Secret",
        "Authorization",
        "X-Sanctum-Module",
        "X-Sanctum-Timestamp",
        "X-Sanctum-Nonce",
        "X-Sanctum-Signature",
    ):
        assert name in h, f"missing header {name!r}"
    assert h["Authorization"] == "SanctumHMAC v1"
    assert h["X-Sanctum-Module"] == "sharepoint"


def test_sign_signature_matches_canonical_string():
    c = BridgeClient(CREDS, base_url="https://bridge.test")
    body = b'{"hello":"world"}'
    h = c._sign(method="POST", path="/sharepoint/upload", body=body)
    expected = hmac.new(
        CREDS.hmac_secret.encode(),
        f"{h['X-Sanctum-Timestamp']}\n{h['X-Sanctum-Nonce']}\nPOST\n"
        f"/sharepoint/upload\n{hashlib.sha256(body).hexdigest()}".encode(),
        hashlib.sha256,
    ).hexdigest()
    assert h["X-Sanctum-Signature"] == expected


def test_signed_nonces_differ_across_calls():
    c = BridgeClient(CREDS, base_url="https://bridge.test")
    a = c._sign(method="GET", path="/_health", body=b"")
    b = c._sign(method="GET", path="/_health", body=b"")
    assert a["X-Sanctum-Nonce"] != b["X-Sanctum-Nonce"]


# ----------------------------------------------------------------- health


@respx.mock
def test_health_returns_payload():
    route = respx.get("https://bridge.test/_health").mock(
        return_value=httpx.Response(200, json={"ok": True, "version": "0.1.0"})
    )
    with httpx.Client() as http:
        c = _client_with(http)
        out = c.health()
    assert route.called
    assert out["ok"] is True


# --------------------------------------------------------------- manifest


@respx.mock
def test_manifest_returns_modules_list():
    respx.get("https://bridge.test/_manifest").mock(
        return_value=httpx.Response(200, json={"modules": [{"name": "sharepoint"}]})
    )
    with httpx.Client() as http:
        c = _client_with(http)
        m = c.manifest()
    assert m["modules"][0]["name"] == "sharepoint"


# ----------------------------------------------------------------- upload


@respx.mock
def test_upload_sends_canonical_payload_and_returns_response():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "drive_item_id": "item-x",
                "web_url": "https://sp/Y",
                "version": 1,
                "etag": "1",
                "metadata_applied": True,
            },
        )

    respx.post("https://bridge.test/sharepoint/upload").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.upload(
            folder_path="Projects/X",
            filename="memo.txt",
            content_b64="aGVsbG8=",
            metadata={"doc_type": "report"},
            create_folder_if_missing=True,
            if_exists="version",
        )
    assert res["drive_item_id"] == "item-x"
    body = captured["body"]
    assert b'"folder_path":"Projects/X"' in body
    assert b'"filename":"memo.txt"' in body
    assert b'"if_exists":"version"' in body
    assert captured["headers"]["x-sanctum-module"] == "sharepoint"


# --------------------------------------------------------------- children


@respx.mock
def test_children_sends_path_and_returns_listing():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(
            200,
            json={
                "children": [
                    {
                        "name": "Memos",
                        "drive_item_id": "F1",
                        "is_folder": True,
                        "is_file": False,
                        "size": 0,
                        "web_url": "https://sp/Memos",
                        "last_modified": "2026-05-01T00:00:00Z",
                        "child_count": 4,
                    }
                ],
                "truncated": False,
            },
        )

    respx.post("https://bridge.test/sharepoint/children").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.children("Projects/Example")
    assert res["truncated"] is False
    assert res["children"][0]["name"] == "Memos"
    assert b'"path":"Projects/Example"' in captured["body"]


# --------------------------------------------------------------- download


@respx.mock
def test_download_sends_path_and_extract_flag_default_false():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(
            200,
            json={
                "content_b64": "aGVsbG8=",
                "size": 5,
                "content_type": "text/plain",
                "extracted": False,
                "text": None,
            },
        )

    respx.post("https://bridge.test/sharepoint/download").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.download("Projects/Example/memo.txt")
    assert res["content_b64"] == "aGVsbG8="
    assert res["extracted"] is False
    assert b'"path":"Projects/Example/memo.txt"' in captured["body"]
    assert b'"extract_text":false' in captured["body"]


@respx.mock
def test_download_extract_text_sets_flag_true():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(
            200,
            json={
                "content_b64": "UEs=",
                "size": 2,
                "content_type": "application/pdf",
                "extracted": True,
                "text": "extracted body",
            },
        )

    respx.post("https://bridge.test/sharepoint/download").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.download("Projects/notes.pdf", extract_text=True)
    assert res["extracted"] is True
    assert res["text"] == "extracted body"
    assert b'"extract_text":true' in captured["body"]


# ----------------------------------------------------------------- rename


@respx.mock
def test_rename_sends_path_and_new_name_and_returns_item():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "drive_item_id": "item-x",
                "web_url": "https://sp/renamed",
                "name": "report.docx",
            },
        )

    respx.post("https://bridge.test/sharepoint/rename").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.rename("Projects/Example/memo.docx", "report.docx")
    assert res["drive_item_id"] == "item-x"
    assert res["name"] == "report.docx"
    body = captured["body"]
    assert b'"path":"Projects/Example/memo.docx"' in body
    assert b'"new_name":"report.docx"' in body
    assert captured["headers"]["x-sanctum-module"] == "sharepoint"


@respx.mock
def test_rename_403_destination_not_allowed_raises_provider_error_with_fix():
    respx.post("https://bridge.test/sharepoint/rename").mock(
        return_value=httpx.Response(
            403, json={"error": "destination_not_allowed", "path": "Random/X/memo.docx"}
        )
    )
    with httpx.Client() as http:
        c = _client_with(http)
        with pytest.raises(ProviderError) as exc:
            c.rename("Random/X/memo.docx", "new.docx")
    assert "403" in exc.value.message
    assert "allowlist" in (exc.value.fix or "")


@respx.mock
def test_rename_400_invalid_argument_raises_provider_error():
    respx.post("https://bridge.test/sharepoint/rename").mock(
        return_value=httpx.Response(
            400, json={"error": "invalid_argument", "detail": "new_name must be a bare name"}
        )
    )
    with httpx.Client() as http:
        c = _client_with(http)
        with pytest.raises(ProviderError) as exc:
            c.rename("Projects/memo.docx", "sub/new.docx")
    assert "400" in exc.value.message


# ----------------------------------------------------------------- search


@respx.mock
def test_search_sends_query_and_returns_results():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "name": "Example",
                        "drive_item_id": "F1",
                        "is_folder": True,
                        "is_file": False,
                        "size": 0,
                        "web_url": "https://sp/Example",
                        "parent_path": "Projects",
                    }
                ],
                "truncated": False,
            },
        )

    respx.post("https://bridge.test/sharepoint/search").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.search("Example")
    assert res["truncated"] is False
    assert res["results"][0]["name"] == "Example"
    body = captured["body"]
    assert b'"query":"Example"' in body
    # Whole-drive search → folder_path is null on the wire.
    assert b'"folder_path":null' in body
    assert b'"top":25' in body


@respx.mock
def test_search_scoped_with_top_sends_folder_and_top():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(200, json={"results": [], "truncated": True})

    respx.post("https://bridge.test/sharepoint/search").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.search("memo", folder_path="Projects/Example", top=5)
    assert res["truncated"] is True
    body = captured["body"]
    assert b'"folder_path":"Projects/Example"' in body
    assert b'"top":5' in body


# ----------------------------------------------------------------- delete


@respx.mock
def test_delete_sends_path_and_returns_confirmation():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        captured["headers"] = dict(request.headers)
        return httpx.Response(200, json={"deleted": True, "path": "Projects/Example/old.docx"})

    respx.post("https://bridge.test/sharepoint/delete").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.delete("Projects/Example/old.docx")
    assert res["deleted"] is True
    assert res["path"] == "Projects/Example/old.docx"
    assert b'"path":"Projects/Example/old.docx"' in captured["body"]
    assert captured["headers"]["x-sanctum-module"] == "sharepoint"


@respx.mock
def test_delete_403_destination_not_allowed_raises_provider_error_with_fix():
    respx.post("https://bridge.test/sharepoint/delete").mock(
        return_value=httpx.Response(
            403, json={"error": "destination_not_allowed", "path": "Random/X/old.docx"}
        )
    )
    with httpx.Client() as http:
        c = _client_with(http)
        with pytest.raises(ProviderError) as exc:
            c.delete("Random/X/old.docx")
    assert "403" in exc.value.message
    assert "allowlist" in (exc.value.fix or "")


# ----------------------------------------------------------------- move


@respx.mock
def test_move_sends_path_dest_and_returns_item():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(
            200,
            json={
                "drive_item_id": "src-id",
                "web_url": "https://sp/moved",
                "name": "memo.docx",
                "parent_path": "Projects/Archive",
            },
        )

    respx.post("https://bridge.test/sharepoint/move").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.move("Projects/Example/memo.docx", "Projects/Archive")
    assert res["drive_item_id"] == "src-id"
    assert res["parent_path"] == "Projects/Archive"
    body = captured["body"]
    assert b'"path":"Projects/Example/memo.docx"' in body
    assert b'"dest_folder":"Projects/Archive"' in body
    assert b'"new_name":null' in body


@respx.mock
def test_move_with_new_name_sends_name():
    captured: dict[str, object] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(
            200,
            json={
                "drive_item_id": "src-id",
                "web_url": "https://sp/moved",
                "name": "final.docx",
                "parent_path": "Projects/Archive",
            },
        )

    respx.post("https://bridge.test/sharepoint/move").mock(side_effect=handle)
    with httpx.Client() as http:
        c = _client_with(http)
        res = c.move("Projects/memo.docx", "Projects/Archive", new_name="final.docx")
    assert res["name"] == "final.docx"
    assert b'"new_name":"final.docx"' in captured["body"]


@respx.mock
def test_move_403_dest_not_allowed_raises_provider_error_with_fix():
    respx.post("https://bridge.test/sharepoint/move").mock(
        return_value=httpx.Response(
            403, json={"error": "destination_not_allowed", "path": "Random/X"}
        )
    )
    with httpx.Client() as http:
        c = _client_with(http)
        with pytest.raises(ProviderError) as exc:
            c.move("Projects/memo.docx", "Random/X")
    assert "403" in exc.value.message
    assert "allowlist" in (exc.value.fix or "")


# ------------------------------------------------------------ error mapping


@respx.mock
def test_403_destination_not_allowed_raises_provider_error_with_fix():
    respx.post("https://bridge.test/sharepoint/upload").mock(
        return_value=httpx.Response(
            403, json={"error": "destination_not_allowed", "path": "Random/X"}
        )
    )
    with httpx.Client() as http:
        c = _client_with(http)
        with pytest.raises(ProviderError) as exc:
            c.upload(
                folder_path="Random/X",
                filename="a",
                content_b64="",
                metadata={},
                create_folder_if_missing=True,
                if_exists="version",
            )
    assert "403" in exc.value.message
    assert "allowlist" in (exc.value.fix or "")


@respx.mock
def test_429_rate_limited_returns_provider_error_with_backoff_fix():
    respx.get("https://bridge.test/_manifest").mock(
        return_value=httpx.Response(429, json={"error": "rate_limited"})
    )
    with httpx.Client() as http:
        c = _client_with(http)
        with pytest.raises(ProviderError) as exc:
            c.manifest()
    assert "back off" in (exc.value.fix or "")


@respx.mock
def test_413_body_too_large_surfaces_byte_limit():
    respx.post("https://bridge.test/sharepoint/upload").mock(
        return_value=httpx.Response(
            413, json={"error": "body_too_large", "limit_bytes": 262144000}
        )
    )
    with httpx.Client() as http:
        c = _client_with(http)
        with pytest.raises(ProviderError) as exc:
            c.upload(
                folder_path="Projects/X",
                filename="big",
                content_b64="",
                metadata={},
                create_folder_if_missing=True,
                if_exists="version",
            )
    assert "262144000" in (exc.value.fix or "")


@respx.mock
def test_transport_failure_raises_network_error():
    respx.get("https://bridge.test/_manifest").mock(
        side_effect=httpx.ConnectError("nope")
    )
    with httpx.Client() as http:
        c = _client_with(http)
        with pytest.raises(NetworkError):
            c.manifest()


# ----------------------------------------------------------------- env / files


def test_base_url_from_env_strips_trailing_slash(monkeypatch, tmp_path):
    monkeypatch.setenv("SANCTUM_BRIDGE_URL", "https://bridge.staging.test/")
    assert base_url_from_env() == "https://bridge.staging.test"
    # With neither the env var nor an instance.yaml domain set, the bridge URL
    # is unconfigured and must raise: the program ships no default address.
    monkeypatch.delenv("SANCTUM_BRIDGE_URL")
    monkeypatch.setenv("SANCTUM_INSTANCE_FILE", str(tmp_path / "absent.yaml"))
    with pytest.raises(UserError):
        base_url_from_env()


def test_encode_file_round_trips(tmp_path):
    p = tmp_path / "x.txt"
    p.write_bytes(b"hello world")
    name, b64 = encode_file(p)
    assert name == "x.txt"
    import base64

    assert base64.b64decode(b64) == b"hello world"


def test_encode_file_rejects_non_files(tmp_path):
    with pytest.raises(UserError):
        encode_file(tmp_path)


def test_from_keychain_user_error_when_entry_missing():
    from sanctum_cli import keychain as kc

    with patch.object(
        kc, "read", side_effect=kc.KeychainEntryMissingError("missing")
    ), pytest.raises(UserError) as exc:
        BridgeCreds.from_keychain()
    assert "Keychain" in exc.value.message
