# Changelog

All notable changes to `sanctum-cli` are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **`sanctum setup` takes the password of your Bell hub or your Orbi.** After the scan of your network, the
  page shows a card for each one that it finds. Sanctum signs in with the password and keeps it only when
  the device takes it. It changes nothing on the device. `sanctum onboard` does the same in Terminal.
- **`sanctum config validate` names a setting that does nothing,** for example `cli.modules`. The notes are
  in `sanctum config validate --json` and in `sanctum status --json` too.

### Changed

- **Sanctum waits 5 seconds for a connection, not minutes.** When a company or your own server does not
  answer, the next model gets your question. Claude with an API key gets 3 tries first. A model that is
  connected can still think as long as it needs.
- **An error that nobody foresaw is 2 lines:** what went wrong, and how to get all of it for a bug report.
  It shows no keys and no passwords. Before, it was a long piece of Python.
- **`sanctum net home` says UNKNOWN when a check did not run,** and names the check. GREEN means that every
  check ran and is right. `sanctum net home improve` changes nothing without a measurement.
- **Enter works on every page of `sanctum setup`.** It presses the main button of the card that you type in.
- **`sanctum hive swarm submit` asks for the model that `sanctum haus install` puts on a Mac with 32 GB or
  more.** On a smaller Mac, name yours with `--model`.

### Fixed

- **`sanctum schedule` shows when the screens open and close on each day,** for each child and each screen:
  the week, the weekend, a single day, the holidays, and a study period that runs. A child without hours in
  your settings gets the hours of screen-time. When it cannot read an hour, it names it.
- **`sanctum net optimize` looks at the addresses of your network first.** Bell's Advanced DMZ does not work
  with addresses that begin with 0 to 127. With those, you get the plan that keeps your addresses.
- **A password in the address of your backup store is always `***`,** also in an error, in the bug report,
  in an address for rclone, and when it has a space or a `/` in it.
- **The last page of `sanctum onboard` names what is missing for your backup:** restic, a newer restic, the
  key of your store, or the token of your cloud. It gives the command for that one.
- **`cli.providers.gemini.endpoint` works with `via: direct`.** Without `via`, your key goes only to Google,
  and `sanctum config validate` says so.
- **`sanctum endocrine` sees how much memory your Mac has left.** It shows the local services its token now,
  as `sanctum self-test` does. Neither of them sends these calls to a proxy of your shell.
- **After `sanctum service-user install`, the proxy can read its own certificates.** The old job of the proxy
  does not start a second one, and macOS no longer slows the proxy down as a program in the background.
- **`paths.armor_kit_dir` can begin with `~`.**

## [1.0.26] - 2026-12-25

### Added

- **You can name your own lanes for `sanctum browser`.** Write a name and its sites into
  `~/.sanctum/browser/my-lanes.yaml`, for example `my-bank: [forms.example.com]`. Then `sanctum browser open
  my-bank https://forms.example.com` needs no `--allow-domain`. The built-in lanes are `apple-dev`,
  `cloudflare`, `github` and `google`. Any other lane belongs in your file.
- **You can start a new backup when the key and its file are both lost.** `sanctum onboard` and `sanctum
  cloud setup` say where the old files are, and that nobody can open them without the old key. After your
  yes, they make a new store. The old store stays as it is. A key that does not open your store counts as
  lost too. Without a terminal, the setup stops and changes nothing.
- **`sanctum setup` takes new keys for your backup store after an uninstall.** Before, the page in your
  browser showed a green dot, although the keys were gone. Now it names `sanctum keys restore FILE`, or
  takes a new key of Cloudflare or Backblaze and keeps it only when it reaches your store.
- **`sanctum council` and `sanctum brainstorm` read the text from a pipe, as `sanctum chat` does.** `cat
  notes.txt | sanctum council "What is missing?"` sends the text with the question. Before, the text was
  left out, and nothing said so. In a loop, write `< /dev/null` after the question.
- **Python 3.14 and 3.15 work too.** The tests run on every version from 3.11 to 3.15. Homebrew still gives
  you Python 3.12.

### Changed

- **`sanctum linkedin export` writes English column names.** The sheet of the Excel file is `LinkedIn
  contacts`.
- **The policy of your tailnet has a place.** Without `tailnet.acl_path` in `~/.sanctum/instance.yaml`,
  `sanctum tailnet` reads `~/.sanctum/tailnet/acl.hujson`. `sanctum node ha-check`, `node apply-names` and
  `node apply-names-local` run your scripts in `~/.sanctum/tailnet/tools`.
- **`sanctum node export-council` needs `--from`, and `sanctum gtm welcome` needs `--city`.** `sanctum gtm
  audit` without a folder reads the folder you are in, and `sanctum gtm lint` says in plain words what it
  found.
- **You choose the program that scores an adapter.** It stands at `~/.sanctum/mesh/evaluate.py`, or where
  `SANCTUM_EVAL_PROGRAM` says.
- **An outage of Claude or Gemini no longer costs you the question.** Before, `sanctum chat` ended with an
  error, also when the model on your Mac was ready. Now that model gets the question, and 1 line says so. A
  provider that you name with `--provider` or `SANCTUM_PROVIDER` is never replaced, and a question for the
  model on your Mac never goes to a company.
- **`sanctum status` says when your settings name 2 providers.** `cli.routing.fallback` wins over
  `cli.default_provider`, and nothing said so. Now `sanctum status` and `sanctum config validate` name the
  one that wins, and the file to change. When you choose a provider in `sanctum onboard` or `sanctum setup`,
  your choice wins: the setup changes an old `fallback` too, and says so.
- **The backup setup asks for restic 0.17.1 or newer.** With an older one, it took a wrong key for a problem
  with your internet connection. Now the setup and `sanctum doctor` say which version you have, which one
  you need, and how to update it: `brew upgrade restic`. A daily backup that works goes on.
- **`sanctum setup` asks which phone gets the alerts.** Before, the page kept the old phone as long as Home
  Assistant listed it. Now it shows the phones that Home Assistant knows, with the one in use as the answer,
  and "none".
- **`sanctum setup` takes both AI keys with 1 button.** Before, each key had its own button, and Continue
  threw away a key that was not saved. Now 1 button tries both, keeps the key that works, and says which one
  does not work and why. On every page, Continue asks first when there is still a key in a field.
- **The update feed can only raise the oldest macOS for the engine, not lower it.** Before, a number that
  was too low could install an engine that your macOS cannot run.

### Fixed

- **An error does not show your key.** An AI company, or a gateway, can quote your key in its error.
  `sanctum chat`, `sanctum onboard` and `sanctum setup` hide it now, and so does the log in
  `~/.sanctum/telemetry`.
- **The password in the address of your own server stays with you.** Before, the list of the running
  programs and the log of the daily backup showed it to the other users of your Mac. Now restic gets it
  another way, the settings are for you alone, and the next daily backup hides it in the old log.
- **After an error of the local proxy, a chat does not send your question a second time.** Before, it went
  out again at once when the proxy said "HTTP 503", also after a timeout. So a model could work on it 2
  times. Now a chat asks again only when the model was still loading, and it waits for it first.
- **`sanctum net status` does not count parts that nobody set up.** Before, 2 of them made a healthy new Mac
  "degraded": a second way into the Mac, such as Tailscale, and the job that repairs the network. Now both
  say "not set up". A part that you set up and that is down still says "down". A Mac without a network says
  "attention".
- **The setup offers the network job only when it can help.** The job never touches the network of a Mac
  without a second way in, such as Tailscale. So the setup no longer asks for your password for it there.
- **`sanctum chat` in a loop names the way out also when the list begins with an empty line.** After `cat
  list.txt | while read ...`, the first question takes the whole list along. The way out is `sanctum chat
  "..." < /dev/null`. Before, nothing said so when the first line was empty.
- **The Python Dragon installs again.** `sanctum dragon install --runtime python` stopped at step 2, because
  the update feed named a version of mlx-lm that does not exist. Now the program brings its own list: 40
  packages, each with 1 version and its checksums. `sanctum update` gives the list to a Python Dragon that
  you already have.
- **`sanctum net heal --install` says when it cannot work.** With the `sanctum` from Homebrew it printed
  check marks, but the job did nothing: it runs as root, and root does not start a program that a normal
  user can change. Now the command says so and changes nothing. `sanctum net status` names such a job, also
  one of an older version, and shows how to remove it.
- **`sanctum tailnet doctor` does not call a Mac without Tailscale "degraded".** It says "not set up" and
  the next step, also for a credential that nobody made. A Tailscale that is away is still a fault when
  something on your Mac needs it.
- **Over ssh, `sanctum tailnet doctor` says that the Keychain is locked,** and how to unlock it. Before, it
  said "no working credential", although the credential was fine.
- **`sanctum tailnet doctor` says where it looks for the policy of your tailnet,** and how to name another
  file. Before, it only said that it found none.
- **The daily upkeep says when only you can restart the proxy.** After `sanctum service-user install`, the
  proxy is a service of the system. When its certificates are new, you get the command for the restart, 1
  time a day at most. Before, Sanctum spoke of a restart that never happened.
- **The key file keeps the address of a store on your own server, also with a password in it.** Before, it
  left that store out, and a new Mac had the key but not the store. Do you have such a store? Save a new
  file with `sanctum keys backup FILE`. The file is encrypted, version 1.0.25 can read it too, and Sanctum
  shows the password as `***`.
- **`sanctum --traceback` works.** Before, the option changed nothing, although 1 of our errors told you to
  use it. Now it shows the Python error behind a failure, for a bug report. It hides the keys that it knows,
  and it shows no values of variables. Read the text before you send it.
- **A script with its own `HOME` stays in it.** Before, `sanctum service-user` and `sanctum onboard --recipe
  operator --yes` took the home folder of the login user, whatever `HOME` said. With `sudo`, they still find
  the person behind it.
- **`sanctum keys backup` names a store whose password is not in the file.** Before, it said nothing, and a
  new Mac could not open that store. Keep such a password in a safe place outside your Mac too.
- **The right key file helps when your Mac has another key.** Before, `sanctum keys restore FILE` kept the
  wrong key and gave a false reason. Now it says that the key of this Mac does not open your store, and
  names the 3 steps to use the key of the file.
- **`sanctum status` does not count the test file of the setup as a backup.** Right after the setup, it said
  that 1 backup is there. Now it says that there is none, until the first real one.
- **The setup of Google Drive says that you can type `later`.** The setups of Cloudflare R2 and Backblaze B2
  said so already.
- **On Python 3.14 and newer, `sanctum vault-armor` names a locked folder again.** Before, it told you to
  build a program that you already have.

## [1.0.25] - 2026-12-24

### Fixed

- **Windu, Cilghal and Jocasta start with their answer.** Before, the first line of their answer was a
  technical one: `[sanctum-proxy] ROUTE council-secure → council-mlx`. `sanctum update` repairs an
  install that you already have. The daily upkeep does it too.
- **`sanctum doctor` hides a key that an error quotes.** Google names the key when it blocks one, and
  many people paste this report into an issue.

## [1.0.24] - 2026-12-24

This release makes the first hour work: the install, the first chat and the first backup. After that,
your Mac looks after Sanctum itself. Version 1.0.23 was never published. Its changes are in this one.

**You have 1.0.22? Run `sanctum update` 2 times.** The first run brings this version. The second
run lets this version check the Rust suite. After that, 1 run is enough.

**You have 1.0.21 or older?** There `sanctum update` stops and says that Homebrew has no
`ogilthorp3/sanctum/sanctum-cli`. Our Homebrew tap has a new name, and the old program does not know
it. Run these 2 commands 1 time:

