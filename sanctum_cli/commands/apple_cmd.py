"""``sanctum apple`` CLI toolkit for Apple Developer, APNs, and SanctumScreen."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from sanctum_cli import apple_dev
from sanctum_cli.errors import LocalError, SanctumError, UserError

apple_app = typer.Typer(
    help="Apple Developer, iOS provisioning, App Store Connect API, APNs, and SanctumScreen toolkit."
)
asc_app = typer.Typer(help="App Store Connect REST API v1 helpers (bundle IDs, devices, auth).")
apns_app = typer.Typer(help="Apple Push Notification (APNs) key install and live canary checks.")
st_app = typer.Typer(help="Build, sign, install, and pair the SanctumScreen iOS app.")
certs_app = typer.Typer(
    help="Inspect and frictionlessly renew Apple Development and Developer ID signing certificates."
)

apple_app.add_typer(asc_app, name="asc")
apple_app.add_typer(apns_app, name="apns")
apple_app.add_typer(st_app, name="screen-time")
apple_app.add_typer(certs_app, name="certs")

console = Console()
err_console = Console(stderr=True)


def _fail(exc: SanctumError) -> None:
    err_console.print(f"[red]error:[/red] {exc.message}")
    if exc.fix:
        err_console.print(f"[yellow]fix:[/yellow] {exc.fix}")
    raise typer.Exit(code=int(exc.exit_code)) from exc


@apple_app.command("doctor", help="Audit Xcode signing, provisioning, notarytool, ASC API, and APNs.")
def doctor_cmd(
    base_url: Annotated[
        str, typer.Option("--base-url", help="Force Flow URL.")
    ] = apple_dev.DEFAULT_FORCE_FLOW_URL,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        report = apple_dev.collect_doctor_report(base_url=base_url)
    except SanctumError as exc:
        _fail(exc)
        return

    if json_output:
        typer.echo(json.dumps(report, indent=2))
        return

    table = Table(title="Sanctum Apple Developer Doctor")
    table.add_column("#", justify="right")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")

    identities = report["signing_identities"]
    has_dev = any(i["kind"] == "apple_development" for i in identities)
    has_dev_id = any(i["kind"] == "developer_id" for i in identities)
    prof = report["provisioning_profiles"]
    notary = report["notary"]
    asc = report["asc_api"]
    apns = report["apns"]
    devs = report["physical_devices"]

    rows: list[tuple[str, str, str]] = [
        ("Xcode Team", "OK" if report["team_id"] else "MISSING", str(report["team_id"] or "unset")),
        (
            "Signing Certs",
            "OK" if (has_dev and has_dev_id) else "PARTIAL",
            f"AppleDev={has_dev}, DevID={has_dev_id} ({len(identities)} total)",
        ),
        (
            "SanctumScreen Profiles",
            "OK" if prof["all_5_targets_ready"] else "NEEDS_BUILD",
            f"{prof['sanctum_screen_targets']}/5 targets provisioned with FamilyControls",
        ),
        (
            "Notarytool",
            "OK" if notary["ready"] else "WARN",
            f"profile={notary['profile']} ({notary['detail']})",
        ),
        (
            "ASC API v1",
            "OK" if asc["configured"] else "OPTIONAL",
            f"status={asc['status']} key={asc['key_id'] or 'none'}",
        ),
        (
            "APNs Push",
            "OK" if apns["engine_configured"] else "NEEDS_P8",
            f"engine={apns['engine_status']} paired={len(apns['paired_devices'])}",
        ),
        (
            "Physical Devices",
            "OK" if devs else "NONE_PLUGGED",
            ", ".join(f"{d['name']} ({d['model']})" for d in devs) or "Connect iPhone over USB",
        ),
    ]
    for idx, (label, status_str, detail) in enumerate(rows, start=1):
        table.add_row(str(idx), label, status_str, detail)
    console.print(table)


@apple_app.command("devices", help="List physical Apple devices visible to xcrun devicectl.")
def devices_cmd(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    devices = apple_dev.list_ios_devices()
    if json_output:
        typer.echo(json.dumps([d.__dict__ for d in devices], indent=2))
        return
    if not devices:
        console.print("No physical Apple devices connected.")
        return
    table = Table(title="Connected Apple Devices")
    table.add_column("#", justify="right")
    table.add_column("Name")
    table.add_column("Model")
    table.add_column("UDID")
    table.add_column("State")
    for idx, dev in enumerate(devices, start=1):
        table.add_row(str(idx), dev.name, dev.model, dev.udid, dev.state)
    console.print(table)


@apple_app.command("profiles", help="Inspect local Xcode provisioning profiles and entitlements.")
def profiles_cmd(
    filter_text: Annotated[
        str | None, typer.Option("--filter", help="Substring filter on App ID.")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    profiles = apple_dev.inspect_provisioning_profiles()
    if filter_text:
        profiles = [p for p in profiles if filter_text in p.app_id or filter_text in p.name]
    if json_output:
        typer.echo(json.dumps([p.__dict__ for p in profiles], indent=2))
        return
    table = Table(title="Xcode Provisioning Profiles")
    table.add_column("#", justify="right")
    table.add_column("App ID")
    table.add_column("FamilyControls")
    table.add_column("APNs")
    table.add_column("Devices", justify="right")
    for idx, p in enumerate(profiles, start=1):
        table.add_row(
            str(idx),
            p.app_id,
            "yes" if p.family_controls else "no",
            p.aps_environment or "none",
            str(p.device_count),
        )
    console.print(table)


# ── ASC API v1 subcommands ────────────────────────────────────────────


@asc_app.command("setup", help="Save App Store Connect API .p8 credentials (mode 0600).")
def asc_setup_cmd(
    issuer_id: Annotated[str, typer.Option("--issuer-id", help="App Store Connect Issuer UUID.")],
    key_id: Annotated[str, typer.Option("--key-id", help="10-char API Key ID.")],
    p8: Annotated[Path, typer.Option("--p8", help="Path to AuthKey_<ID>.p8.")],
    team_id: Annotated[str | None, typer.Option("--team-id", help="Apple Team ID.")] = None,
) -> None:
    try:
        cfg = apple_dev.save_asc_config(
            issuer_id=issuer_id, key_id=key_id, p8_path=p8, team_id=team_id
        )
    except SanctumError as exc:
        _fail(exc)
        return
    console.print(f"Saved ASC API config for key {cfg.key_id} (team {cfg.team_id or 'unset'}).")


def _require_asc() -> apple_dev.AscConfig:
    cfg, err = apple_dev.load_asc_config()
    if cfg is None:
        raise UserError(
            f"App Store Connect API not ready ({err}).",
            fix="Run: sanctum apple asc setup --issuer-id <UUID> --key-id <ID> --p8 <path>",
        )
    return cfg


@asc_app.command("bundles", help="List or create Bundle IDs and enable capabilities via ASC API.")
def asc_bundles_cmd(
    create: Annotated[
        str | None, typer.Option("--create", help="Create or ensure this Bundle ID.")
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Display name for --create.")] = None,
    enable_cap: Annotated[
        str | None,
        typer.Option("--enable-cap", help="Capability to enable (e.g. FAMILY_CONTROLS)."),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        cfg = _require_asc()
        if create:
            bundle = apple_dev.asc_ensure_bundle(cfg, create, name or create)
            cap_res: dict[str, Any] | None = None
            if enable_cap and bundle.get("id"):
                cap_res = apple_dev.asc_enable_capability(cfg, str(bundle["id"]), enable_cap)
            out: dict[str, Any] = {"bundle": bundle}
            if cap_res is not None:
                out["capability"] = cap_res
            typer.echo(json.dumps(out, indent=2))
            return
        bundles = apple_dev.asc_list_bundles(cfg)
    except SanctumError as exc:
        _fail(exc)
        return

    if json_output:
        typer.echo(json.dumps(bundles, indent=2))
        return
    table = Table(title="App Store Connect Bundle IDs")
    table.add_column("#", justify="right")
    table.add_column("ID")
    table.add_column("Identifier")
    table.add_column("Platform")
    for idx, b in enumerate(bundles, start=1):
        attrs = b.get("attributes") or {}
        table.add_row(
            str(idx),
            str(b.get("id") or ""),
            str(attrs.get("identifier") or ""),
            str(attrs.get("platform") or ""),
        )
    console.print(table)


@asc_app.command("devices", help="List or register Apple test device UDIDs via ASC API.")
def asc_devices_cmd(
    register_udid: Annotated[
        str | None, typer.Option("--register-udid", help="Register this device UDID.")
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Device display name.")] = None,
    platform: Annotated[str, typer.Option("--platform", help="IOS or MAC_OS.")] = "IOS",
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        cfg = _require_asc()
        if register_udid:
            if not name:
                raise UserError("--name is required with --register-udid")
            created = apple_dev.asc_register_device(
                cfg, name=name, udid=register_udid, platform=platform
            )
            typer.echo(json.dumps(created, indent=2))
            return
        devs = apple_dev.asc_list_devices(cfg)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(devs, indent=2))
        return
    table = Table(title="Registered Portal Devices")
    table.add_column("#", justify="right")
    table.add_column("Name")
    table.add_column("UDID")
    table.add_column("Status")
    for idx, d in enumerate(devs, start=1):
        attrs = d.get("attributes") or {}
        table.add_row(
            str(idx),
            str(attrs.get("name") or ""),
            str(attrs.get("udid") or ""),
            str(attrs.get("status") or ""),
        )
    console.print(table)


# ── APNs subcommands ──────────────────────────────────────────────────


@apns_app.command("setup", help="Validate, live-verify with Apple APNs, and install a .p8 key.")
def apns_setup_cmd(
    key_id: Annotated[
        str | None,
        typer.Option("--key-id", help="10-char APNs Key ID (auto-inferred from AuthKey_<ID>.p8)."),
    ] = None,
    p8: Annotated[
        Path | None,
        typer.Option("--p8", help="Path to AuthKey_<ID>.p8 (defaults to newest in ~/Downloads)."),
    ] = None,
    team_id: Annotated[
        str | None, typer.Option("--team-id", help="10-char Apple Team ID (auto-detected).")
    ] = None,
    bundle_id: Annotated[
        str, typer.Option("--bundle-id", help="iOS app bundle identifier.")
    ] = apple_dev.DEFAULT_BUNDLE_ID,
    env: Annotated[
        str, typer.Option("--env", help="Default APNs env: development or production.")
    ] = "development",
    verify: Annotated[
        bool, typer.Option("--verify/--no-verify", help="Verify JWT directly against Apple APNs.")
    ] = True,
    move: Annotated[
        bool,
        typer.Option("--move/--keep-source", help="Delete source .p8 after Vault install."),
    ] = False,
    base_url: Annotated[
        str, typer.Option("--base-url", help="Force Flow URL.")
    ] = apple_dev.DEFAULT_FORCE_FLOW_URL,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = apple_dev.install_apns_key(
            p8_path=p8,
            key_id=key_id,
            team_id=team_id,
            bundle_id=bundle_id,
            default_env=env,
            verify_live=verify,
            remove_source=move,
            base_url=base_url,
        )
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res.__dict__, indent=2))
        return
    console.print(
        f"Installed APNs key {res.key_id} (team {res.team_id}, env {res.default_env}, "
        f"apple_verified={res.apns_verified}, source_removed={res.source_removed}) "
        f"-> {res.config_path}; Force Flow status: {res.engine_status}"
    )


@apns_app.command("status", help="Show live /screen/apple APNs and paired iOS canary status.")
def apns_status_cmd(
    base_url: Annotated[
        str, typer.Option("--base-url", help="Force Flow URL.")
    ] = apple_dev.DEFAULT_FORCE_FLOW_URL,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        data = apple_dev.screen_time_apple_status(base_url=base_url)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return
    console.print(
        f"APNs configured={data.get('apns_configured')} status={data.get('apns_status')}"
    )
    devs = data.get("devices") or []
    if not devs:
        console.print("No paired iOS devices yet.")
        return
    table = Table(title="Paired SanctumScreen Devices")
    table.add_column("#", justify="right")
    table.add_column("Device")
    table.add_column("Auth")
    table.add_column("Shield")
    table.add_column("Canary")
    for idx, d in enumerate(devs, start=1):
        canary = d.get("canary") or {}
        table.add_row(
            str(idx),
            str(d.get("device") or ""),
            str(d.get("authorization") or "unknown"),
            f"want={d.get('shield')} got={d.get('shielded')}",
            str(canary.get("status") or "unknown"),
        )
    console.print(table)


@apns_app.command(
    "test-push", help="Send a signed push directive and verify closed-loop canary ack."
)
def apns_test_push_cmd(
    device: Annotated[str, typer.Argument(help="Paired iOS device slug (e.g. kid-iphone).")],
    action: Annotated[str, typer.Option("--action", help="lock or allow.")] = "lock",
    minutes: Annotated[int, typer.Option("--minutes", help="Expiry minutes for lock.")] = 2,
    wait: Annotated[
        int, typer.Option("--wait", help="Seconds to wait for closed-loop confirmation (0 skips).")
    ] = 20,
    base_url: Annotated[
        str, typer.Option("--base-url", help="Force Flow URL.")
    ] = apple_dev.DEFAULT_FORCE_FLOW_URL,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        pushed = apple_dev.screen_time_push(
            device, action=action, minutes=minutes, base_url=base_url
        )
        push_id = (pushed.get("result") or {}).get("push_id")
        confirmed: dict[str, Any] | None = None
        if wait > 0 and (pushed.get("result") or {}).get("status") == "sent":
            confirmed = apple_dev.wait_for_canary_confirm(
                device, push_id, timeout_s=wait, base_url=base_url
            )
    except SanctumError as exc:
        _fail(exc)
        return
    out = {"push": pushed, "canary_after": confirmed}
    if json_output:
        typer.echo(json.dumps(out, indent=2))
        return
    res = pushed.get("result") or {}
    console.print(
        f"Push {res.get('status')} (id={push_id or 'none'}, reason={res.get('reason') or 'ok'})"
    )
    if confirmed:
        canary = confirmed.get("canary") or {}
        console.print(
            f"Canary: {canary.get('status')} (source={confirmed.get('last_source')}, "
            f"shielded={confirmed.get('shielded')})"
        )


# ── SanctumScreen iOS build / install / pair ──────────────────────────


@st_app.command("build", help="Build and sign SanctumScreen from a clean scratch copy.")
def st_build_cmd(
    mode: Annotated[
        str, typer.Option("--mode", help="device, device-unsigned, or sim.")
    ] = "device",
    team_id: Annotated[
        str | None, typer.Option("--team-id", help="Apple Team ID (auto-detected).")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        res = apple_dev.build_sanctum_screen(mode=mode, team_id=team_id)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(res, indent=2))
        return
    console.print(
        f"Built {res['app_path']} (mode={res['mode']}, team={res['team_id']}, "
        f"signed_valid={res['signed_valid']})"
    )


@st_app.command(
    "install", help="Build signed arm64 SanctumScreen, install onto USB iPhone, and mint pair code."
)
def st_install_cmd(
    udid: Annotated[
        str | None, typer.Option("--udid", help="Target iPhone UDID (auto-detects single iPhone).")
    ] = None,
    device: Annotated[
        str | None,
        typer.Option("--device", help="Force Flow device slug to mint a pairing code for."),
    ] = None,
    team_id: Annotated[
        str | None, typer.Option("--team-id", help="Apple Team ID (auto-detected).")
    ] = None,
    pair: Annotated[
        bool, typer.Option("--pair/--no-pair", help="Mint a fresh Force Flow pairing code.")
    ] = True,
    base_url: Annotated[
        str, typer.Option("--base-url", help="Force Flow URL.")
    ] = apple_dev.DEFAULT_FORCE_FLOW_URL,
) -> None:
    try:
        target_udid = udid
        if not target_udid:
            iphones = [
                d for d in apple_dev.list_ios_devices() if "iphone" in d.model.lower()
            ]
            if len(iphones) != 1:
                names = ", ".join(f"{d.name} ({d.udid})" for d in iphones) or "none"
                raise LocalError(
                    f"Expected 1 connected iPhone, found {len(iphones)}: {names}",
                    fix="Plug in the iPhone over USB or pass --udid <UDID>.",
                )
            target_udid = iphones[0].udid

        built = apple_dev.build_sanctum_screen(mode="device", team_id=team_id)
        apple_dev.install_ios_app(Path(built["app_path"]), target_udid)
        console.print(f"Installed SanctumScreen onto {target_udid}.")
        if pair and device:
            paired = apple_dev.screen_time_pair(device, base_url=base_url)
            console.print(
                f"Pairing code for {paired.get('device')}: {paired.get('pairing_code')} "
                f"(valid {paired.get('expires_in')}s)"
            )
        elif pair:
            console.print("Next: run `sanctum apple screen-time pair <device>` to mint a pairing code.")
    except SanctumError as exc:
        _fail(exc)


@st_app.command("pair", help="Mint a single-use pairing code for a SanctumScreen iOS device.")
def st_pair_cmd(
    device: Annotated[str, typer.Argument(help="Force Flow device slug (e.g. kid-iphone).")],
    base_url: Annotated[
        str, typer.Option("--base-url", help="Force Flow URL.")
    ] = apple_dev.DEFAULT_FORCE_FLOW_URL,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        paired = apple_dev.screen_time_pair(device, base_url=base_url)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(paired, indent=2))
        return
    console.print(
        f"Device: {paired.get('device')} | Pairing code: {paired.get('pairing_code')} "
        f"(expires in {paired.get('expires_in')}s)"
    )


# ── Code-signing certificate posture & zero-TCC renewal (S-23) ────────


def _print_cert_posture(posture: dict[str, Any]) -> None:
    gate_str = "PASS" if posture["single_developer_id_ok"] else "FAIL"
    ren_str = "YES" if posture["renewed_ok"] else "NO"
    console.print(
        f"Apple Signing Posture ({posture['checked_at']}) | team={posture['team_id'] or 'unset'} | "
        f"single_dev_id={gate_str} | renewed={ren_str} (min_days={posture['min_days']})"
    )
    identities = posture["identities"]
    if not identities:
        console.print("No valid code-signing identities found in login Keychain.")
        return
    table = Table(title="Keychain Code-Signing Identities")
    table.add_column("#", justify="right")
    table.add_column("SHA-1")
    table.add_column("Kind")
    table.add_column("Expires (UTC)")
    table.add_column("Identity")
    for idx, item in enumerate(identities, start=1):
        days = f"{item['days_left']}d" if item["days_left"] is not None else "?d"
        exp = f"{item['not_after'] or 'unknown'} ({days})"
        table.add_row(str(idx), str(item["sha1"])[:10], str(item["kind"]), exp, str(item["name"]))
    console.print(table)


@certs_app.command("status", help="Inspect Keychain code-signing expiry runway and single-DevID gate.")
def certs_status_cmd(
    team_id: Annotated[
        str | None, typer.Option("--team-id", help="Apple Team ID (auto-detected).")
    ] = None,
    min_days: Annotated[
        int, typer.Option("--min-days", help="Minimum days remaining required for renewed status.")
    ] = 90,
    verify_renewed: Annotated[
        bool,
        typer.Option("--verify-renewed", help="Exit non-zero unless both certs exceed --min-days."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    try:
        posture = apple_dev.collect_signing_cert_posture(team_id=team_id, min_days=min_days)
    except SanctumError as exc:
        _fail(exc)
        return
    if json_output:
        typer.echo(json.dumps(posture, indent=2))
    else:
        _print_cert_posture(posture)
    if verify_renewed and not posture["renewed_ok"]:
        raise typer.Exit(code=1)


@certs_app.command(
    "renew",
    help="Frictionlessly renew Apple Development + Developer ID certs (ASC API + Door 1 browser).",
)
def certs_renew_cmd(
    team_id: Annotated[
        str | None, typer.Option("--team-id", help="Apple Team ID (auto-detected).")
    ] = None,
    min_days: Annotated[
        int, typer.Option("--min-days", help="Renew certificates with <= this many days left.")
    ] = 90,
    email: Annotated[
        str | None, typer.Option("--email", help="CSR email (defaults to Xcode Apple ID).")
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="CSR Common Name (defaults to your macOS user).")
    ] = None,
    persist: Annotated[
        bool,
        typer.Option(
            "--persist/--ephemeral",
            help="Persist isolated apple-dev Portal Browser profile in 0700 dir (default: persist).",
        ),
    ] = True,
    retire_expiring: Annotated[
        bool,
        typer.Option(
            "--retire-expiring/--keep-expiring",
            help="Delete replaced expiring Developer ID cert from login Keychain (never revokes on Apple).",
        ),
    ] = True,
    timeout: Annotated[
        int, typer.Option("--timeout", help="Seconds to wait for Apple Developer sign-in.")
    ] = 300,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
) -> None:
    def _progress(msg: str) -> None:
        if not json_output:
            err_console.print(f"[cyan]sanctum apple certs:[/cyan] {msg}")

    try:
        result = apple_dev.renew_apple_signing_certificates(
            team_id=team_id,
            min_days=min_days,
            email=email,
            common_name=name,
            persist_browser=persist,
            retire_expiring=retire_expiring,
            login_timeout_s=timeout,
            on_progress=_progress,
        )
    except SanctumError as exc:
        _fail(exc)
        return

    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        for m in result["minted"]:
            console.print(f"Minted and verified {m['kind']} ({m['sha1'][:10]}) via {m['via']}.")
        for r_sha in result["retired_local_sha1s"]:
            console.print(f"Retired expiring local Keychain Developer ID ({r_sha[:10]}).")
        _print_cert_posture(result["posture"])
    if not result["ok"]:
        raise typer.Exit(code=1)
