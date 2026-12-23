# Security Policy

`sanctum-cli` handles cloud-backup credentials, Keychain secrets, and the local
AI services on the Macs it runs on. Thank you for telling us about a problem
before you tell the world.

## Reporting a Vulnerability

**Please do not open a public GitHub issue for a security problem.** Everybody
can read it, also before there is a fix.

1. **GitHub, private form.** This is the best way:
   <https://github.com/sanctum-haus/sanctum-cli/security/advisories/new>. Only you
   and the maintainers can read your report. You need a GitHub account.
2. **Mail** to `security@sanctum.run`. We have no key for encrypted mail. So write
   only that you found something, and in which part. Then we agree on a private
   place for the details.

Please tell us:

- The version (`sanctum --version`), your macOS version and your Mac model.
- What the problem is, and what somebody could do with it.
- How we can repeat it, if you know.
- How you would fix it, if you have an idea.

Never send a real password, key or backup.

## What to Expect

Sanctum is a small project, so we do not promise a number of days. We do this:

- We read your report, and we tell you if we can repeat the problem.
- We tell you if we will fix it, and when the fix is out.
- After the fix we publish an advisory on GitHub. It names you, unless you do not
  want that.

## Supported Versions

Only the newest release gets security fixes. `sanctum --version` shows your
version, and `sanctum update` installs the newest one.

| Version | Security fixes |
|---|---|
| [The newest release](https://github.com/sanctum-haus/sanctum-cli/releases/latest) | ✅ |
| Every older release | ❌ Run `sanctum update` |

## Scope

In scope:

- The `sanctum-cli` Python package and the `sanctum` program in this repository.
- Credentials: reading from and writing to the Keychain, backup keys, access
  tokens, the secret scanner, and the cloud-backup wizards.
- The connection to the local proxy: its certificate check and its address.

Out of scope:

- Problems in packages by other people. Please report those to their makers. We
  also like to hear about them, so that we can use a fixed version. A daily check
  compares our packages with the GitHub Advisory Database.
- Problems that need administrator rights, an unlocked Keychain, or the Mac itself
  in the hands of the attacker.
- The private systems and servers of the people who make Sanctum. Please do not
  test them, and do not overload them.
- Social engineering, and problems that only exist in a setup that we do not
  support.
