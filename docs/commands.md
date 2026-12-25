# Commands

This page lists the commands of `sanctum`, in the order in which you will meet them. Each command explains itself: add `--help`.

The guides for daily use are at [sanctum.run](https://sanctum.run).

## Set it up

| Command | What it does |
|---|---|
| `sanctum onboard` | The first setup, in 5 chapters: welcome, your data, you, your AI, your network |
| `sanctum setup` | The same setup, on a page in your browser |
| `sanctum init` | Only makes the settings file `~/.sanctum/instance.yaml`, or adds what is missing |
| `sanctum cloud setup` | Connects a store for your backup: Cloudflare R2, Backblaze B2, or Google Drive |
| `sanctum update` | Gets the newest version of everything that is installed, and tests it |
| `sanctum uninstall` / `--dry-run` | Removes Sanctum. It names what stays, how big that is, and how to remove it |

`sanctum onboard --recipe family` saves your documents, your desktop, and your settings. The other recipes are `operator` and `code`. `sanctum backup recipes` shows them all.

## Ask

| Command | What it does |
|---|---|
| `sanctum council` | With a question: 7 answers and a summary. It takes text from another program too. Without a question: the council room |
| `sanctum ui` | A chat page in your browser, at `http://127.0.0.1:1119` |
| `sanctum chat` | 1 question, 1 answer. It takes a file with `--file`, or text from another program |
| `sanctum code` | A question about code, for Claude. It needs your own API key |
| `sanctum vision` | A question about a picture or a video, for Gemini. It needs your own API key |

`sanctum chat --provider mlx_local "hello"` always stays on your Mac, also when you have added a key.

When Claude or Gemini does not answer, `sanctum chat` asks the model on your Mac instead, if `sanctum haus install` put one there. 1 line says so. With `--provider claude`, only Claude gets the question.

## The engine on your Mac

You need macOS 15 or newer and 16 GB of memory.

| Command | What it does |
|---|---|
| `sanctum haus install / start / stop / status` | Installs the engine and a model, starts it, stops it, shows each service |
| `sanctum haus update` | Gets the newest engine only |
| `sanctum haus rollback` | Goes back to the engine from before the last update |
| `sanctum dragon install / chat / update / status` | The model alone, without the services around it |
| `sanctum yoda setup / status / chat / update` | Yoda on Signal. He needs a phone number of his own |

## Your backup

| Command | What it does |
|---|---|
| `sanctum backup run` | Makes a backup now |
| `sanctum backup schedule` / `--on` / `--off` | Shows the daily backup, or switches it on or off |
| `sanctum backup snapshots / verify / estimate / recipes` | What is in the store, is it sound, how big will it be, what can it save |
| `sanctum backup restore` | Brings files back into a folder that you name |
| `sanctum keys backup / restore` | Saves a copy of your backup key in an encrypted file, and brings it back |
| `sanctum keychain list / test / rotate` | The passwords that Sanctum keeps in your Keychain. It never prints one |

### You lost your Mac

On the new one, with the copy of your key:

```bash
sanctum keys restore sanctum-keys.enc     # the key, and the address of your store
sanctum backup snapshots                  # what is there, and from which Mac
sanctum backup restore latest ~/Restored  # your files
sanctum onboard                           # then the daily backup again
```

Is the copy of your key lost too? Then nobody can open the old store. `sanctum onboard` offers a new one.

## Is it healthy?

| Command | What it does |
|---|---|
| `sanctum status` | 1 look: the age of your backup, the disk, the services |
| `sanctum self-test` | Asks each part for an answer. A part that you do not have is skipped, not failed |
| `sanctum doctor` / `--full` | Looks deeper, and names the repair |
| `sanctum logs` | The log of 1 service. `sanctum logs --list` shows the names |
| `sanctum bug-report` | Makes a report for us. `sanctum bug-report --no-open` lets you read it first |
| `sanctum crypto audit` | Which connections of this Mac are ready for quantum computers? |

## Your network

| Command | What it does |
|---|---|
| `sanctum net status / check / speedtest` | How is the network, how is it built, how fast is it? These change nothing |
| `sanctum net optimize` | Helps you to remove a second router that gets in the way. It asks first, and it can go back |
| `sanctum link status` | Is the Wi-Fi of this Mac stable, and does your router still know the Mac? |
| `sanctum link optimize` | Finds out why a Mac is on the Wi-Fi, but not reachable. `--apply` repairs it |

### A Mac that nobody can reach

macOS can give a Mac a new Wi-Fi address from time to time. That is good for a laptop in a café. It is bad for a Mac that serves your home: a router that knows devices by their address does not know it any more.

`sanctum link` finds this. With your yes, it gives the Mac a fixed address, only on your own Wi-Fi. It leaves a laptop alone, unless you add `--force`.

## More than 1 Mac

| Command | What it does |
|---|---|
| `sanctum node scan / bootstrap-script / adopt / list` | Finds another Mac, prepares it, and adds it to yours |
| `sanctum hive tb5 status / bench / up / down / auto` | Joins 2 Macs with a Thunderbolt 5 cable, for a model that is too big for 1 |
| `sanctum hive swarm init / serve / submit / work / status / ledger / drill` | Shares computing time between Macs that trust each other |
| `sanctum hive join / seal / leave / stats` | Our count of Macs. You are in it only if you join |
| `sanctum safari open / status / screens` | Opens a page on the Mac whose screen you look at |

`instance.role: satellite` in the settings says that a Mac is not the hub. On such a Mac, `council`, `brainstorm`, `endocrine` and `bridge` stop with a message. If it can reach the hub, set `SANCTUM_HAUS_ON_SATELLITE=1`.

## Tools

| Command | What it does |
|---|---|
| `sanctum browser open / upload / status / audit / clean` | A browser of its own for an agent, with a list of allowed sites. Name your own lists in `~/.sanctum/browser/my-lanes.yaml` |
| `sanctum apple doctor / devices / profiles / asc / apns / certs / screen-time` | For makers of apps: signing, test devices, push messages, certificates |
| `sanctum linkedin export` | Your LinkedIn contacts as an Excel file |
| `sanctum pact templates / create / list / verify / fire / pause / revoke / kill / arm` | An agreement with yourself, for example a slower network at night. You can always stop it |
| `sanctum config validate` | Checks your settings file, and points at the mistake |
| `sanctum module list / status / install / uninstall / demo` | The parts of Sanctum, 1 by 1 |

## Not complete in the download

These commands are in the program, but they need something that we have not published. They tell you so and stop.

| Command | What is missing |
|---|---|
| `sanctum bench seats / run / self-test / judge / history / status` | The program that measures a model |
| `sanctum hands status / arm / disarm / kill / audit / safari-off` | The app that uses other apps for you |
| `sanctum gtm lint / pulse / audit / campaign / stunt / welcome / brief / publish` | The writing tools. Only `sanctum gtm lint` works |
| `sanctum brainstorm`, `sanctum bridge`, `sanctum proxy`, `sanctum agent` | The servers of a full Sanctum haus |
| `sanctum screen-time`, `sanctum devices`, `sanctum schedule`, `sanctum endocrine` | The same. [sanctum-screen-time](https://github.com/sanctum-haus/sanctum-screen-time) is public on its own |
