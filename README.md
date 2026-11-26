# apt

Signed APT repository for AGTeam programs, published at https://apt.alexgor.com

The repository is built from the `.deb` assets of GitHub Releases of the programs listed in `config.json`. It is rebuilt and published once a day by GitHub Actions (and on every change of `config.json` or `scripts/`).

## Install the repository (Debian 12+, Ubuntu 22.04+)

```bash
sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL https://apt.alexgor.com/key.asc -o /etc/apt/keyrings/agteam.asc
sudo curl -fsSL https://apt.alexgor.com/agteam.sources -o /etc/apt/sources.list.d/agteam.sources
sudo apt update
```

Install a program with `sudo apt install <package>`. Updates come with `sudo apt upgrade`.

## Maintainer notes

Required repository secrets (names only):

- `APT_GPG_PRIVATE_KEY` - ASCII-armored private signing key
- `APT_GPG_PASSPHRASE` - only if the key has a passphrase

Required Pages settings: Source "GitHub Actions", custom domain `apt.alexgor.com`, Enforce HTTPS.

Every program lives in its own folder of the package pool: `pool/main/<package>/`.

Add a program: append an entry to `sources` in `config.json` (`repo`, `packages` allowlist, `prereleases`). A release is picked up when it has `.deb` assets whose control `Package` is in the allowlist and whose `Architecture` is listed in `architectures` or is `all`.

`state/last-check.txt` is a marker the workflow refreshes every 14 days so GitHub does not disable the scheduled run.
