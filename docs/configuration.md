# Settings and exit codes

`sanctum onboard` writes the settings for you. You only need this page to change one by hand, or to use `sanctum` in a script.

## The settings file

`sanctum` reads `~/.sanctum/instance.yaml`. To use another file, set `SANCTUM_INSTANCE_FILE`.

Only the `instance:` part is required. Each line below `cli:` has a good value of its own when you leave it out.

```yaml
instance:
  name: My Sanctum
  slug: my-sanctum

cli:
  default_provider: claude          # for `sanctum chat`, when you have added a key
  routing:
    rules:
      - when: { has_image: true }
        then: gemini
      - when: { intent: code }
        then: claude
  telemetry:                        # a log on this Mac; it goes nowhere
    enabled: true
    redact_prompts: true
  cloud_backup:                     # `sanctum cloud setup` writes this part
    primary:
      kind: restic
      repo: /Volumes/MyDisk/sanctum-restic
      keychain:
        service: sanctum-backup-key
        account: sanctum-backup
    retention:
      keep_daily: 7
      keep_weekly: 4
      keep_monthly: 12
```

Then check the file:

```bash
sanctum config validate
```

It names the line, the mistake, and the repair. A password never belongs in this file: `sanctum` keeps them in the Keychain.

There is 1 exception. A backup store on your own server can need its password in the address: `rest:https://me:password@example.com:8000/`. `sanctum` shows it as `***`, and `sanctum keys backup` saves it in the key file.

## Who answers `sanctum chat`

The first of these that is there decides:

1. `--provider`, for 1 question
2. `SANCTUM_PROVIDER`, for 1 shell
3. the first line of `cli.routing.rules` that fits
4. `cli.routing.fallback`
5. `cli.default_provider`, which `sanctum onboard` and `sanctum setup` write
6. the model on this Mac

Number 4 and number 5 mean the same, so you need only 1 of them. When both are there and they differ, `sanctum status` and `sanctum config validate` say which one wins.

## Your own backup recipe

A recipe says what to save. This one saves 2 folders:

```yaml
cli:
  recipes:
    photos:
      description: The pictures of the family
      sources:
        - ~/Pictures/Family
        - ~/Pictures/Scans
      excludes:
        - "*.tmp"
```

See how big it is, then use it:

```bash
sanctum backup estimate photos
sanctum backup run --recipe photos
```

## Switch off 1 part

```yaml
cli:
  modules:
    backup:
      enabled: false
```

`sanctum module list` shows the names of the parts.

## Settings for 1 command

Put these in front of a command, or in your shell profile.

| Setting | What it does |
|---|---|
| `SANCTUM_INSTANCE_FILE` | Reads the settings from another file |
| `SANCTUM_PROVIDER` | Names who answers `sanctum chat`: `claude`, `gemini` or `mlx_local` |
| `SANCTUM_NO_TELEMETRY=1` | The installer does not count this install |
| `SANCTUM_SKIP_PREFLIGHT=1` | Skips the check of macOS, memory, and disk before a big download |
| `SANCTUM_HAUS_ON_SATELLITE=1` | Lets a second Mac use the council of the first one |

## Exit codes

A script can use `$?`. These numbers only change in a new major version.

| Code | What it means |
|---|---|
| 0 | It worked |
| 1 | The command was wrong: a missing value, an option that does not exist |
| 2 | Claude, Gemini, or the local model said no: a limit, a key, a model |
| 3 | The network did not answer |
| 4 | Something on this Mac: the Keychain, the disk, a missing program |
| 5 | The settings file has a mistake |

Many commands have `--json` for scripts, for example `sanctum status --json`.

## Is a part ready to ship?

This section is for people who make a part of Sanctum. A part is ready when 6 checks are green: it installs and leaves cleanly, its passwords have a home, it repairs itself, its messages mean something, it ran for days, and it has a page and a demo.

```bash
sanctum doctor --ship backup           # the 6 checks for 1 part
sanctum doctor --ship backup --json    # the same, for a script
sanctum soak backup --days 7 --once    # 1 sample of its health, for a daily job
```
