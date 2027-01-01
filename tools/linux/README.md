# aion.py: Aetherfall on Linux

`aion.py` runs the Aion Aetherfall 4.8 repack on Linux. The database and the login, chat and game servers run as normal Linux programs, and only the game client runs through Proton. It replaces the repack's PowerShell scripts and the Hub's server controls, updater and Mods Config.

It's one Python file. It downloads updates from the repack's own update feed and contains no game files.

This is a community tool, not an official part of the repack.

## Dependencies

**Always needed**

| Dependency | What it's for | Arch / CachyOS package |
| :--- | :--- | :--- |
| **The Aetherfall repack** | The game and its servers. Not included here. | |
| **Python 3.8+** | Runs `aion.py`. No pip packages needed. | `python` |
| **PyQt6** (or PySide6) | The window. The commands work without it. | `python-pyqt6` |
| **umu-run** | Runs the game through Proton. The one from Lutris or Faugus Launcher works too. | `umu-launcher` (multilib) |
| **A Vulkan graphics driver** | DXVK, which draws the game | Depends on your graphics card |
| **Microsoft .NET 4.8** | The game launcher, inside the Wine prefix | None: run `./aion.py winetricks dotnet48` |

**For the servers, pick one**

| Option | What it needs | Arch / CachyOS package |
| :--- | :--- | :--- |
| **Native** | A Java 25+ **JDK** (a JRE isn't enough) and MariaDB 10.10+ | `jdk-openjdk mariadb` |
| **Docker** | Docker, running and usable by your user. It downloads Java and MariaDB images. | `docker` |

**Optional**

| Dependency | What it adds | Arch / CachyOS package |
| :--- | :--- | :--- |
| **vkBasalt** | The ReShade-style effects and FSR sharpening (`reshade`). Without it, the game starts without them. | `vkbasalt` (AUR) |
| **Lutris** | A Lutris entry (`lutris`). The Flatpak version doesn't work for this. | `lutris` |
| **OpenSSL** | Share Server (`share`), which makes its own certificate with the `openssl` program | `openssl` |
| **libnotify** | Desktop notifications when no terminal is open | `libnotify` |

Everything for a native setup on Arch or CachyOS:

```
sudo pacman -S python-pyqt6 umu-launcher jdk-openjdk mariadb
paru -S vkbasalt
```

The second line is only for the graphics effects.

The Wine prefix must be on a Linux drive. The repack can be on another drive, but a Linux drive is best.

## First start

Put `aion.py` in a folder of its own, then:

```
chmod +x aion.py
./aion.py setup
./aion.py winetricks dotnet48
./aion.py gui
```

The first run looks for the repack and writes `aion.conf` next to the script. If it finds the wrong folder or none, set `repack =` in that file. `setup` lists anything that's still missing.

To open it from your applications menu, run `./aion.py gui --shortcut`. To add it to Lutris, run `./aion.py lutris`.

## The window

`./aion.py gui` has Play, start and stop for the servers, updates, and the settings:

- **Server settings...**: the settings in the Hub's Mods Config (rates, stores, bots, world and dungeons, rifts, quality of life), its presets, and the server ports. "No XP at all" turns all XP off and remembers your rates.
- **Admin accounts...**: makes a game account an admin, or a normal player again.
- **Share server...**: lets friends join your server over the internet. See below.
- **Launcher only (no servers)**: opens the game without starting your servers, to play on someone else's.

Settings are saved in the same files the Hub uses. They apply the next time the servers start. Ports can only be changed while the servers and the game are closed.

## Commands

| Command | What it does |
| :--- | :--- |
| `play` | Starts whatever isn't running, then opens the game |
| `start`, `stop`, `status`, `logs` | Controls the servers and the database |
| `update`, `verify` | Installs the latest repack update, or checks the install |
| `settings`, `rates`, `ports` | Shows or changes the server settings |
| `play --no-servers` | Opens only the launcher, to play on someone else's server |
| `share [on\|off\|check]` | Shares your server with friends, stops sharing, or tests it from outside |
| `web-fix [on\|off]` | Switches the fix for in-game web windows on shared servers |
| `make-admin [NAME] [--remove]` | Lists accounts, or gives or takes away admin rights |
| `mail-item` | Sends an item or kinah to a character |
| `performance`, `disk-writes` | Lighter server profiles, and fewer writes for SSDs |
| `renderer`, `shaders`, `reshade`, `hd-textures`, `glamour-skin` | Graphics options |

`./aion.py --help` lists the rest, and `./aion.py COMMAND --help` explains one command.

## Playing with friends

**Hosting:** Share Server works like the one in the Hub. It opens TCP ports 2106, 7777, 10241 and 8443 on your router and firewall, shows the address to give your friends, and tests it from outside. Stop sharing puts everything back.

- You need repack 0.98.32 or newer, and so do your friends.
- You need a public IPv4 address. If your router doesn't support UPnP, forward the ports yourself and use `./aion.py share on --manual`.
- Anyone who reaches your address can try to join. Never forward port 8091.

**Joining:** enter the host's address and login port in the game launcher, under Launch settings > Server connection. Then use **Launcher only (no servers)**.

On a shared server, the in-game web windows (Central Market, Companions and others) don't load under Proton. `aion.py` fixes this by changing one check in your copy of `Client/bin64/AionIconBridge.dll`. The encryption and certificate checks stay as they are. It's on by default, and `./aion.py web-fix off` puts the original file back.

## Good to know

- Close the game and run `./aion.py stop` before you shut down the PC, so the servers can save.
- Back up `Server/database` before a big change. If your MariaDB is newer than the one that last used the data, `aion.py` asks before it upgrades the data. After an upgrade, the Windows Hub can't open that database. Docker uses a matching version by default.
- To update `aion.py` itself, replace the file. Keep `aion.conf`.

## What has been tested

- It's used for playing on CachyOS, with NVIDIA and AMD graphics. Other distributions haven't been tested.

## License

GPL-3.0, like the rest of this repository. See [LICENSE](../../LICENSE).