```bash
brew update && brew upgrade sanctum-haus/sanctum/sanctum-cli
sanctum update
```

### Added

- **The local engine runs on macOS 15 and newer.** Before, it needed macOS 27.3. The new Rust suite
  `rust-v1.0.13` does this. It does not use the neural accelerators of an M5 chip yet.
- **A backup that runs by itself.** `sanctum backup schedule --on` makes a backup every day at 02:00, or
  as soon as your Mac is awake again. The first setup offers it too. Once a week it reads some of your own
  files back from the store and compares them with the ones on your Mac.
- **Old backups go away, but only from a store that is proven.** Of the backups from the daily job, the
  store keeps 7 daily, 4 weekly and 12 monthly ones. A backup that you make by hand always stays.
  `--keep-all` keeps every backup.
- **You hear about a backup that fails.** A problem that needs you shows a message on your screen.
  `sanctum status` and `sanctum self-test` name it too. macOS can ask if the backup may read your
  Documents and Desktop: click Allow. After an update of Homebrew it can ask again.
- **A copy of your backup key.** Only this key opens your backups, and it is only in the Keychain of
  your Mac. `sanctum onboard` now helps you to save an encrypted copy outside this Mac. You did the
  setup before? Run `sanctum keys backup ~/Desktop/sanctum-keys.enc`, and keep the file and its
  passphrase somewhere else.
- **Your files come back on a new Mac.** That file now also holds the address of your backup store. On a
  new Mac, `sanctum keys restore FILE` brings the keys and the store back, and names the command for your
  files. A file from an older version brings back only the keys, so save a new one.
- **The setup finds your old store.** When your Cloudflare or Backblaze account has a store from
  Sanctum, the setup asks if you want to use it again.
- **A way back from a bad update.** An update now keeps the Rust suite from before it. That takes about
  0.5 GB. When the new suite does not work on your Mac, Sanctum puts the old one back and tells you.
  Do you find a problem later? `sanctum haus rollback` goes back too. After that, `sanctum update`
  leaves out the suite that you went back from, and installs the next newer one.
- **A check before a big download.** Sanctum stops with 1 sentence when your macOS is too old for the
  Rust suite, when your Mac has less than 16 GB of memory for the model, or when the disk is too full.
  The Rust suite `rust-v1.0.13` needs macOS 15. `SANCTUM_SKIP_PREFLIGHT=1` skips this check.
- **Alerts on your phone, through your Home Assistant.** The setup asks which phone gets them. The phone
  needs the Home Assistant app. Before, the setup stored a token, but the local engine did not know
  the address or the phone. Run `sanctum onboard` again to choose another phone, or none.

### Changed

- **`sanctum chat` asks the brain on your Mac** after `sanctum haus install`. The question stays on
  your Mac. With an API key of your own, it goes to Claude or Gemini, and the setup tells you so.
  `sanctum chat --provider mlx_local` always asks your Mac.
- **`sanctum chat` works without a local brain** when you have your own API key. Before, it needed
  `sanctum haus install` also for Claude and Gemini.
- **Claude takes your own Anthropic API key.** That is the way that Anthropic gives for programs like
  this one. The setup does not talk about a Claude subscription any more.
- **The setup keeps a key or a router password only when it works.** Enter keeps the one that is on this
  Mac, with the model that you chose for it. Before, a typo, or only Enter at the password of the
  router, deleted the old one.
- **A second key does not move your questions.** Claude answers, and you add a Gemini key? Claude goes
  on, as long as it works. The setup says who answers, and how to ask the other one. A company no longer
  accepts your key? Run `sanctum onboard` again, and the one that works gets the questions.
- **The setup says what Google does with the words of a free key,** before it asks for the key. Google
  can use them to improve its products, and people can read them. With billing, it does not.
- **The setup works without a cloud account.** Type `later` when it asks for the key. It goes on, and its
  last screen names the next step. It no longer promises a local model that your Mac does not have.
- **`sanctum dragon chat` works after a normal install.** `sanctum dragon serve` and `start` tell you
  what to use instead: the brain is a service that `sanctum haus start` starts.
- **"Installed" means that the brain answered a question.** `sanctum haus install`, `sanctum update`
  and `sanctum self-test` ask 1 short question. Without an answer you see the reason and the next
  steps. The first start of a large model can take a few minutes.
- **The install checks each model file.** Each file has 1 known SHA-256. A file that you already have
  is not downloaded again.
- **No question about a Firewalla when no bridge answers.** The download does not contain that bridge
  yet.
- **`sanctum bench`, `sanctum hands` and most of `sanctum gtm` say that they need a program** which is
  not in the download yet.
- **`sanctum service-user install` refuses on a normal install.** It needs 3 programs that are not in the
  download. Before, it stopped 3 services that work, for 3 that could not start. Did that happen on
  your Mac? `sanctum self-test` names the 2 steps back.
- **`sanctum uninstall` removes more, and names everything that stays.** The programs in `~/.sanctum`,
  the app `Sanctum Setup` and 3 more keys in your Keychain go now too. For your data, the models (6 or
  16 GB) and the chats with Yoda you see the size and the command that removes them. The key of your
  backups stays. `sanctum uninstall --dry-run` shows the same list and changes nothing.

### Removed

