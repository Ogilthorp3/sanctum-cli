# How it is built

This page is for people who want to read or change the code. For daily use, go to [sanctum.run](https://sanctum.run).

## 2 halves

| Half | Language | What it does |
|---|---|---|
| **The command line**, in this repository | Python | Setup, backups, health checks, and the way to ask |
| **The engine**, 30 signed programs | Rust | Runs the model, chooses the seat, keeps the memory, watches the services |

`sanctum haus install` downloads the engine from the [releases of our Homebrew tap](https://github.com/sanctum-haus/homebrew-sanctum/releases). The backups and `sanctum chat` with your own key work without it.

## The way of a question

```text
sanctum council "..."
   │   HTTPS, with the certificate of this Mac
   ▼
proxyd         127.0.0.1:4040   chooses the model for each seat
   │   mutual TLS: both sides show a certificate
   ▼
sanctum-mlx    127.0.0.1:1337   runs the model on the GPU
```

Both programs listen only on this Mac. Each Mac makes its own certificates during the install, so there is no shared secret in the download.

## Where to find something

| Folder in `sanctum_cli/` | What is in it |
|---|---|
| `cli.py` | The list of all commands, and the 1 place that catches errors |
| `commands/` | 1 file for each command |
| `providers/` | How to ask Claude, Gemini, and the local model |
| `backends/` | The stores for a backup, and their setup |
| `net/`, `devices/`, `gear/` | The network, routers, and what the setup finds in a home |
| `hive/`, `mesh/` | Work with more than 1 Mac |
| `modules/`, `soak/` | The parts of Sanctum, and how each one proves that it is ready |

These files hold the rules that everything else follows:

| File | The rule |
|---|---|
| `keychain.py` | Passwords live in the Keychain, and this is the way to them |
| `release_trust.py`, `release_feed.py` | Which downloads we accept: the address, the SHA-256, the signature |
| `model_pins.py` | The exact files of each model, with the size and SHA-256 of each |
| `preflight.py` | Can this Mac do it? The answer comes before the download |
| `errors.py` | The [exit codes](configuration.md#exit-codes) |
| `config.py` | The [settings file](configuration.md#the-settings-file) |

## What we do not bend

- **It works, or it says so.** An action ends with a check. If the check fails, it goes back and tells you.
- **A green light has a proof.** A check that could not run is not green.
- **No surprise.** Nothing costs money, sends your words away, or changes your network without a yes.
- **No secret on the disk.** Not in a file, not in a log, not in an error message.
- **No address in the code.** Every address comes from the settings, the environment, or a search.

## Tests

The tests run on a Mac, because Sanctum uses the Keychain, launchd, and the network tools of macOS.

```bash
make check     # style, types, and all tests
make test      # only the tests
```

Each pull request runs on macOS 15 and on macOS 26. Another check compares every locked package with the GitHub advisory list, on each change and once a day.

3 tests protect your trust in these pages. 1 fails when a page names a command that does not exist. 1 fails when a private name or address gets into the repository. 1 fails when the license in the README, the package, and the license file do not agree.

## How a release is made

1. The version and the [changelog](../CHANGELOG.md) go into a pull request. All checks must be green.
2. A tag `v*` starts the release. A tag can never move, so a version always means the same code.
3. GitHub builds the package, signs it with [Sigstore](https://www.sigstore.dev), and publishes the [provenance](https://slsa.dev).
4. The [Homebrew tap](https://github.com/sanctum-haus/homebrew-sanctum) gets the new version, with ready-made files for macOS 15 and macOS 26.
5. `sanctum update` finds it.
