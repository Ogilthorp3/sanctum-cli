<p align="center">
  <a href="https://sanctum.haus">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sanctum-haus/.github/main/assets/le-sanctum-banner-dark.png">
      <img alt="Sanctum. A private AI council on a Mac that you own. Built in Québec." src="https://raw.githubusercontent.com/sanctum-haus/.github/main/assets/le-sanctum-banner-light.png" width="100%">
    </picture>
  </a>
</p>

<h1 align="center">sanctum-cli</h1>

<p align="center">
  <strong>Ask 7 AI advisors a question. All 7 run on your own Mac.</strong>
</p>

<p align="center">
  <a href="https://github.com/sanctum-haus/sanctum-cli/releases/latest"><img alt="The newest release" src="https://img.shields.io/github/v/release/sanctum-haus/sanctum-cli?label=release"></a>
  <a href="https://github.com/sanctum-haus/sanctum-cli/actions/workflows/ci.yml"><img alt="The state of the tests" src="https://github.com/sanctum-haus/sanctum-cli/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="#license"><img alt="License: FSL-1.1-ALv2" src="https://img.shields.io/badge/license-FSL--1.1--ALv2-blue"></a>
  <a href="#what-you-need"><img alt="For macOS 15 or newer, with Apple Silicon" src="https://img.shields.io/badge/macOS_15%2B-Apple_Silicon-black"></a>
</p>

<p align="center">
  <a href="https://sanctum.run/getting-started/quick-start/">Quick start</a> ·
  <a href="docs/commands.md">Commands</a> ·
  <a href="https://sanctum.run">Documentation</a> ·
  <a href="CHANGELOG.md">Changes</a>
</p>

`sanctum` is the command line of [Sanctum](https://sanctum.haus). It puts a language model on your Mac, gives you a council to ask, and keeps an encrypted backup of your files in your own cloud account.

There is no account with us. Sanctum is free, and a question to your council costs $0.

**Sanctum is a beta.** Try it, and [tell us](https://github.com/sanctum-haus/sanctum-cli/issues/new/choose) what broke or what you missed.

## Install

```bash
brew install sanctum-haus/sanctum/sanctum-cli
```

No [Homebrew](https://brew.sh) yet? This installer brings it, and asks before each optional part:

```bash
curl -fsSL https://sanctum.run/install.sh | bash
```

### What you need

| For | You need |
|---|---|
| The command line and the backups | A Mac with Apple Silicon |
| The council on your Mac | macOS 15 or newer, and 16 GB of memory |
| The larger model | 32 GB of memory |

## Your first hour

```bash
sanctum onboard        # your first backup, step by step
sanctum haus install   # the engine and the model, about 5.5 to 20 GB
sanctum council "The internet is down. Can you still help me tonight?"
```

An example, shortened:

```text
╭─ Qui-Gon ────────────────────────────────────────────────────────────╮
│ Yes, I can still reason through your problem and sketch the fix, I   │
│ just can't run or observe anything live tonight.                     │
╰──────────────────────────────────────────────────────────────────────╯
╭─ Ki-Adi-Mundi ───────────────────────────────────────────────────────╮
│ Yes, I can still reason and advise from what we know, though I'd     │
│ have no live numbers to check, so treat any figures as ranges until  │
│ the connection returns.                                              │
╰──────────────────────────────────────────────────────────────────────╯
╭─ ⚖ Council synthesis (Yoda) ─────────────────────────────────────────╮
│ Hmm, all agree on the one thing: tonight we reason, we do not        │
│ observe. [...] State the stale or the unknown before any figure, and │
│ let the network return before we trust a number.                     │
╰──────────────────────────────────────────────────────────────────────╯
```

Do you prefer a page to a terminal? `sanctum ui` opens a chat in your browser. Only your Mac can reach it.

## What it does

- **A council.** 7 seats answer your question, each from its own field: security, machines, money, health, records, operations, and the whole picture. Then Yoda sums up.
- **A backup that you can open.** Your files are encrypted on your Mac before they leave it. If you say yes, the backup runs by itself every day at 02:00.
- **A backup that is proven.** Once a week, Sanctum reads some of your files back from the store and compares them with the ones on your Mac.
- **Updates with a way back.** `sanctum update` tests the new engine on your Mac. If it does not work there, the old one comes back.
- **Honest health checks.** A check that could not run says so. It is never green by default.

## Where your words go

| You use | Your words go |
|---|---|
| `sanctum council`, `sanctum ui`, `sanctum yoda chat` | Nowhere. They stay on your Mac |
| `sanctum chat` | Nowhere, until you add a key for Claude or Gemini. Then they go there |
| `sanctum code` | To Anthropic, as you wrote them, with your own key |
| `sanctum vision` | To Google, as you wrote them, with your own key |

The [privacy page](https://sanctum.run/operations/privacy/) names everything else that leaves your Mac, such as the check for a new version, and how to turn it off.

## The commands you need first

| Command | What it does |
|---|---|
| `sanctum status` | How old is my backup, how full is my disk, what runs? |
| `sanctum council` | Ask the council |
| `sanctum backup run` | Make a backup now |
| `sanctum backup restore` | Get your files back |
| `sanctum keys backup` | Save a copy of your backup key. Without it, nobody can open your backup, not even you |
| `sanctum update` | Get the newest version |
| `sanctum bug-report` | Make a report without your keys, your user name, and your email addresses |

[All commands](docs/commands.md) · [Settings and exit codes](docs/configuration.md) · [How it is built](docs/architecture.md)

## Check what you download

Each release has a [build provenance](https://slsa.dev) and a [Sigstore](https://www.sigstore.dev) signature. They prove that GitHub built the file from this repository. With the [GitHub command line](https://cli.github.com):

```bash
gh release download --repo sanctum-haus/sanctum-cli --pattern '*.whl'
gh attestation verify sanctum_cli-*.whl --repo sanctum-haus/sanctum-cli
```

`sanctum` does the same for the engine. Before it runs a program, it checks the address, the SHA-256, and our Apple Developer ID signature.

## Work on it

```bash
git clone https://github.com/sanctum-haus/sanctum-cli.git
cd sanctum-cli
make install   # needs uv, Python 3.12, and restic 0.17.1 or newer
make check     # style, types, and all tests; on a Mac only
```

Homebrew gives users Python 3.12. All versions from 3.11 to 3.15 work, for example with `make install PYTHON=python3.15`.

Then read [how to contribute](https://github.com/sanctum-haus/.github/blob/main/CONTRIBUTING.md). You do not need to write code to help: a clear bug report is worth as much.

## Help

- **A question or a bug:** [open an issue](https://github.com/sanctum-haus/sanctum-cli/issues/new/choose).
- **A security problem:** [tell us in private](SECURITY.md), not in an issue.
- **Something that you can repair yourself:** [troubleshooting](https://sanctum.run/getting-started/troubleshooting/).

## License

FSL-1.1-Apache-2.0, the [Functional Source License](LICENSE) (SPDX: `FSL-1.1-ALv2`). You can use, read, change, and share the program for any purpose, except to make a competing product. 2 years after its release, each version also has the Apache License, Version 2.0.