- **Sanctum no longer connects a subscription.** `sanctum haus seats --enable` could send a council
  seat to a Claude, Gemini or Grok subscription. Anthropic
  [allows a program like this one](https://code.claude.com/docs/en/legal-and-compliance) only with an
  API key, so this is gone for all 3. For Claude and Gemini, use your own API key: `sanctum onboard`.
  A proxy of your own in the settings goes on. Did you move a seat before? It stays where it is, and
  `sanctum haus seats --back` brings it back to the model on your Mac.

### Fixed

The chat:

- **A question with your own API key gets an answer.** Before, the setup said that Claude is connected,
  but the chat asked for a model that Anthropic does not have. Now it asks `claude-opus-5-6`, and for
  Google `gemini-3.8-flash`. The setup tries your key with the same model.
- **A question and a text go together:** `cat notes.txt | sanctum chat "Sum this up"`, or
  `sanctum chat -f notes.txt "Sum this up"`. Before, the text from the pipe was left out, and nothing
  said so. With `-f` the program refused the question. **Do you have a script with a loop?** After
  `cat list.txt | while read ...`, write `sanctum chat "..." < /dev/null`. Else the first question takes
  the whole list along.
- **`sanctum chat` waits for the brain.** After a start or an update the brain reads its model first.
  Before, the chat stopped with "connection refused". Now it tells you that it waits.
- **Long answers are complete.** The brain that `sanctum haus install` brings stopped after about 1,500
  words, and nothing said so. Now an answer can have about 6,000 words. When one stops early,
  `sanctum chat`, `sanctum vision` and the chats with your Dragon and with Yoda tell you so.
- **`sanctum dragon chat` goes on when the talk gets long.** It leaves out the oldest questions. Before,
  the talk ended with an error.
- **An error names the reason and the step that helps,** in every chat: for a text that is too long, an
  account without credit, a key that Google blocked or does not know yet, a brain that still loads, or
  a file that is not text. A server of your own speaks for itself.
- **`sanctum status` names the model that `sanctum chat` asks.** Before, it said `claude` also on a Mac
  without any model.

The setup and the checks:

- **The setup of R2 names the checkout.** Cloudflare asks a new user to add R2 at a checkout, also for
  the free 10 GB, and it can ask for a payment card. Now you know that before you open the page.
- **The setup says what macOS will ask.** macOS asks if your Terminal may read your files. Before, the
  setup waited for your answer without a word.
- **When your Keychain is locked, Sanctum says so at once,** and names the command that unlocks it.
  Before, macOS asked for the password of your Mac, and Sanctum closed that window after 5 seconds.
  When macOS asks if `security` may use a key, you have 2 minutes to answer now. A command that needs
  you to make a key or a certificate says it before that, and a good backup does not look broken.
- **`sanctum setup`, the setup in your browser, fits a normal Mac.** It names the right steps for
  Tailscale, and you can go on without it. It no longer shows permissions that your Mac does not need.
  You can also choose the backup before you give the Mac its name.
- **`sanctum doctor` names real faults only.** Before, it said "failed" about a brain that works, a
  brain that you stopped with `sanctum agent stop mlx`, a provider that you did not set up, and a
  system user that a normal install does not have. It also said "degraded" in the first 5 minutes after
  an install or a login.
- **`sanctum haus status` sees that the proxy works.** After a question that came while the brain was
  loading, it said "offline" for some time. `sanctum yoda chat` and the chat of `sanctum ui` then
  found no engine.
- **`sanctum haus status` says "not used" about the model for code** on a Mac with less than 64 GB of
  memory. Before, it said "offline".
- **The status says what to do about a service that does not run, or that does not answer.** It names
  the command that starts it, and the one that shows its log.
- **The self-test passes on a Mac that has only the command line.** Before, it called the missing
  settings a fault, so each `sanctum update` ended in red.

The backup:

- **The setup asks for the right Cloudflare permission.** It makes a bucket for you, and only
  `Admin Read & Write` allows that. Before, it told you to choose `Object Read & Write`, and then it
  stopped with error 403.
- **A backup that misses files says which ones, and why.** Before, it stopped with `rc=3`. Files that are
  only in iCloud, and not on your Mac, are not in the backup. The message says how to change that.
- **`sanctum backup restore latest` brings back your newest backup,** and names its Mac and its time.
  Before, it could be the test file of the setup.
- **A long restore is not cut.** Before, `sanctum backup restore` stopped after 30 minutes and
  `sanctum backup verify` after 2 minutes, also when they were still busy.
- **A backup that was cut off does not stop the next one.** It left a lock in the store.
- **The store still knows your Mac when a router gives it another name.** Before, the next backup read
  every file again. Your first backup with this version can do that 1 time.
- **`sanctum self-test` asks your backup store for the age of the last backup.** Before, this line
  passed on a new Mac that had no backup.
- **`sanctum keys backup` writes to a USB stick,** and it stops when your Mac has no Sanctum keys.
  Before, it wrote an empty file.
- **A Keychain that does not answer is not an empty one.** Before, `sanctum keys restore` could then
  replace the key that opens your backup store. `sanctum keys backup` could leave keys out of the file.
- **`sanctum onboard` works after `sanctum uninstall`.** It sees that the keys of your backup store are
  gone. It names `sanctum keys restore FILE`, or asks for a new key.

Updates and services:

- **1 `sanctum update` is enough.** The new version of the program now does the second half of the
  update. Before, the old version did it, and the new Rust suite came only with the next update.
- **An update tells you when it cannot reach the update list.** Before, it said that everything was
  up to date. It also never puts an older Rust suite on your Mac.
- **An update that is cut off gets its end.** You close the Terminal or restart your Mac while Sanctum
  waits for the brain? The next `sanctum update` asks the brain again. Without an answer it puts the
  suite from before back.
- **Every service comes back after an update.** macOS refuses to start a service again while the old
  one still ends, and the brain needs a few seconds for that. `sanctum update` and `sanctum haus start`
  now wait.
- **A service that is lost comes back.** Your Mac looks for it once a day and starts it. When macOS
  refuses, you see a message. `sanctum haus status` and `sanctum self-test` name the service too.
- **A service that you stop stays off** until you start it or log in again. It is no fault for the
  self-test, and an update does not wait for it. `sanctum agent stop` takes short names too, for example
  `proxyd`. `sanctum agent list` also shows the services that are stopped.
- **An update removes the programs that the new suite no longer has.**
- **The pressure valve is gone.** This service stopped other programs when the memory of the Mac got
  low, but it counted wrong. It switched the memory vault off while the brain started, and nothing
  switched it on again. It could also stop a virtual machine of yours. This version removes it from
  your Mac, and starts the memory vault again.
- **The local certificates do not end any more.** The brain and the proxy on your Mac need them. They
  last 1 year, and nothing made new ones. Now your Mac looks at them once a day. It makes new ones 30
  days before the end, and restarts the services between 02:00 and 05:00. In the last 14 days it does
  not wait for the night. Python 3.13 and newer accept the new ones too.
- **You see it when something fails:** as a message on your screen, also when the disk is full, and in
  `sanctum haus status`.
- **The logs stay small.** Before, they grew without end. Now a log over 10 MB starts again at 0. Its
  last 10 MB stay next to it as `NAME.log.1`. The proxy also makes 1 log file a day. Those go after
  30 days.
- **Quiet hours follow your own time zone.** A new install writes `instance.timezone` of your settings,
  or the zone of your Mac. This needs the Rust suite `rust-v1.0.13`. The one before knows
  only UTC and the East Coast of North America.
- **The self-test names the command that helps.** A Mac without a model, or without Node, is no fault.
  `sanctum haus start` without a Rust suite is one, and says so. After an uninstall, or after an install
  that stopped halfway, `sanctum chat` names `sanctum haus install`.
- **An engine download that fails names the next step,** and whether your connection or the server is the
  reason. Before, it said only "Connection refused".
- **Without a model, the brain gets no job.** After `sanctum haus install --skip-model`, macOS started it
  again every 15 seconds.
- **`sanctum logs` finds the logs of a normal install.** Before, it looked in the folder of an older
  setup.
- **The uninstall tells you what did not work.** Before, it said "complete" each time. It now also
  stops the Wi-Fi job that versions before 0.15.5 made.
- **A certificate request of `sanctum apple certs renew` names you.**

### Security

- **`sanctum update` and `sanctum haus install` check who made the Rust suite.** Every program must
  carry the signature of our Apple Developer team before it is installed. Release addresses must
  point to a release file of our own GitHub repositories.
- **`sanctum yoda chat` and the chat of `sanctum ui` ask only the model that you chose.** When the brain
  on your Mac is away, the proxy may not ask a company in its place. The chat page now also says when a
  question leaves your Mac.
- **7 Python packages are newer:** `certifi`, `anyio`, `urllib3`, `pyasn1`, `cryptography`, `cffi` and
  `idna`. A daily check now compares our packages with the GitHub Advisory Database.
- **A release waits for its tests.** They run on macOS 15 and macOS 26, with the same packages that
  you get.
- [`SECURITY.md`](./SECURITY.md) says how to report a problem in private, and which version gets fixes.

## [1.0.22] - 2026-12-21

### Added

- **Productized Screen-Time Holidays CLI (`sanctum screen-time holidays`)**:
  - Adds `list`, `add`, `remove`, and `import` supporting `.ics`, `webcal://`, `.yaml`, `.json`, and text `.pdf` school calendars with dry-run diff preview and `--apply`.

### Changed

- **Official `sanctum-haus` GitHub Organization**:
  - Migrates canonical repository, Homebrew tap (`sanctum-haus/sanctum`), issue links, release download URLs, and keyless Sigstore / SLSA provenance attestations to `https://github.com/sanctum-haus`.

## [1.0.21] - 2026-12-21

### Added

- **Thunderbolt 5 `ds4` Directional Steering Vector (`sanctum hive tb5`)**:
  - Automatically enables the `1214` Heretic directional steering vector for `ds4-server` when present on the TB5 peer.

### Changed

- **Engine-Agnostic Seat Label (`sanctum hive tb5`)**:
  - Adopts `haus.sanctum.quigon-seat` as the primary `:3301` seat `launchd` label with legacy fallback.

### Fixed

- **Zero-TCC Backup Receipt Scanning (`sanctum backup`)**:
  - Scans `sanctum-backup.log` backwards for Sunday GFS Zero-TCC receipts so `sanctum status` and `sanctum doctor` resolve the latest verified snapshot accurately.

### Security

- **Rust Engine Suite `rust-v1.0.12`: 165 Formal Proofs Live, Pavlov `:1904` Dual-Engine Reflex, MLX `v0.33.0`, VoxCPM2 48 kHz TTS & Cold-Boot Hardening (`sanctum haus install`, `sanctum haus update`)**:
  - Advances `DEFAULT_RUST_TAG` to `rust-v1.0.12` (`31` Developer ID signed `arm64` Mach-O binaries, `0` Homebrew dylibs, `SHA-256: 77473652f74686281cf052b9110a226da72594f397a30140911fc3182bc9a299`).
  - **Dual formal verification live (`sanctum-verified`, `proxyd`, `sanctum-force-flow`, 8 P0 daemons):** Expands Kani bounded model checks to `37` proofs and Verus Z3 unbounded proofs to `128`, wired live into `BudgetLedger`, proxy A.3/PR-2 invariants, and Force Flow `StandingChain`.
  - **Pavlov `:1904` dual-engine reflex (`sanctum-reflex`, `sanctum-thalamus`, `proxyd`):** Moves Laya System 1 reflex daemon to port `:1904` with primary `421M` plus lazy `laya-multilingual` `322M` routing, `100%` EN/QC-FR dict-criteria accuracy, and Thalamus auto-salience stamping.
  - **MLX `v0.33.0` and Apple Silicon stability (`sanctum-mlx`, `castellan`):** Promotes vendored MLX to `v0.33.0`, eliminates PLE mmap `SIGBUS`, serializes `512`-token AGX prefill chunks, adds Lima `vz` guest RAM accounting in `castellan`, adds opt-in Glimmer 1.5 numeric effort plus direct `to=user` fast path, and retries non-loopback TLS binds during cold boot.
  - **VoxCPM2 48 kHz TTS & version-agnostic sub-proxies (`sanctum-tts`, `sanctum-agy-proxy`, `sanctum-grok-proxy`):** Adds VoxCPM2 48 kHz multi-voice adapter registration and dynamic 48/24 kHz WAV detection, retires `:9633` ANE TTS while preserving `voice=default` ACL aliases, replaces hardcoded model codename pins with version-first dynamic flagship selection, and adds multimodal audio/image staging plus `json_schema` support.
  - **Cold-boot hardening (`sanctum-pq-terminator`, `sanctum-triage`, `sanctum-watchdog`, `sanctum-chi`):** Adds tailnet bind waits, boot-ready deferral, and hardened `sanctum-chi fseventsd` `pgrep` timeout plus retry under cold-boot CPU spikes.

## [1.0.20] - 2026-12-17

### Added

- **Real-IQ & Daily-Ops Benchmark Norm (`sanctum bench`)**:
  - Makes `sanctum-iq-bench` the canonical Sanctum LLM benchmark norm via first-class CLI subcommands (`seats`, `run`, `self-test`, `judge`, `rescore`, `history`, `status`), with `--seat` presets (`sovereign`, `sovereign-direct`, `cathedral`, `quigon`), `--quick` 6-task smoke mode, atomic `.sha256` sidecars, and automatic `iq-history.jsonl` / `iq-latest.json` logging.
- **Thunderbolt 5 `ds4` Tandem Backend (`sanctum hive tb5`)**:
  - Adds the `ds4` tandem backend for `DeepSeek-V4.1-Flash-1214` serving over TB5 alongside local MLX seats, and prevents stranded peer `sanctum-mlx` workers across cable pull and reconnect.
- **Multi-Mac Best-Screen Safari Co-Working (`sanctum safari`)**:
  - Ships hive-aware multi-Mac Safari co-working with `ControlPath=none` and base64-encoded driver invocation for zsh-safe remote SSH execution.
- **Lean 4 Gated Ulysses Pacts (`sanctum pact`)**:
  - Ships Lean 4 gated Ulysses Pacts CLI and reversible adapters, including direct Firewalla Bridge MAC Slow Lane with self-MAC guard and Home Assistant `endpoints.json` discovery.
- **Portal Browser & Door 2 Hands Hardening (`sanctum browser`, `sanctum hands`)**:
  - Adds persistent headless mode, a lane for web forms, and portal form actions in `sanctum browser`.
  - Checks a text before it goes into WhatsApp, Mail, or Messages (`set_value`), adds `--chat` lock plus `whatsapp-off` / `whatsapp-on` kill switch, and prefers the isolated `~/.sanctum/run/hands` socket with legacy fallback.

### Fixed

- **Home Assistant Green Endpoint Discovery (`sanctum devices`)**:
  - Resolves Home Assistant URL and Tailscale node cleanly from `endpoints.json`.

### Security

- **Rust Engine Suite `rust-v1.0.11`: Explicit Inkling-2 Thinking Control, Proxy Thinking-Budget Hygiene & Force Flow Failover (`sanctum haus install`, `sanctum haus update`)**:
  - Advances `DEFAULT_RUST_TAG` to `rust-v1.0.11` (`31` signed `arm64` Mach-O binaries, `SHA-256: 6ca2e246f94a8ae87bff6e89afea216da54a0563c20e80bac91e990c8ff83e55`).
  - `sanctum-mlx`: Honors explicit `enable_thinking: false` and `reasoning_effort: "none"` on Inkling-2 via empty thinking-channel plus direct text-channel prefill (`Inkling2ChannelBuffer::new_text()`), eliminating hidden reasoning token burn on direct turns (`+35.2` IQ points on `sanctum bench`, `1.64 s` Fast Ops p50, `0` Deep IQ truncations).
  - `proxyd`: Skips `min_max_tokens` inflation when callers disable thinking, extends effort and destructive-tool guards to top-level `enable_thinking` and `think`, and records caller and peer class on each usage line.
  - `sanctum-force-flow`: Fails over legacy delivery errors to Signal and retries explicit `NETWORK_FAILURE` errors cleanly.

## [1.0.19] - 2026-12-14

### Added

- **Two-Door macOS TCC Isolation (`sanctum browser` + `sanctum hands` + `sanctum doctor`)**:
  - **Door 1 (`sanctum browser`)**: Ships isolated Portal Browser lanes (`apple-dev`, `github`, `cloudflare`, `google`) with `0` macOS TCC grants, per-lane `0700` profiles and download folders, `*.ts.net` and private-IP guards, `180` s idle auto-close, `0600` JSONL audit (`status`, `audit`, `clean`), and fail-closed `sanctum browser upload`.
  - **Door 2 (`sanctum hands`)**: Ships Unix-socket client for the root-owned Touch ID Accessibility broker (`arm`, `tree`, `act`, `disarm`, `kill`, `audit`), including `--host <exact-https-domain>` origin-locked Safari leases (`safari-off` / `safari-on` config switch) and Two-Door `sanctum doctor` probes.
- **Apple Developer, APNs, and Zero-Picker Certificate Renewal (`sanctum apple`)**:
  - Ships `sanctum apple doctor`, `developer`, `asc`, `apns` (auto-inferred Key ID + live Apple JWT verification + `--move`), `screen`, `certs status`, and `certs renew`.
  - `sanctum apple certs renew` mints `Apple Development` automatically via App Store Connect REST API v1 and renews `Developer ID Application` end to end inside the isolated Door 1 `apple-dev` lane after a single sign-in, verifying a strict `codesign` Mach-O canary, retiring replaced expiring copies locally, and zero-shredding temporary keys and CSRs.
- **GTM X Publishing (`sanctum gtm x-auth`, `x-check`, `publish`)**:
  - Adds direct X API v2 OAuth publishing with `t.co` URL length budgeting and pre-publish `sanctum gtm lint` enforcement.

### Fixed

- **Portal Browser Subdomain Allowlist, Comma-Safe Launch Args, and Foreground Activation (`sanctum browser`)**:
  - Expands validated domain entries into `domain,*.domain` for `AGENT_BROWSER_ALLOWED_DOMAINS`, keeps `AGENT_BROWSER_ARGS` comma-free so `agent-browser` never splits `--host-resolver-rules` into blank tabs, and brings `Google Chrome for Testing` to the foreground on headed macOS launches.

### Security

- **Rust Engine Suite `rust-v1.0.10`: Workspace TLS 1.3 Pin (`sanctum haus install`, `sanctum haus update`)**:
  - Advances `DEFAULT_RUST_TAG` to `rust-v1.0.10` (`31` signed `arm64` Mach-O binaries, `SHA-256: 1c88aefda6e499d394ae4524d7c6c153aa7457741ea6acfdd88262ba01a62d95`).
  - Pins `.use_rustls_tls()` in `sanctum-triage` against `hybrid-only` TLS 1.3 `X25519MLKEM768` listeners.
- **Portal Browser Default Idle Window Tightening (`sanctum browser`)**:
  - Lowers `DEFAULT_IDLE_TIMEOUT_SECONDS` from `600` seconds to `180` seconds so idle portal sessions close promptly.

## [1.0.18] - 2026-12-11

### Added

- **Founding Circle Anti-Squatter Invite Token (`sanctum hive join --invite`, `SANCTUM_HIVE_INVITE`)**:
  - Passes paired founder invite tokens (`X-Sanctum-Invite` header and `invite_token` payload) to `hive.sanctum.run` so invited operators can mint `Seed #1` and `Founding Circle` (`#2` through `#10`) Sovereign Seals while automated bot squatters fail closed (`HTTP 403 invite_required`).
- **Public posts (`sanctum gtm`)**:
  - Ships `sanctum gtm lint` (zero em/en dashes, zero AI filler vocabulary, `<280`-char X fold budget, and a check for names of internal parts) alongside `pulse`, `audit`, `campaign`, `stunt`, `welcome`, and `brief`.

### Fixed

- **Apple Silicon Unified RAM Detection under Restricted `LaunchAgent` `PATH` (`sanctum hive`, `hive_pulse`)**:
  - Resolves `/usr/sbin/sysctl` explicitly when background `launchd` environments omit `/usr/sbin` from `PATH`, preventing degraded `arm` / fallback memory reporting on Apple Silicon nodes.

## [1.0.17] - 2026-12-11

### Security

- **Rust Engine Suite `rust-v1.0.9`: Post-Quantum Zero-Fallback, Formal JSON-Schema Decoding & Surface Reduction (`sanctum haus install`, `sanctum haus update`)**:
  - `sanctum-triage`: Installs `aws-lc-rs` as the default `rustls` crypto provider so outbound `proxyd /stats` probes negotiate `TLS 1.3` + `X25519MLKEM768` under `SANCTUM_TLS_KX=hybrid-only`.
  - `proxyd`, `sanctum-mlx`, `sanctum-pq-terminator`: Strict `TLS 1.3` + `SANCTUM_TLS_KX=hybrid-only` enforcement with bidirectional negotiated key-exchange telemetry on `/health`.
  - `sanctum-firewalla`: Native `russh` `:2222` SSH transport negotiating `mlkem768x25519-sha256` with scoped screen-time rule ownership.
  - `sanctum-dench` (`:80` plain-HTTP airlock) is retired in favor of TLS 1.3 `X25519MLKEM768` endpoints (`31` shipped binaries).
  - Signed with Developer ID (`GJ994MN2YF`, hardened runtime + timestamp) and accepted by Apple's notary service before publication (`SHA-256: 8745fbc5627f53845bd9d8aecb035291bfcdfaa57c3cb01d623ab681540fcac5`).
- **Fleet Satellite & Manifest-Pinned Engine Guard (`sanctum update`, `sanctum haus update`)**:
  - Extends the operator-hub guard to declared fleet satellites (`instance.role: satellite`) and manifest-pinned lane installs (`sanctum-mlx.manifest.json`), refusing unforced overwrites before any network download (`sanctum haus update --force` overrides deliberately).
- **Constitutional Externality Gate (`Art. VIII s3`, `sanctum hive swarm`)**:
  - Enforces a parse-level externality gate rejecting work packets targeting external endpoints, unlicensed scraping, or unauthorized third-party traffic before dispatch.
- **Fail-Closed Truncated Backup Logs & Loopback Token Redirect Guard (`sanctum doctor`, `sanctum backup`)**:
  - Fails closed when a backup log is truncated by `SIGKILL` (no completion marker) and forbids HTTP redirects when sending local bearer tokens to loopback model servers.

### Fixed

- **Zero-TCC Backup Receipt & Loopback `mlx_local` Probe (`sanctum doctor`, `sanctum status`)**:
  - Reads signed `Sanctum Backup` receipts without triggering Python TCC prompts, wires loopback `mlx_local` auth probes cleanly, and upgrades GitHub Actions workflows to Node 24.

## [1.0.16] - 2026-12-08

### Added

- **Rust Engine Suite `rust-v1.0.8` (`sanctum haus install`, `sanctum haus update`)**:
  - `sanctum-mlx`: Native `Qwen4-35B-A3B` DFlash2 block-diffusion speculative decoding with zero-replay recurrent rollback (`Qwen4VerifyTrace`), `MADV_WILLNEED` PLE prefetch overlap, bit-exact Apple Metal `grouped_dynamic_convolve` kernel (`max_diff == 0.0` in F32/BF16, kill-switch `SANCTUM_MLX_DFLASH2_METAL_CONV=0`), fused `[x_ctx, x]` K/V projection (`SANCTUM_MLX_DFLASH2_FUSED_KV=0`), hoisted 5-layer `block_mask`, and streak-gated adaptive block depth (`SANCTUM_MLX_DFLASH2_ADAPTIVE=1`, `SANCTUM_MLX_DFLASH2_BLOCK=8`) with startup kill-switch attestation and per-request `bs_hist`/`acc_hist` histograms (`1.771x` geomean decode / `74.15 tok/s`, peak `3.002x`, 200k-trial rejection-sampling gate PASS).
  - `proxyd`: Outbound cloud TLS clients offer post-quantum hybrid key exchange (`X25519MLKEM768`) first, and `/health` measures negotiated TLS groups in both directions.
  - `sanctum-server`: Stamps build provenance into `--version`, `/health.build`, and the startup listening log.
  - Signed with Developer ID (`GJ994MN2YF`, hardened runtime + timestamp) and accepted by Apple's notary service before publication (`SHA-256: 1046999df98beda4d121234a1e27dd8e6d1af6ab972ff192b7386a2dbb6ea597`).

### Fixed

- **7-seat neurodiverse Jedi Council SoT unified across `sanctum council` and `sanctum brainstorm`**:
  - Single `COUNCIL_SEAT_MODELS` source of truth shared between `council` and `brainstorm`, fixing Windu (`council-secure`), Jocasta (`council-crm`), and Cilghal (`cilghal-health`) seat aliases and adding lane-aware fan-out.
- **The plain update no longer replaces the engines of an operator hub (`sanctum update`, `sanctum haus update`)**:
  - On a hub whose engines are deployed one by one by their own lanes, the update treated an old suite record (`~/.sanctum/state/rust-suite.json`) as a suite install. It would have downloaded the public suite, replaced every engine in `~/.sanctum/bin` under the lanes' manifests (with an older build, when the feed is behind the hub) and restarted the core agents. Found on a dry run before a release; nothing was replaced.
  - The suite step is now skipped on an operator hub, and says so. The decision comes before any network call. `sanctum haus update --force` is the deliberate way to install the public suite there.
  - A node that is not an operator hub updates as before.

## [1.0.15] - 2026-12-08

### Security

- **Rust Engine Suite `rust-v1.0.7`: NSA advisory PP-26-4956 applied to the engines (`sanctum haus install`, `sanctum haus update`)**:
  - `sanctum-mlx` now serves TLS 1.3 only, as `proxyd` and `sanctum-pq-terminator` already did. **Breaking for a TLS 1.2-only client** of a node's model server, for example a script on the Python that ships with Apple's command line tools (LibreSSL): move that client to a TLS 1.3 stack before you update the node that serves it. `sanctum update --cli-only` updates the CLI and leaves the engines as they are.
  - Hybrid post-quantum key exchange (`X25519MLKEM768`) stays the first choice, and a classical client still connects. New and off by default: `SANCTUM_TLS_KX=hybrid-only` on `sanctum-mlx`, `proxyd` or `sanctum-pq-terminator` refuses every client without ML-KEM, and an unknown value stops the service at start. Each service logs the policy in force when it starts, and the terminator logs the group each connection negotiated, so you can see who would be cut off before you switch.
  - Dependencies: `serde_json` 1.0.157 (RUSTSEC-2026-0649, RUSTSEC-2026-0650, RUSTSEC-2026-0659) and, in `sanctum-vault`, `ctutils` 0.4.9 (RUSTSEC-2026-0385).
  - The suite is signed with Developer ID and accepted by Apple's notary service before it is published. `sanctum haus install` and `sanctum haus update` verify its SHA-256 before anything is installed.

### Added

- **Tailnet handshake check in `sanctum crypto audit` (`tailnet_pq_handshake`)**:
  - Tailscale 1.106 adds a post-quantum hybrid to the WireGuard handshake, used only when both ends of a tunnel run 1.106 or later. One stale device keeps its own tunnels classical, and until now nothing in the audit showed it. The audit reads, from `tailscale status --json`, the handshake each peer's tunnel last negotiated and names every peer still on classical WireGuard (`WARN`). A node whose own Tailscale predates 1.106 is a `WARN` too. No Tailscale, a stopped tailnet or no handshake on record is a `SKIP`, never a pass.
  - `--probe-tailnet` first sends one ping through the tunnel (`tailscale ping --tsmp`) to each online peer with no handshake on record, so idle phones and tablets are measured as well. The default stays a passive read of the local daemon, and `--skip-network` turns the pings off.
  - A classical tailnet peer now keeps scenario S2 (ECC broken) at `WARN`: that tunnel is what an ECC break would open.

### Fixed

- **TB5 Auto-Dock no longer takes one missed carrier read for an unplugged cable (`sanctum hive tb5 auto`)**:
  - The daemon reads the Thunderbolt bridge's carrier every 5 seconds with an `ifconfig` call limited to 3 seconds. A single slow or failed call counted as a pulled cable: it stopped a healthy cluster, and it released the pause that `sanctum hive tb5 down` sets, so a cluster stopped by hand came back by itself minutes later.
  - A cable now counts as unplugged after three consecutive missed reads (about 10 seconds). A miss that does not last is logged as `carrier_miss:N/3` and changes nothing: no stop, no released pause, no reset of the dock debounce. A cluster whose process died is still stopped on the first tick, for that reason.
  - The log line of a miss names its kind: `ifconfig_timeout`, `ifconfig_rc=N` or `status_not_active`. The first two are a probe that failed; only the last is `ifconfig` reporting the link down.
  - `sanctum hive tb5 down` reads the carrier once to decide whether there is a dock to pause. One missed read there left no pause at all; it now takes three in a row.
  - To hold the cluster down whatever the cable does, the switch remains `sanctum hive tb5 auto off`.

## [1.0.14] - 2026-12-02

### Added

- **Native Rust `sanctum-mlx` Thunderbolt 5 320B Cluster Engine & Zero-Touch Auto-Dock (`rust-v1.0.6`)**:
  - Promoted native Apple Silicon Rust + Metal `sanctum-mlx` (`rust-v1.0.6`) to the default distributed inference engine for `sanctum hive tb5 up`, retiring Python `oMLX` across both single-node coder/draft workloads (`qwen3_next` `oQ3e` + LoRA + `DSpark` speculative decoding) and 2-Mac Thunderbolt 5 sovereign cluster inference (`glm5_next`: `GLM-5.3-Flash-oQ3e-mtp` 320B-A18B MoE, DeepSeek Lightning Indexer top-k sparse MLA, Multi-Token Prediction draft head, heterogeneous 3/4/8-bit `oQ3e` per-tensor quantization, and `PromptCacheFp16` token-prefix KV reuse across distributed ranks).
  - Added `sanctum hive tb5 watch`, `install-autodock`, and `uninstall-autodock` (`haus.sanctum.tb5-autodock`): detects a Thunderbolt Bridge peer link in seconds, parks heavy local LLM daemons while keeping lightweight voice/TTS services online, boots the 2-Mac `:31337` mTLS cluster automatically, and restores solo models cleanly when the cable is unplugged.
  - Tuned TB5 distributed ring transport to bind `127.0.0.1` loopbacks bridged over direct (`ProxyCommand=none`, `IPQoS=lowdelay`) post-quantum SSH tunnels, eliminating macOS Application Firewall prompts and proxy multiplex latency on 120 Gbps Thunderbolt 5 links.
- **Sovereign SSD Cold-Tier Archiver (`sanctum archive ssd`)**:
  - Added `sanctum archive ssd status / plan / run` to move stale build artifacts (`target/`, `.venv`, HuggingFace cache orphans, aged logs) onto an encrypted external APFS Thunderbolt SSD with verified SHA-256 copy-before-delete receipts and symlink preservation.

### Fixed

- **64 GB+ Hub Watchdog TLS Alignment (`sanctum haus install`)**: configured `TEMPLE_MLX_CODER_BASE=https://127.0.0.1:3301` on `haus.sanctum.watchdog` whenever the 64 GB+ mTLS coder cathedral (`haus.sanctum.mlx-coder`) is provisioned, preventing false HTTP-on-TLS health probe warnings.

## [1.0.13] - 2026-11-30

### Added

- **Zero-Dependency LinkedIn Contacts-to-Excel Exporter (`sanctum linkedin export`)**:
  - Added `sanctum linkedin export` (`--out/-o`, `--from-csv`, `--fresh`, `--max-pages`, `--open/--no-open`) to export 1st-degree LinkedIn connections directly to a styled `.xlsx` workbook (`~/Desktop/Contacts_LinkedIn_YYYY-MM-DD.xlsx` with frozen Indigo header, auto-filter, EN/FR `Title at/@/chez Company` split, and clickable profile hyperlinks) using only Python stdlib OOXML when `xlsxwriter`/`openpyxl` are absent.
  - Supports both automated local Chrome/Brave/Arc CDP harvesting (loopback-only `127.0.0.1` WebSocket client with `0700` isolated profile and `0600` resumable checkpoint) and offline LinkedIn `Connections.csv` / `.zip` archive conversion (`--from-csv`, with path-traversal/symlink guards).

## [1.0.12] - 2026-11-30

### Added

- **Dragon-3 on `NousResearch/Arete-27B` (`dragon-3`, `arete-dragon3-e01c1e96e728`)**:
  - Upgraded the default 32 GB+ local Apple Silicon Dragon to `Duckets/Arete-27B-MLX-4bit` + sovereign champion LoRA `arete-dragon3-e01c1e96e728` (sweeping Dragon-2 `57–22`, `p = 0.0001` across all 6 Jedi Trials categories, `+2.33` voice quality, `3.5×` lower propaganda rate, and `77.1%` acting / `100%` counterfactual on 21k-token multi-session HD-dev).
  - Bundled calibrated thinking-OFF Heretic refusal-direction bank (`refusal_dirs_arete27b_v1.safetensors`) alongside legacy `refusal_dirs_38_v2.safetensors`; `sanctum haus install` and `sanctum haus update` stage both into `~/.sanctum/ablation/` and prefer Arete-27B when present.
  - Added `"arete"` cathedral model recognition in `sanctum brainstorm` provenance while preserving `"heretic"` classification for `Arete-27B-4bit-champion-ablated`.
- **Developer-ID Signed & Apple-Notarized Rust Engine Suite (`rust-v1.0.5`, Apple Notary `Accepted`)**:
  - Rebuilt all 32 static Apple Silicon `sanctum-rs` binaries + `mlx.metallib` + Arete-27B & Qwen3.8 ablation banks: ANE prefill fix, daemon hardening, `RUSTSEC-2026-0620` dependency fix, `sanctum-agy-proxy` tool bridge, and `castellan` Thunderbolt 5 park lease support.

### Security

- **Fixes from a security review**:
  - Hardened champion mesh adoption, Merkle root verification, and mandatory post-quantum signing (`Ed25519 + FIPS 205 SLH-DSA-SHA2-128s`).
  - Strict 64-hex SHA-256 and HTTPS host allowlist enforcement on Dragon and Rust suite downloads (`hive.sanctum.run` / GitHub Releases) with fail-closed fallback to pinned release digests.
  - Hardened macOS Keychain secret writes (`security -i` stdin instead of argv), swarm coordinator auth, tracker/UI bounds, and `endocrine tick` LaunchAgent subcommand alignment.

### Changed

- New mesh identities sign with Ed25519 plus FIPS 205 `SLH-DSA-SHA2-128s`. Existing Ed25519 manifests still verify, and a composite signature cannot drop to Ed25519 alone. `sanctum crypto audit` prints `lattice hybrids + hash-based signatures + symmetric S4` and fails that mesh check when SLH-DSA is unavailable. Key exchange stays `X25519MLKEM768`. The S4 PSK armor stays.

### Fixed

- **Thunderbolt 5 Cluster Mode (`sanctum hive tb5`)**: capped `oMLX` prompt cache (`256 MiB`, SSD cache off) and drained `laya` cleanly during TB5 cluster activation.
- **Beta Feedback template**: made `what-broke` optional in `.github/ISSUE_TEMPLATE/beta_feedback.yml` so one-click "Say Hi" submissions are never blocked.

## [1.0.11] - 2026-11-29

### Added

- **Local Dragon "First Breath" greeting in `sanctum haus install`**: waits briefly for local `proxyd :4040` + `sanctum-mlx :1337`, elicits a live 100% offline greeting from your local Dragon, and displays measured `tok/s` + latency (opt-out via `--no-greeting`; fail-soft if Metal shaders are still warming).
- **Historic `Seed #1` & `Founding Circle` celebration in `sanctum hive join`**: displays a dedicated Gold celebration banner and auto-opens the rendered local SVG Sovereign Crest on interactive macOS desktops (never under SSH/CI; opt-out via `--no-open`).
- **One-click Beta Feedback, starter chat chips, and "Expand Your Haus" card in `sanctum ui`**: zero-cloud local dashboard now includes a pre-filled `Say Hi / 1-Line Beta Feedback` button (macro hardware + CLI version + Seal title, zero PII), 3 clickable starter prompts for local Dragon chat, and contextual next-step cards (`sanctum yoda setup`, `sanctum onboard --recipe family`, `sanctum haus seats`), plus SSH-safe browser launch gating.

## [1.0.10] - 2026-11-29

### Fixed

- **Fresh Mac Mini `sanctum yoda setup` / `sanctum update` (`EACCES` on `npm install -g`)**: when Node.js is installed via the signed Node.js Foundation `.pkg` (`/usr/local` owned by `root:wheel`), `npm install -g openclaw@latest` now detects the non-writable global prefix and installs cleanly into `~/.sanctum/npm-global`, resolving `~/.sanctum/npm-global/bin/openclaw` across setup, status, update, and the `haus.sanctum.yoda-signal` LaunchAgent `PATH`.
- **Feedback form & `sanctum bug-report` friction**: enabled `blank_issues_enabled: true` so GitHub honors pre-filled `/issues/new?title=...&body=...` links from `sanctum bug-report` instead of redirecting to `/issues/new/choose` and discarding the report, and replaced truncated issue URL output with the direct un-truncated beta feedback URL for headless/SSH terminals.
- **Live download progress in `sanctum haus install`**: added Rich byte/speed/ETA progress bars when streaming the 186 MB Rust suite and 5–15 GB HuggingFace MLX model shards so first-time installs visibly advance instead of appearing frozen.
- **`sanctum hive tb5 up` exit-code typo**: fixed `ExitCode.USAGE_ERROR` → `ExitCode.USER_ERROR` so strict `mypy` and CI pass cleanly.

## [1.0.9] - 2026-11-27

### Added

- **Thunderbolt 5 Apple Silicon Cluster Mode (`sanctum hive tb5`)**: pool heterogeneous Thunderbolt 5 Macs (e.g. 64 GB + 128 GB = 192 GB unified RAM) on demand:
  - `sanctum hive tb5 status [--probe-tcp]`: auto-discovers live `bridge0` link speed (80/120 Gb/s), Apple `/usr/bin/rdma_ctl` (`jaccl` `<10 µs` RDMA vs `ring`), pooled VRAM budget, verified giant-model recommendations (`Qwen3-235B-A22B-4bit`, `Mistral-Large-123B`, `Qwen3-Next-80B`), and bidirectional macOS Application Firewall TCP diagnostics with exact `socketfilterfw` remediation commands.
  - `sanctum hive tb5 bench`: runs a live 2-Mac GPU `all_sum` 16 KB hop latency and 64 MB bulk bandwidth benchmark across Thunderbolt 5.
  - `sanctum hive tb5 up` / `down`: plans asymmetric pipeline sharding (`32% / 68%`, ~145 GB usable VRAM) or symmetric 50/50 tensor sharding (`~819 GB/s`), persists atomic cluster state in `~/.sanctum/state/tb5-cluster.json`, safely parks local MLX LaunchAgents (`--park-local-mlx`), and unconditionally restores them on failure or `down`.

### Fixed

- `sanctum hive swarm` finds your client certificate by its pattern (`clients/*-cli.crt`), whatever your Mac is called.

## [1.0.8] - 2026-11-27

### Added

- **Sanctum Hive Compute Grid (`sanctum hive swarm`)**: collective Apple Silicon GPU & unified RAM collaboration across sovereign Sanctum Hauses with zero remote code execution and zero tokens/coins:
  - **Zero-RCE payload guard + Trust Zones (`open_hive` vs `trusted_circle`)**: strict per-task allowlists (`inference_map`, `eval_benchmark`, `diloco_step`, `pipeline_stage`), 64 KiB payload caps, recursive execution-key/traversal blocking, and mathematical exclusion of `pipeline_stage` from `open_hive`.
  - **Post-Quantum composite signatures**: domain-separated `Ed25519 + NIST FIPS 205 SLH-DSA-SHA2-128s` manifests & results with loopback-locked HTTP coordinator (`127.0.0.1:8788`, fail-closed non-loopback bearer auth, designed behind `sanctum-pq-terminator --psk-file`).
  - **Byzantine quorum & DiLoCo federated LoRA**: multi-node redundant verification (`--redundancy 1..5`) that slashes lying outliers into `probation`, plus low-communication DiLoCo outer-delta aggregation with local improvement gating and `3.0x` trimmed-median L2-norm outlier filtering.
  - **BitTorrent-style reciprocal compute ledger**: tracks contributed vs. consumed `gpu_seconds`, priority tiers (`vanguard`, `contributor`, `seed`, `probation`), and self-proving `sanctum hive swarm drill --live-mlx`.
- **Notarized Rust Engine Suite fallback bumped to `rust-v1.0.4`**: includes `sanctum-pq-terminator --psk-file` and `sanctum-vault-armor` v2 GF(256) Shamir symmetric armor.

## [1.0.7] - 2026-11-27

### Added

- **Post-Quantum & Crypto-Apocalypse S1–S4 Hardening**: ECDSA P-384 365-day local PKI minting, `CompositeSlhDsaEd25519Signer` (NIST FIPS 205 `SLH-DSA-SHA2-128s`), and `sanctum crypto audit` 4-scenario survival scorecard.

## [1.0.6] - 2026-11-26

### Added

- **Unified Sovereign Typography (`Bricolage Grotesque` + `Instrument Sans` + `IBM Plex Mono`, SIL OFL 1.1, 100% local / zero CDN)**:
  - `sanctum ui` (`127.0.0.1:1119`) and local Sovereign Seal SVG crests (`~/.sanctum/seals/sovereign-seal.svg`) now render in the unified Sanctum type stack (`Bricolage Grotesque` display, `Instrument Sans` body, `IBM Plex Mono` telemetry/code).
  - `sanctum haus install` automatically installs the three open-source font casks locally via Homebrew (`font-bricolage-grotesque`, `font-instrument-sans`, `font-ibm-plex-mono`) so every Sanctum node gets matching local typography with zero cloud requests.
- **Apple Notarized Rust Engine Suite (`rust-v1.0.3`, Apple Notary `Accepted`)**: all 32 Developer-ID signed `sanctum-rs` binaries are notarized with Apple's cloud notary service so macOS Gatekeeper accepts them cleanly with zero quarantine warning on fresh Macs.

## [1.0.5] - 2026-11-26

### Added

- **Sovereign Seals (`Seed #1 — First Beyond the Walls` & `Founding Circle #2–#10`)**:
  - `sanctum hive join` now receives and locally persists (`~/.sanctum/seals/sovereign-seal.json`, mode `0600`) an HMAC-SHA256 verifiable, zero-PII Sovereign Seal minted by `https://hive.sanctum.run` — reserving **`Seed #1 — First Beyond the Walls`** for the very first Mac outside the Founder's Fleet (`Seed #0`) and **`Founding Circle #2–#10`** for the next nine.
  - `sanctum hive seal` (`--open`, `--verify CODE`, `--json`): renders your Obsidian & Gold Sovereign Seal in the terminal, exports a zero-dependency local vector SVG crest (`~/.sanctum/seals/sovereign-seal.svg`), and verifies any claim code against `hive.sanctum.run/verify-seal` with zero PII.
  - `sanctum ui`: automatically unlocks the **Sovereign Gold Theme**, header crest badge, and one-click **"Download Sovereign SVG Seal"** export when a local Seal is present (never exposes private `claim_code` or `signature` to `/api/snapshot`).
  - `sanctum bug-report`: automatically includes your public Hive Seal title (zero PII) so Seed #1 and Founding Circle beta reports stand out immediately.

## [1.0.4] - 2026-11-26

### Added

- `sanctum ui`: local zero-cloud web dashboard (`127.0.0.1:1119`, CSRF-protected) surfacing live health of all 12 `sanctum-rs` Rust services, Castellan unified-memory headroom, `$0` subscription proxy status, disk snapshot, one-click redacted bug-report copy, and interactive local Dragon/Council chat over loopback TLS.
- `sanctum bug-report`: one-command diagnostic collector (`--summary`, `--no-open`, `--json`) that scrubs API keys, tokens, emails, phone numbers, home usernames, and private/tailnet IPs, copies the Markdown report to the clipboard, and opens a pre-filled GitHub issue.
- `sanctum haus seats`: inspect and enable `$0` flat-rate subscription proxies (`sanctum-grok-proxy :4200`, `sanctum-agy-proxy :6543`, Claude Max `:3456`) wired directly into `proxyd` with local `council-mlx` fallbacks for full multi-family Jedi Council neurodiversity at `$0` API spend.
- Pre-compiled macOS Apple Silicon Homebrew bottles (`brew install` / `brew upgrade` in ~4 seconds instead of compiling Rust wheels from source).

### Fixed

- `sanctum haus status` and `mlx_health()` now resolve both fresh-hub (`certs/client.crt`) and per-service (`certs/clients/*.crt`) mTLS client certificate layouts.

## [1.0.3] - 2026-11-26

### Added

- `sanctum haus install | status | start | stop | update | heartbeat`: full hub-parity installer for a virgin Apple Silicon Mac — deploys all 32 Apple Developer-ID signed `sanctum-rs` Rust binaries + `mlx.metallib` + `refusal_dirs_38_v2.safetensors` (`rust-v1.0.3`, zero Homebrew dylibs), mints unique per-machine mTLS PKI (`~/.sanctum/certs/`) + local IPC tokens + Keychain `sanctum-proxy-client`, initializes Memory Vault (`~/.sanctum/memory/`, `:18097`) + cathedral KV prewarm + ablation vectors (`:6669`), downloads Qwen3.8-27B + `dragon-2` champion LoRA (`qwen-haus-dragon-193d2d7407ec`) + secondary Coder 9B cathedral (`:3301` on 64 GB+ Macs, or 9B single cathedral on 16 GB), writes portable `proxyd`, Castellan `capacity.yaml`, `msg-bus`, and `instance.yaml` (`role: hub`) configs, and installs up to 16 auto-starting macOS LaunchAgents (`sanctum-presidio`, `sanctum-memory`, `sanctum-mlx`, `sanctum-mlx-coder`, `proxyd`, `sanctum-force-flow`, `sanctum-msg-bus`, `sanctum-chitti`, `sanctum-thalamus`, `sanctum-triage`, `sanctum-pressure-valve`, `sanctumd`, `castellan`, `sanctum-chi`, `endocrine-gland`, `r2d2`).
- `sanctum yoda setup` and `sanctum yoda chat` now default to the native Rust engine (`https://127.0.0.1:4040/v1` via `proxyd` → `sanctum-presidio` → `sanctum-mlx` mTLS `:1337`), injecting `NODE_EXTRA_CA_CERTS=~/.sanctum/certs/ca.crt` and `--cli-path` for `signal-cli`, with automatic fallback to standalone Python Dragon (`--backend dragon`).
- `sanctum dragon install` now defaults to the Rust `sanctum-mlx` runtime (`sanctum haus install`), keeping `--runtime python` available for standalone `mlx-lm` installs.
- Unified `sanctum update` now upgrades `sanctum-cli`, the `sanctum-rs` Rust engine suite (`rust-*`), Dragon champion adapters (`dragon-*`), and Yoda/Signal in one self-tested command.

## [1.0.2] - 2026-11-26

### Added

- `sanctum dragon install | chat | serve | start | stop | status | update`: one-command installer and updater for the Jedi-Trials-verified local Sanctum Dragon (`dragon-2` champion `qwen-haus-dragon-193d2d7407ec` + `mlx-lm 0.32.2` on 32 GB+ Macs, automatic `Qwen3.5-9B-4bit` tier on 16 GB Macs, strict SHA-256 verification and ZipSlip protection).
- `sanctum yoda setup | status | chat | update`: guided Yoda-on-Signal installer (`signal-cli` + `openclaw@latest` + `@openclaw/signal` + isolated `sanctum-yoda` profile + LaunchAgent), with clear dedicated-bot-number guidance and an operator-haus guard so production hubs are never touched.
- Unified `sanctum update`: upgrades `sanctum-cli` via Homebrew plus any installed Dragon champion (`dragon-*` + `mlx-lm`) and Yoda/Signal stack (`signal-cli` + `openclaw@latest`), gated by `sanctum self-test` (use `--cli-only` to skip optional components).
- `sanctum status` now flags both newer `sanctum-cli` and newer Dragon champion releases from `https://hive.sanctum.run/latest.json`, and Hive Pulse anonymously reports `dragon` / `yoda-signal` module slugs when opted in.

## [1.0.1] - 2026-11-26

### Added

- Opt-in Sovereign Hive Pulse (`sanctum hive join | leave | status | stats`) backed by the publicly auditable zero-PII Cloudflare Worker at `https://hive.sanctum.run` (stores anonymous node ID, chip, RAM, macOS version, country code, CLI version, and active module slugs — zero IP, zero hostname, instant erasure via `sanctum hive leave`).
- Interactive opt-in Hive Pulse prompt at the end of `sanctum onboard` (interactive TTY only; never prompts under `--yes` or non-TTY scripts), plus 24h-throttled opt-in heartbeats on `sanctum status` and `sanctum backup`.
- Lightweight zero-ID daily update check (`GET https://hive.sanctum.run/latest.json?v=<version>&os=macos`, max 1×/24h on interactive `sanctum status`; opt out cleanly via `SANCTUM_NO_UPDATE_CHECK=1`).

## [1.0.0] - 2026-11-23

Sanctum 1.0, in beta: we're looking for beta users.

### Added

- Keyless Sigstore OIDC release signing (`cosign sign-blob` `.sigstore.json` bundles) and SLSA build provenance (`actions/attest-build-provenance`) in `.github/workflows/release.yml`, with tag-vs-`pyproject.toml` version verification and closed-loop signature verification prior to GitHub Release upload.
- `sanctum tailnet` LWCR CDHash daemon-skew classifier and upgrade hint; Gemini subscription proxy mode (`sanctum_cli.providers.gemini`).
- `instance.role` declares what a machine is: `satellite` for a contained remote site (a second haus that runs its own local brain and none of the hub services), `hub` for the primary haus. A declared role decides the tier everywhere: model manifests on disk no longer make a satellite look like a hub, and a declared hub is graded as one before its services leave anything on disk. Without a role, the tier is still inferred from what is on disk. Every role reader (the haus gate, `self-test`, `doctor`, `setup`, `service-user`) reads the role the same way, from the raw YAML: it counts only when it is exactly `hub` or `satellite` in a top-level `instance:` block of keys (a `!!set` is not one). A character PyYAML refuses (such as an escape code or a BEL) is read as an unknown character, which is never part of `hub`, `satellite`, `role` or `instance`: one in a comment hides nothing, and one inside a key or value breaks that key or value; where it cannot stand (inside a tag, an anchor or alias name or a block scalar's header, or right after a quoted value, a flow collection or a key's colon) it is a syntax error like any other, so a role after it is not read. Another value that fails the schema does not hide the role, and neither does one that cannot be built (such as `since: 2026-02-30`): the role is then read off the parsed YAML nodes, without building any value. A file PyYAML cannot load as one document (a syntax error, such as a tab indent; an undefined alias; a second document) is read off the parser's events, without following aliases or `<<` merges: a role written before the first syntax error is read; one after it, or only in a second document, is not. A `role` whose value the error cuts off (an unclosed quote, say) reads as no role, but a plain value ends where PyYAML ends it, before the error: at a tab or a `: `, and inside braces also at `,`, `?`, `[`, `]`, `{` or `}`. So `role: satellite<TAB># note`, `role: hub<TAB>x` and `role: hub: x` read as the text before the tab or colon, and `{role: hub]` reads `hub`. A file that is not UTF-8 reads as having no role.
- `sanctum self-test` grades a satellite on its own profile: `tier` is `satellite` in `--json` and the headline, and the hub probes (cathedrals, proxyd, proxy key, Force Flow, service user, chitti, TCC, R2D2, audit log) report n/a instead of failing.
- On a satellite, `self-test` probes the local brain: `GET /models` on the `router.default` backend, using the router's keys (`ca_cert_path`, `client_cert_path` and `client_key_path` for mutual TLS on an `https` url; `api_key_env` names the variable whose value is sent as a bearer token). A 401/403 counts as answering, with a note on the key. Each of these failures says what to fix in one line: a missing or malformed `router:` block (with the expected shape), a `router.default` that is not a string, the pre-release `ca`, `client_cert` or `client_key` keys without their new names (`ca_cert_path`, `client_cert_path`, `client_key_path`; they are never read, so the probe fails with the rename to make instead of running without them), TLS paths on an `http` url, a missing or passphrase-protected key (never an OpenSSL prompt), a handshake that needs a CA or a client certificate, a 404 (base-path hint) and any redirect. The probe ignores proxy settings, follows no redirect and never sends the token anywhere else; the token is trimmed of surrounding whitespace, a value with a control character fails before any request, and the token never appears in the output.
- `self-test` reports a locked Vault Armor volume wherever `~/.sanctum/vault-armor/manifest.json` exists. It runs `/usr/sbin/diskutil` by absolute path.
- The other commands follow the role. On a satellite, `doctor` no longer expects Force Flow or the service principal, `service-user check` and `status` report n/a without suggesting an install, `service-user install` refuses with a configuration error (exit 5) because the service principal is hub-only (so do `python -m sanctum_cli.service_user install` and the root step it runs under `sudo`, which reads the role from the operator's own `instance.yaml`), `setup` shows only the basic panes, and the service-principal step of `onboard --recipe operator` prints n/a and writes or asks nothing. Each install path loads an existing `instance.yaml` before it reads the role, so a file that does not load (such as one with `since: 2026-02-30`) stops the install with a configuration error (exit 5) naming the problem, whatever its role, and nothing is installed or written.
- On a satellite, the hub's services are not here, so `council`, `chat`, `code`, `brainstorm`, `endocrine` and `bridge` print the "needs a full Sanctum haus" banner (exit 0) instead of running, and a bare `sanctum` in a terminal prints its status line and no longer opens the council chamber (it prints no banner). The satellite's own mTLS CA (for its local brain), the council and bridge environment variables (`SANCTUM_PROXYD_*`, `SANCTUM_COUNCIL_URL`, `SANCTUM_BRIDGE_URL`) and a bridge Keychain entry no longer pass for the hub there. `SANCTUM_HAUS_ON_SATELLITE=1` (or `true`, `yes`, `on`) restores the usual detection for a satellite that can reach the hub's council and bridge; the banner names it. `screen-time`, `devices`, `schedule`, `agent` and `proxy` keep their own checks (a satellite's `devices.yaml` and `haus.sanctum.*` agents are its own).
- `sanctum init --role satellite|hub` writes the role, and `init` now edits an existing `instance.yaml` in place where it used to report "already exists". A file without an `instance:` block gets one (the name is chosen as for a new file: `--name`, the hostname default under `--yes`, else a prompt). An existing block gets just the requested `name` / `role` changes, printed as old -> new. Comments, key order, a UTF-8 BOM and line endings are kept, the result is re-parsed before it is written (comparing each value shared through an alias once, so aliases that double level after level, `b: [*a, *a]`, `c: [*b, *b]`, ..., stay fast), the write is atomic and keeps the file's mode, and the original is saved to `instance.yaml.bak`. An existing slug never changes (it names the haus's buckets and URLs); a block without one gets a slug derived from its name. A file the editor will not change safely (a flow-style, tagged, anchored or aliased `instance:`, a single-value or list `instance:`, a second `instance:` key, or a key the edit changes that appears twice inside the block) is left untouched and the lines to add by hand are printed; anchors and duplicate keys elsewhere in the file do not stop an edit, since the re-parse must still match; a single-value or list `instance:` is refused before `init` asks for a name. A file that parses but fails the schema exits 5 with the schema error, also when there is nothing to change. Names, paths and values are printed exactly as written, never as Rich markup.
- `sanctum vault-armor status`, `self-test`, `unlock` and `lock` run the same subcommand of the `sanctum-vault-armor` binary (`~/.sanctum/bin/sanctum-vault-armor`, or the path in `SANCTUM_VAULT_ARMOR_BIN`) and print what it reports. `status` is a table of the vault ID, mode, threshold, cipher suite, state (`UNLOCKED & MOUNTED` when the volume is mounted and not locked, else `LOCKED`), volume UUID, mount point and 1Password escrow item, with a row per witness probe the binary returns (`DLEQ OK` or `UNREACHABLE/DENIED`); `--probe-witnesses` is passed on to it. `self-test` prints `PASS` when the binary's self-test exits 0. `unlock` passes on `--wait <seconds>` (default 0) and an optional `--extra-share <file>`, and prints the volume name, mount point and last action. `lock` prints the volume name and UUID. With `--json`, each prints the JSON object the binary printed instead: its output from the first `{` to the end when that is one JSON object, else `{"raw": ...}` holding the output. The binary gets 45 seconds for `status`, 20 for `self-test` and `lock`, and `--wait` plus 20 (at least 30) for `unlock`. A missing binary, one that is there but cannot be run (no execute permission, or not a program this Mac runs), a timeout or a failed run is an `error:` (exit 4); the `fix:` says to build the binary when it is missing, to make it executable (`chmod +x`) or rebuild it when it cannot be run, and points at the break-glass `diskutil apfs unlockVolume SanctumVault` when a run fails.

