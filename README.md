# sanctum-cli

> What `kubectl` is to Kubernetes — for Sanctum.

One terminal binary, `sanctum`, that is the unified front door to a Sanctum host. Routes prompts to the right model (Claude / Gemini / MLX-local), walks operators through painful provisioning flows (cloud backups, OAuth, credential rotation), reports honest health across the LaunchAgent constellation, and keeps every credential in the macOS Keychain.

## Status

**v1.0.22, beta. We're looking for beta users.** Installable from the public
Homebrew tap. A person who isn't the author can go from a fresh Mac to encrypted,
verified cloud backups in minutes with a single command. Try it and tell us what
broke or what you missed: [open an issue](https://github.com/sanctum-haus/sanctum-cli/issues).

These commands are in the beta:

| Command | What it does | State |
|---|---|---|
| `sanctum status` | One-line health: backup age, disk, providers | ✅ |
| `sanctum init` | Create `~/.sanctum/instance.yaml`, or add/update its `instance:` block (name, role) in place, keeping other blocks and comments | ✅ |
| `sanctum onboard` | recipe → cloud wizard → first backup → restore canary | ✅ |
| `sanctum doctor` / `--ship` | Health probes + six-gate module ship bar | ✅ |
| `sanctum self-test` | Honest, tier-aware health check | ✅ |
| `sanctum backup` | Recipes (`family` / `operator` / `code`) over R2 / B2 / Google Drive, by hand or every day | ✅ |
| `sanctum cloud setup` | Guided cloud-backend wizard | ✅ |
| `sanctum net check / optimize / speedtest` | NAT/DMZ topology wizard + bandwidth probe | ✅ |
| `sanctum config validate` | Schema-check `instance.yaml` with a precise pointer | ✅ |
| `sanctum keychain` / `keys backup` | Inspect/rotate + export Keychain-only credentials | ✅ |
| `sanctum module` / `logs` / `update` | Module manifests, log tail, unified one-command update (CLI + Dragon + Yoda/Signal) | ✅ |
| `sanctum chat` | Ask a model a question: the local brain (`sanctum haus install`), or Claude or Gemini with your own API key (`sanctum onboard`) | ✅ |
| `sanctum dragon install / chat / update` | Install, talk to, and update the local Apple Silicon Dragon (`dragon-3` on `Arete-27B` for 32 GB+, 9B tier on 16 GB). `sanctum haus start` starts it | ✅ |
| `sanctum yoda setup / status / chat / update` | Guided Yoda on Signal (`signal-cli` + OpenClaw + `@openclaw/signal` + Dragon) | ✅ |
| `sanctum haus install / start / status / seats` | For Apple Silicon with macOS 27.3 or newer and 16 GB of memory or more: full 31-binary Rust engine suite (`sanctum-mlx`, `proxyd`, `presidio`, `castellan`, Memory Vault) + `$0` flat-rate subscription seat proxies | ✅ |
| `sanctum haus rollback` | Go back to the Rust suite from before the last update | ✅ |
| `sanctum uninstall` / `--dry-run` | Remove Sanctum, and name what stays, with its size and the command that removes it | ✅ |
| `sanctum ui` | Local zero-cloud web dashboard (`127.0.0.1:1119`): 12 Rust services, Castellan RAM gauge, `$0` seats, local Dragon/Council chat, Gold Sovereign Seal theme | ✅ |
| `sanctum bug-report` | Secret- & PII-redacted diagnostic report copied to clipboard + pre-filled GitHub issue | ✅ |
| `sanctum hive join / seal / leave / stats` | Opt-in zero-PII Hive counter + cryptographic Sovereign Seal (`Seed #1` & `Founding Circle #2–#10`) + local SVG crest | ✅ |
| `sanctum hive swarm init / serve / submit / work / status / ledger / drill` | Collective Apple Silicon GPU/RAM Compute Grid: PQ `SLH-DSA+Ed25519` signed zero-RCE work packets, Byzantine 3-node quorum, DiLoCo federated LoRA aggregation, and BitTorrent-style reciprocal GPU-second credits | ✅ |
| `sanctum hive tb5 status / bench / up / down / auto` | Thunderbolt 5 Apple Silicon Cluster Mode: pools heterogeneous Macs (e.g. 64 GB + 128 GB = 192 GB unified RAM) via `ds4` tandem (`DeepSeek-V4.1-Flash-1214`) or native Rust `sanctum-mlx` asymmetric pipeline / tensor sharding, zero-touch cable auto-dock (`sanctum hive tb5 auto on`), and safe local MLX RAM park/unpark | ✅ |
| `sanctum bench seats / run / self-test / judge / history / status` | **Needs a program that is not in the download yet.** Canonical Real-IQ & Daily-Ops LLM benchmark norm (`sanctum-iq-bench`, 20 deterministic + blind-judged tasks, `--quick` 6-task smoke, `.sha256` sidecars, trend log) | ✅ |
| `sanctum pact templates / create / list / verify / fire / pause / revoke / kill / arm` | Lean 4 gated Ulysses Pacts CLI with reversible adapters (Firewalla Bridge MAC Slow Lane with self-MAC guard, Home Assistant Green discovery) | ✅ |
| `sanctum safari open / status / ...` | Hive-aware multi-Mac Best-Screen Safari co-working over zsh-safe remote SSH | ✅ |
| `sanctum crypto audit` | Live 4-scenario post-quantum & crypto-apocalypse audit (zero-RSA PKI, `X25519MLKEM768` TLS 1.3, hybrid vs classical tailnet handshake per peer, PQ SSH, FIPS 204/205 `ML-DSA` + `SLH-DSA`, S4 PSK & at-rest checks) | ✅ |
| `sanctum linkedin export` | Zero-dependency 1st-degree LinkedIn connections -> styled `.xlsx` workbook (interactive local browser CDP or `--from-csv` `.zip`/`Connections.csv`) | ✅ |
| `sanctum browser open / upload / status / audit / clean` | Door 1 isolated Portal Browser (`0` macOS TCC grants, `180` s idle auto-close, `*.ts.net` block, fail-closed public CSR `upload`, `0600` JSONL audit) | ✅ |
| `sanctum hands status / arm / disarm / kill / audit / safari-off` | **Needs a program that is not in the download yet.** Door 2 Touch ID Accessibility broker client (`--host` exact-origin Safari lock, `safari-off` and `kill` 2am switches, `0600` JSONL audit) | ✅ |
| `sanctum apple doctor / devices / profiles / asc / apns / certs / screen-time` | Apple Developer, App Store Connect API, APNs JWT check, zero-picker `certs renew` (`Apple Development` + `Developer ID Application`), and `SanctumScreen` setup | ✅ |
| `sanctum gtm lint / pulse / audit / campaign / stunt / welcome / brief / publish` | **All but `lint` need a program that is not in the download yet.** Go-To-Market Atelier: zero-dash/zero-slop copy linter, live Hive & Lean 4 telemetry verifier, docs funnel audit, 22s constitutional sabotage demo, X OAuth `publish`, and Founding Circle Boarding Passes | ✅ |
| Sigstore release signing | Keyless OIDC cosign bundles + SLSA build provenance (`release.yml`) | ✅ |

Some commands need a **full Sanctum haus** (the Mini + Firewalla + council) and
are not part of the beta: `brainstorm`, `council`, `bridge`,
`proxy`, `agent`, `screen-time`, `devices`, `schedule`, `endocrine`. Running one
without the haus prints a short banner and exits cleanly; it never half-runs. See
[sanctum.run](https://sanctum.run) for the full setup. `sanctum code` asks Claude, so it
needs your own API key.

A satellite (`instance.role: satellite`) is not the hub: there `brainstorm`,
`council`, `endocrine` and `bridge` print the same banner, `chat` and `code` do so without
an API key of your own, and a bare
`sanctum` does not open the council chamber, even though the satellite has an
mTLS CA of its own. On a satellite that can reach the hub's council and bridge,
set `SANCTUM_HAUS_ON_SATELLITE=1` to use them.

See [`SPEC.md`](./SPEC.md) for the full design, doctrine, and roadmap.

## Install

```bash
# Recommended one-command bootstrap (Homebrew + sanctum-cli + Node.js Foundation .pkg)
curl -fsSL https://sanctum.run/install.sh | bash

# Or directly via the Homebrew tap
brew install sanctum-haus/sanctum/sanctum-cli
sanctum --version
```

`restic` is installed automatically as a hard dependency; `rclone` is optional (Google Drive).

## Quick start

One command takes a fresh Mac to verified cloud backups. It scaffolds a minimal
`~/.sanctum/instance.yaml` if you don't have one, estimates your backup size against
the cloud free tier, walks you through the cloud credentials, runs the first backup,
and proves a restore round-trips a file through the cloud:

```bash
sanctum onboard --recipe family      # or: operator | code
```

Day to day:

```bash
sanctum status                       # one-line health: backup age, disk, providers
sanctum backup run --recipe family   # run a backup now
sanctum backup schedule --on         # back up every day, and check the store every week
sanctum keys backup ~/Desktop/k.enc  # copy the backup key, then keep the file elsewhere
sanctum self-test                    # honest, tier-aware health check
sanctum doctor --ship backup         # score a module against the six ship-bar gates
sanctum link status                  # Wi-Fi link health + IDENTITY verdict (is this node quarantined?)
sanctum link optimize                # audit Wi-Fi identity; --apply pins a stable MAC (servers), --verify confirms
```

You lost your Mac? On the new one, with the copy of the key:

```bash
sanctum keys restore k.enc                    # the key and the address of your backups
sanctum backup snapshots                      # what is there, and from which Mac
sanctum backup restore latest ~/Restored      # get the files back
sanctum onboard                               # then set up the daily backup again
```

### Link Identity Guard — stay on Wi-Fi, unquarantined

A fixed-infra Mac on Wi-Fi can be fully associated yet unreachable on the LAN: macOS
re-defaults "Private Wi-Fi Address" to Rotating on every network re-join, so the node
keeps presenting a *changing* MAC — and any router that keys trust to a MAC (a DHCP
reservation, a device allow-list, a Firewalla quarantine tag) stops recognizing it. The
failure looks perfect to radio diagnostics (RSSI/BSSID are fine); it lives one layer up,
at *who the node is on the network*.

`sanctum link` detects that exact signature (router-agnostic), auto-classifies the node
(a SERVER-class node is enrolled on the home SSID; a roaming laptop keeps its private MAC),
and — with your one-click approval — enforces a **stable hardware MAC via a per-SSID
configuration profile** so macOS can't silently re-randomize it. `sanctum onboard` sets it
up automatically for fixed-infra nodes. Fail-closed, per-SSID (home only), never touches a
roaming laptop's privacy without `--force`.

## Develop

```bash
make venv && make install            # uv venv + editable install (Python 3.12)
make check                           # ruff + mypy + pytest
```

## Doctrine

Codified in `SPEC.md`. Summary:

- **Closed-loop** — every operation either completes and verifies or rolls back and reports.
- **Honest** — telemetry reflects reality. No silent partial success.
- **Bounded** — each command has a documented worst-case latency and cost.
- **Defense-in-depth** — credentials only in Keychain, never on disk.
- **Discovery-first** — no hardcoded IPs/ports/hostnames; everything via `instance.yaml` or `SANCTUM_*` env.
- **Brevity by default** — `sanctum` with no args returns a one-liner.
- **Python now, Rust later** — Python prototype, Rust dispatcher port at v1.0+.

## Layout

```
sanctum_cli/
├── cli.py            # Typer entry
├── config.py         # pydantic schema + loader
├── discovery.py      # env > config > default
├── keychain.py       # macOS Keychain wrapper
├── telemetry.py      # JSONL append-only emitter
├── router.py         # pure routing function
├── errors.py         # exit-code taxonomy
├── commands/         # one module per subcommand
│   ├── status.py
│   └── config_cmd.py
├── providers/        # ABC + concrete impls (v0.2)
│   └── base.py
├── tui/              # reserved for future rich-based UI helpers
└── backends/         # cloud-backup backends + rich-prompt wizards
```

## Configuration

`sanctum-cli` reads `~/.sanctum/instance.yaml` (or `$SANCTUM_INSTANCE_FILE`). The file needs at minimum an `instance:` block with `name` + `slug` — `sanctum onboard` scaffolds a minimal one automatically on first run if you don't have it. The `cli:` block below is **optional**; every field has a sensible default.

```yaml
instance:
  name: My Sanctum
  slug: my-sanctum

cli:
  default_provider: claude
  routing:
    rules:
      - when: { has_image: true }
        then: gemini
      - when: { intent: code }
        then: claude
    fallback: claude
  telemetry:
    enabled: true
    redact_prompts: true
  cloud_backup:
    primary:
      kind: restic
      repo: /Volumes/MyDisk/sanctum-restic
      keychain:
        service: sanctum-backup-key
        account: sanctum-backup
```

`sanctum config validate` checks the schema and prints a precise pointer for any violation.

## Module system — ship bar

Sanctum uses a module manifest system (`*.module.yaml`) to declare services, secrets, probes, alert routing, and uninstall steps. The ship bar gates each module before release.

```bash
sanctum module list                       # list discovered modules (builtin + user)
sanctum module status <name>              # gate summary for a module
sanctum module install <name>             # install a module (future)
sanctum module uninstall <name>           # uninstall a module (future)
sanctum module demo <name>                # run the module's demo command

sanctum doctor --ship <module>            # score a module against all six ship-bar gates
sanctum doctor --ship backup --json       # machine-readable JSON verdict + gate breakdown

sanctum soak <module> [--once]            # record one (or continuous) health samples
sanctum soak backup --days 7 --once       # single sample for use in cron
```

The six ship-bar gates are: `install/uninstall`, `secrets-bootstrap`, `self-heal`, `alert-hygiene`, `soak`, `docs+demo`. All six must be GREEN for a module to ship; AMBER is conditionally ready; RED blocks.

Module overrides in `instance.yaml`:

```yaml
cli:
  modules:
    backup:
      enabled: false   # disable a module without uninstalling it
```

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | User error (bad input, missing flag) |
| 2 | Provider error (rate limit, auth, model) |
| 3 | Network error (DNS, connection) |
| 4 | Local error (Keychain, disk, missing dependency) |
| 5 | Configuration error (invalid `instance.yaml`) |

Scripts can branch on `$?` without parsing output.

## License

FSL-1.1-Apache-2.0 (converts to Apache License, Version 2.0 after 2 years) — see [`LICENSE`](./LICENSE). The
Functional Source License lets you use, modify, and redistribute the software
for any purpose except a competing commercial product; two years after each
release that version is additionally available under the Apache License, Version 2.0.

## Security

Found a vulnerability? See [`SECURITY.md`](./SECURITY.md) for how to report it
privately. Please do not open a public issue for security problems.
