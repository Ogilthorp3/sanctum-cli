# Endocrine system — deploy bundle (the seventh organ)

These are the **daemon-side** artifacts for the endocrine system.

**Status: optional.** After you turn it on, the gland LaunchAgent ticks every
120 s and publishes a live panel; the CLI council reads the endocrine system
**ON BY DEFAULT** (opt out per-shell with `SANCTUM_ENDOCRINE=0`, or durably with
`sanctum endocrine off`). A **fresh install with no gland running is still a
no-op** — the panel read is fail-soft to NEUTRAL → byte-identical to before — so
"on by default" changes nothing until a gland is actually
publishing. Verifiable artifacts: panel at `~/.sanctum/state/endocrine/panel.json`;
LaunchAgents `haus.sanctum.endocrine-gland` + `haus.sanctum.endocrine-gland-sentinel`.

Source-of-truth is the `sanctum_cli.endocrine` package (ships with the CLI and
rides its test harness). These deploy copies live at `~/.sanctum`, because
launchd cannot read a folder that a cloud service syncs.

## What's here

| File | Deploy target | Role |
|------|---------------|------|
| `haus.sanctum.endocrine-gland.plist` | `~/Library/LaunchAgents/` | Gland daemon — one bounded beat every 120 s via `endocrine-tick.sh`. |
| `endocrine-tick.sh` | `~/.sanctum/scripts/` | Outer wall cap (25 s). Forks the timer before stat/exec and SIGKILLs the launchd process group so a wedged child cannot hold the StartInterval slot. |
| `endocrine-tick-reaper.sh` | `~/.sanctum/scripts/` | Separate job. SIGKILLs the gland pid if it is still the same pid past the wall (covers a stall before the in-script timer, including xpcproxy). Does not kickstart. |
| `haus.sanctum.endocrine-gland-reaper.plist` | `~/Library/LaunchAgents/` | Runs the reaper every 10 s. |
| `endocrine-gland-sentinel.py` | `~/.sanctum/sentinels/` | Watches the gland; pages Force Flow ONLY on pathological state, damped via `alert-confirm.sh`. |
| `haus.sanctum.endocrine-gland-sentinel.plist` | `~/Library/LaunchAgents/` | Runs the sentinel every 300 s. |
| `watchdog-catalog-entry.yaml` | `~/.sanctum/services/endocrine-gland.yaml` | Living-Force monitoring entry. Liveness/startup use the `command` check type (the only freshness-capable primitive service-graph.py supports — enum is command\|http\|port\|process\|interface; there is no `file-fresh`), exiting 0 iff the gland sentinel reports a fresh, non-DOWN panel. |

## Turn it on

```bash
SRC=deploy/endocrine   # start in the folder of this repository

# 1. deploy the daemon-side copies
cp "$SRC/endocrine-tick.sh"                          ~/.sanctum/scripts/
cp "$SRC/endocrine-tick-reaper.sh"                   ~/.sanctum/scripts/
chmod +x ~/.sanctum/scripts/endocrine-tick.sh ~/.sanctum/scripts/endocrine-tick-reaper.sh
cp "$SRC/endocrine-gland-sentinel.py"                 ~/.sanctum/sentinels/
sed "s|@OPERATOR_HOME@|$HOME|g" "$SRC/watchdog-catalog-entry.yaml"                 > ~/.sanctum/services/endocrine-gland.yaml
sed "s|@OPERATOR_HOME@|$HOME|g" "$SRC/haus.sanctum.endocrine-gland.plist"           > ~/Library/LaunchAgents/haus.sanctum.endocrine-gland.plist
sed "s|@OPERATOR_HOME@|$HOME|g" "$SRC/haus.sanctum.endocrine-gland-sentinel.plist"  > ~/Library/LaunchAgents/haus.sanctum.endocrine-gland-sentinel.plist
sed "s|@OPERATOR_HOME@|$HOME|g" "$SRC/haus.sanctum.endocrine-gland-reaper.plist"    > ~/Library/LaunchAgents/haus.sanctum.endocrine-gland-reaper.plist

# 2. dry-verify BEFORE loading (reads real signals, broadcasts nothing)
sanctum endocrine tick --dry-run
python3 ~/.sanctum/sentinels/endocrine-gland-sentinel.py --self-test

# 3. load the organ + its guard
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/haus.sanctum.endocrine-gland.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/haus.sanctum.endocrine-gland-sentinel.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/haus.sanctum.endocrine-gland-reaper.plist

# 4. confirm it's publishing a (neutral) panel
sanctum endocrine panel
```

## Dose creative mode (the headline control)

```bash
sanctum endocrine creative            # dose for 4 hours (--ttl 0: until you calm it)
sanctum endocrine creative --ttl 3600 # auto-expire after 1 h
sanctum endocrine calm                # back to the resting baseline
```

## The CLI council reads the endocrine system by default

No flag needed — the council reads the live hormone panel and modulates its
sampling + framing automatically:

```bash
sanctum endocrine creative            # dose; the council goes divergent on its own
sanctum council "give me three wild angles on X"
```

Safe by construction: with no gland running (no panel published) the read is
fail-soft → a no-op → byte-identical to before, so a fresh install behaves exactly
as it did. The kill switch is `SANCTUM_ENDOCRINE=0` (explicit opt-out, per
invocation or in a seat's launch env).

## Subscription-first (planned)

`receptor.diversity_seats` would engage MAX diversity across **subscription**
seats only (it excludes every `metered` id, so OpenRouter would stay a
fallback). This is **unit-tested on the isolated `diversity_seats()` helper**
(`test_creative_mode_engages_max_diversity_within_subscription`); it is **NOT
yet wired into `council_ask`**, which fans out over all `SEATS` unconditionally.
So subscription-first is **design intent, not a live guarantee** today — the
wired receptor effects are temperature + divergent framing on chat/voice turns,
which never change *which* seats run.

## Not done yet

- `diversity_seats` is not wired into `council_ask` (see above).