### Fixed

- `sanctum node resolve` no longer answers for an offline tailnet peer with the roster's LAN `host` (a site address that can be a different machine at another site): it reports the peer offline, and a node with a tailnet name is never reached by a bare LAN address.
- `sanctum node adopt` no longer names a node from the remote machine's own hostname: the name is `--name` or the machine's `~/.sanctum/.node_id` (a mismatch or neither is refused), adopt never overwrites an existing roster row unless it is the same satellite re-adopted explicitly with `--name` (a name that comes only from the machine's `.node_id`, a hub row, or a row for a different machine is refused), and a row it does write is merged and written atomically (temp file, fsync, rename) instead of replaced.
- `deploy/ahsoka-agent-deploy.sh` no longer starts or targets a plain-HTTP brain on :1338: it deploys the mTLS-only `sanctum-mlx` brain (`--no-plain`, `:6502`, the node's `~/.sanctum/certs`), health-checks it over https with the client certificate, points the agent at `https://127.0.0.1:6502/v1`, and refuses (before touching the node) without the client certificate, key, CA and provider TLS settings, and on the node without a tailnet IP or the certificate files, or when an older plain daemon or provider is already there.

### Changed

- `sanctum init --force` saves the file it replaces to `instance.yaml.bak` and writes the new one atomically, keeping the file's mode.
- The service-principal step of `onboard --recipe operator` no longer writes the plists or offers the install on a machine with neither a declared hub role nor hub artifacts, where the check does not apply. It prints n/a with the reason and points a new hub at `sanctum init --role hub`.

### Fixed

- `sanctum self-test` (`probe_r2d2_heartbeat`) now attaches the local `control-plane-ipc.token` Bearer credential when querying `chitti` (`:2188`), fixing false 401s on hardened Sanctum 1.0 hosts.
- `sanctum service-user` binds the `memory-vault` plist template to `127.0.0.1`; declared the `websocket-client` dependency explicitly; fixed endocrine gland beat timing (`GLAND_DOWN` deferrals) and cloud restic status timeout.
- `instance.yaml` problems are configuration errors, not tracebacks, wherever the file is read through `config.load()` or `config.load_raw()`: `config validate` and the other commands that load the config, `init`, `service-user install`, the `sanctum node` commands that need the roster, and the reads and writes of `instance.yaml` in `onboard`, the `setup` Setup Assistant, `mesh` and the last step of the `cloud setup` wizards (R2, B2, Google Drive), which saves the new backup target. An unreadable file, one that is not UTF-8 and one nested too deeply for PyYAML are reported by name, and a value PyYAML cannot build (an impossible date such as `2026-02-30`, `!!int ""`, `!!bool maybe`) by file, line and value, each with a fix. With several bad values, the first date, number or true/false value in the file that PyYAML cannot build is named with its own reason, and a `<<` merge key is never blamed for a bad value after it. `config.instance_value()` returns its default for all of these instead of raising, so they no longer crash every command while the CLI imports. The Setup Assistant's family pane reads screen-time's `devices.yaml` the same way: a file it cannot read, one that is not UTF-8, one nested too deeply and a value PyYAML cannot build get an error reply naming the file (and the line), where they used to crash the pane's request.
- An empty `cli:` block in `instance.yaml` (no value, or `~`, as a template whose `cli:` keys are all commented out leaves it) is read as no `cli` settings, each at its default. In 0.15.5 `config.load()` refused it as a schema violation: `config validate`, the `cloud setup` wizards and the other commands that need the config stopped (exit 5), `self-test` failed its config probe, and `brainstorm` and `council` ran without telemetry.
- A `SANCTUM_INSTANCE_FILE` that starts with an unknown `~user` (such as `~nosuchuser/instance.yaml`) is taken as the literal path. In 0.15.5 every command, even `sanctum --version`, stopped with a traceback as the CLI started.
- A read-modify-write of `instance.yaml` no longer replaces a file it could not read with just its own keys (the Setup Assistant's backup pane did this for any file it could not parse; `node adopt`, `ensure-hub` and `declare-peer` and the `onboard` steps for a file whose top level is not a mapping; `mesh` for invalid YAML). It reports the file and leaves it as it was; `mesh`, whose writes are best-effort, prints a note and carries on. The Setup Assistant's AI pane loads `instance.yaml` before it stores a key, so a file that does not load leaves nothing in the Keychain. Its family pane no longer replaces a `devices.yaml` whose top level is a list or a single value with just the family block.
- The last step of the `cloud setup` wizards (R2, B2, Google Drive), which saves the new backup target, is one step shared by all three: it saves the original's exact bytes to `instance.yaml.bak.<stamp>` with the file's own permissions, then replaces the file atomically, keeping its permissions and owner, and writes through a symlinked `instance.yaml`; a read-only one is reported (exit 5) and left as it was. In 0.15.5 the backup was rewritten as text (CRLF line endings were lost), both files got default permissions, and a symlinked `instance.yaml` was replaced by a plain file, leaving the file it pointed to unchanged. A `cli` or `cli.cloud_backup` that is not a block of keys is a configuration error (exit 5) that leaves the file as it was and prints the entry to add by hand; only a key with no value (or `~`), or `{}`, counts as absent, so any other empty or false value is refused too. In 0.15.5 this step silently replaced an empty or false value (`[]`, `''`, `false`, `0`, `0.0`, an empty set) with a block holding the new entry, and any other value that is not keys (a non-empty string, list or set, a non-zero number, `true`) was a traceback, except that B2 and the Google Drive primary slot printed `cli: must be a mapping` for such a `cli`. Each wizard checks the file against the schema when it starts. That check now accepts an empty `cli:` block (no value, or `~`), which the last step then fills, and still refuses every value the last step refuses, so the last step meets one of those only in a file changed while the wizard ran.
- `cloud setup --backend gdrive` writes `instance.yaml` once, so its `instance.yaml.bak.<stamp>` holds the file as it was before the wizard. Filling the primary slot used to write the file twice, usually within the same second, and then the backup of the half-written file replaced the backup of the original.
- `sanctum node names` prints its cheat sheet and exits 0 when `instance.yaml` cannot be read: the live roster is optional, so a dim note in its place names the problem (in 0.15.5 it stopped with a traceback). The cheat sheet's example line `aliases: [alice-mbp]` shows its list, which Rich used to swallow as markup, and roster names print as written.
- A roster row whose `aliases:` is not a list (a single name, a number) counts as having no aliases in `node names` and the other `node` commands that read aliases (`resolve`, `route`, `validate` and the rest), and an alias written as a number is read as text. In 0.15.5 a number in place of the list crashed them, a single name counted as one alias per letter, and a number in the list could crash `node validate`.
- Errors print their `error:` and `fix:` lines exactly as written: a path or value in brackets (`[site]`, `"[bold]x"`) is no longer swallowed as Rich markup, and a long line is soft-wrapped, so a path never breaks mid-word. This covers every command that reports through the CLI's top-level handler, and the `node`, `net`, `link`, `tailnet`, `mesh` and `service-user` commands, which have reporters of their own.
- Renaming the box in `sanctum setup` uses the same in-place editor as `init`: the slug no longer changes with the name, and comments and the other blocks are kept.
- `sanctum service-user install` reports a failure as one `error:` / `fix:` pair with its exit code instead of a traceback.
- `self-test --json` includes `tier` and `not_applicable` when `--only` matches no probe.
- The test suite is hermetic: the suite no longer reads the developer's `instance.yaml`, `devices.yaml` or certificates, and no longer writes the plists of the service user into the real `~/.sanctum/launchdaemons`. `tests/conftest.py` points `SANCTUM_INSTANCE_FILE` at each test's fake home (and at an absent file during collection), points the TLS CA variables (`SANCTUM_PROXYD_CA`, `SANCTUM_COUNCIL_CACERT`, `SANCTUM_COUNCIL_CA`) at a throwaway CA it mints before collection on every machine, whatever the shell exports, and pins `service_user.operator_home()`. The `devices.yaml` paths are resolved when used rather than at import, and the plist test checks that pin before it writes anything, so it fails rather than write into a real home.

### Security

- **Fixes from a security review**: `sanctum` refuses to start from a world-writable path; hardened CSRF/origin checks on `sanctum setup`, fail-closed TLS on `brainstorm`, R2/restic env isolation, `sanctum heal` dir trust, pubkey probe validation, `FSL-1.1-Apache-2.0` license unification, and CI actions pinned by SHA.
- `sanctum node resolve`, `node vault-host`, `node route` and `node export-council` find a tailnet machine by its MagicDNS name only. In 0.15.5 they also matched the host name each machine reports for itself, and a machine listed later replaced one listed earlier under the same name unless it was offline, this machine included: any machine on the tailnet, such as a compromised satellite, could set its host name to the hub's (`home`) and take the hub's place, so `node resolve home` and `vault-host` printed the satellite's address as the hop, `route` sent work to it and `export-council` wrote it into the council-router overlay. Now a machine without a MagicDNS name in this tailnet (one shared in from another tailnet included) is not found by a short name, this machine's own MagicDNS name always resolves to itself, and two machines listed under one name are never told apart by which one is online, since a satellite can always be online: resolving that name fails with `ambiguous tailnet name '<name>': 2 tailnet machines claim it (...)`, naming each machine's MagicDNS name and Tailscale ID (exit 3; `vault-host` exits 1), and no other name, `tailscale ip` lookup or configured `host` is tried. A machine tagged `tag:satellite` no longer answers for a roster node that is not a satellite: one whose `type` is anything else (`hub`, `mobile`), or one without a `type` that another node names as its `sync.hub` or that offers `vault_authority`. Resolving such a node fails the same way, with `node '<name>' is not a satellite (...), but tailnet name '<name>' belongs to a machine tagged tag:satellite (...)`; `route` prints that line in place of the address, `export-council` leaves the node's host as written and says why on stderr, and `route` no longer counts that machine, or an ambiguous name, as the node being online. A satellite still resolves to its own machine. A roster `host` that is an IP address is used as written, no longer looked up as a machine named after its first number (in 0.15.5 a machine named `192` answered for `host: 192.0.2.50`). A replacement machine that the control plane named `home-1`, because the old `home` is still listed, no longer answers for `home`: remove the old machine and rename the new one in the Tailscale admin console, or add `home-1` to the node's `aliases:`.

## [0.15.5] - 2026-10-01

### Added

- `sanctum mesh send` and `sanctum mesh receive` move one signed file across the tailnet. The receiver checks the signature and the sha256, saves the file, and does not run it.
- `sanctum mesh join --tribe <key>` puts a friend's Mac on the trusted tribe tag. A haus node that already carries an admin, host, or mobile tag refuses the switch. Champion pull still goes through eval and the sandbox.

### Security

- The `sanctum` command refuses to run (exit 4) when its binary (symlinks followed), or any directory above it, is world-writable; only `sanctum --version`, `sanctum --help` (`-h`) and Typer's shell completion (its `--show-completion` and `--install-completion` options, and the completions a shell asks for) still answer; a mistyped command or option still gets the usage error (exit 2).

## [0.15.4] - 2026-08-07

### Added
- **`sanctum service-user`** — greenfield hive service principal install (user `sanctum`,
  LaunchDaemons for proxyd / force-flow / memory-vault). Packaged plists;
  the 3 programs themselves must be on the Mac already. Operator onboard gate + self-test + doctor.

## [0.15.3] - 2026-07-24

### Added

- `sanctum upgrade` also looks at the Python folders of the training and voice programs.

## [0.15.2] - 2026-07-24

### Removed

- `gemini-cli` is no longer in the list of `sanctum upgrade`.

## [0.15.1] - 2026-07-20

### Fixed

- `sanctum upgrade` now invokes a venv's pip as `<venv>/bin/python -m pip` instead of the `bin/pip` console script, whose shebang bakes in the venv's original path — a relocated/renamed venv (e.g. a satellite mlx venv) has a working python but a broken pip binary, which made upgrade report the tool absent.

## [0.15.0] - 2026-07-19

### Added

- `sanctum upgrade` — toolchain currency in one command. Inventories every
  tool sanctum rides on (brew formulae, npm globals, pip venvs) against a
  curated registry, resolves the latest *stable* version per manager (brew
  bottles, npm `latest` dist-tag, pip final releases — never beta), and
  prints an old→new plan table tagged by what each tool makes sanctum
  (smarter/safer/faster). Check mode is read-only and exits 1 when upgrades
  exist (sentinel/cron-friendly); `--apply` upgrades one tool at a time,
  re-probes the installed version (honest-verify), runs per-tool
  post-checks, prints restart hints for daemons riding on what changed, and
  finishes with the `sanctum self-test` gate. Respects `brew pin` as HOLD;
  npm install-aliases (`denchclaw@npm:openclaw`) are recognized and upgraded
  through the alias. `--only`, `--json`, `--skip-self-test` supported.

## [0.14.1] - 2026-07-03

A better first install: `sanctum onboard` no longer stops
without `restic`.

### Fixed

- `sanctum onboard` no longer hard-fails (`EXIT=1`) on a machine without
  `restic`: the "Your Data" backup chapter now skips gracefully. Only the
  missing-`restic` case is swallowed; every other setup error still surfaces.

### Changed

- Home Assistant is looked for at `homeassistant.local`; set `HA_GREEN_URL` for another address.
  The Tailscale suffix comes from your own `tailscale status`. Set the hardware address with
  `HA_GREEN_MAC` (empty at first) and the second network with `SANCTUM_OOB_PREFIX`.


## [0.10.2] - 2026-06-19

A small release with 1 more setting.

### Changed

- The path of the Firewalla SSH key is a setting in `instance.yaml` (`firewalla.ssh_key`).

## [0.10.1] - 2026-06-19

3 more settings, and the SPEC's security model now says
what the CLI does today.

### Changed

- **The GitHub owner, the deadman heartbeat repo, and the bridge URL are settings.** They come from
  `~/.sanctum/instance.yaml` (`vcs.github_owner`, `vcs.deadman_repo`, `secrets.cloudflare_bridge_domain`)
  or, for GitHub, from the signed-in `gh` user. When nothing is set, a clear error names the setting.
  The generated host-backup README shows the *resolved* owner in its clone command.
- **The council knows your name.** Your name and the name of your Mac come from
  `instance.yaml` (`notifications.owner_name`, `instance.name`).
- **Corrected SPEC security-model overclaims.** `sanctum update` is documented
  as a Homebrew-tap upgrade gated by a post-upgrade self-test (Sigstore/cosign
  signing is a v1.0 roadmap item, not implemented); the install-path /
  world-writable-dir self-check is moved to roadmap (not implemented); and
  provider-transport security is described accurately (mTLS/CA-pinning on the
  local proxy, standard certificate-validated HTTPS to Anthropic/Google, no
  public-endpoint pinning).
- **Docs accuracy** — the cloud-setup wizards are described as `rich.prompt`
  guided flows (Textual was the original design, never adopted); the README
  install is now the single-line `brew install ogilthorp3/sanctum/sanctum-cli`
  (auto-taps) matching every other doc.

## [0.10.0] - 2026-06-19

First public beta. The headline is honest packaging: one license, one version, a
real end-user install path, and a clean line between the beta-safe command set and
the commands that need a full Sanctum haus.

### Added

- **`sanctum net optimize`** — single-NAT / DMZ topology wizard that detects
  double-NAT behind an ISP gateway and walks the operator through fixing it
  (for Bell: the `/1` route trap, 1492 PPPoE MTU, PPPoE alternative).
- **`sanctum net speedtest`** — an honest throughput doctor with fail-soft truth
  reporting rather than optimistic numbers.
- **`sanctum init`** — scaffolds a minimal, valid `~/.sanctum/instance.yaml` so a
  fresh Mac can run the CLI without hand-writing YAML; `sanctum onboard` now
  bootstraps the config on first run automatically.
- **Endocrine system** (the seventh organ) — a read-only council disposition /
  creativity regulator; `sanctum endocrine` is its control surface. Off by
  default and byte-identical to before until a gland is running.
- **Continuous integration** — GitHub Actions runs ruff + mypy + pytest on every
  push and pull request.
- **Haus-only command banner** — commands that require the full Sanctum haus
  (`brainstorm`, `council`, `chat`, `code`, `bridge`, `proxy`, `agent`,
  `screen-time`, `devices`, `schedule`, `endocrine`) now detect missing infra
  cheaply and print a clean "needs a full Sanctum haus" banner, exiting without a
  traceback. Commands an operator with the haus runs are unaffected.
- `SECURITY.md` (vulnerability-disclosure policy) and this `CHANGELOG.md`.

### Changed

- **License reconciled to FSL-1.1-MIT** — the Functional Source License 1.1 with
  an **MIT** future grant (converts to MIT two years after release). The
  `LICENSE` file, `pyproject.toml`, and the README now agree; the previous
  `Proprietary` / Apache-future-grant mismatch is gone.
- **Version single-sourced and bumped to 0.10.0** — `__version__` derives from the
  installed package metadata, so `sanctum --version` always tracks `pyproject.toml`.
- **README rewritten** — adds an end-user **Install** section (`brew install` and
  the `curl … | sh` one-liner) above the development flow, and the **Status**
  section now reflects the shipped command set instead of the old bootstrap claim.
- Council + self-test transport moved to CA-pinned TLS (`https`) against proxyd.
- restic / onboard hardening: hermetic cloud-setup precheck, `0600` state files,
  fan-out truth and fail-soft honesty across the CLI.

### Fixed

- self-test coder-cathedral probe repointed `:1338` → `:3301` (the retired
  coder-14b stale endpoint).

[Unreleased]: https://github.com/sanctum-haus/sanctum-cli/compare/v1.0.26...HEAD
[1.0.26]: https://github.com/sanctum-haus/sanctum-cli/compare/v1.0.25...v1.0.26
[1.0.25]: https://github.com/sanctum-haus/sanctum-cli/compare/v1.0.24...v1.0.25
[1.0.24]: https://github.com/sanctum-haus/sanctum-cli/releases/tag/v1.0.24
[1.0.0]: https://github.com/sanctum-haus/sanctum-cli/releases/tag/v1.0.0
[0.10.1]: https://github.com/sanctum-haus/sanctum-cli/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/sanctum-haus/sanctum-cli/releases/tag/v0.10.0
