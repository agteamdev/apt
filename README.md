# AG TEAM DEV APT

Signed APT repository for AG TEAM DEV programs.

## Add the repository

Debian 12+, Ubuntu 22.04+, Linux Mint 21+:

```bash
sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL https://apt.alexgor.com/key.asc -o /etc/apt/keyrings/agteamdev.asc
sudo curl -fsSL https://apt.alexgor.com/agteamdev.sources -o /etc/apt/sources.list.d/agteamdev.sources
sudo apt update
```

## Programs

| Package | Description |
| --- | --- |
| `protondrive-gui` | Desktop client for Proton Drive. The Proton Drive CLI is downloaded during installation, so internet access is needed while installing. Not affiliated with Proton AG |
| `syscleaner` | System cleaner and diagnostics for Linux Mint, Debian and Ubuntu |

```bash
sudo apt install protondrive-gui syscleaner
```

Updates arrive with `sudo apt update && sudo apt upgrade`.
