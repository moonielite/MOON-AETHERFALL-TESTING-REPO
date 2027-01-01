# aion.py for Windows

The Windows version of [`aion.py`](../linux/README.md): one window for the Aion Aetherfall 4.8 repack's servers, Play, updates and settings. It uses the repack's own Java and MariaDB and the same files as the Hub, so you can use both. Each can stop what the other started.

It contains no game files. This is a community tool, not an official part of the repack.

## Which one

| | What you need |
| :--- | :--- |
| **The .exe version** (`aion-windows-exe.zip`) | Windows 10 or 11, 64-bit. Nothing to install. Unpack it and open **Aion Control.exe**. |
| **`aion-windows.py`** | [Python 3.8+ from python.org](https://www.python.org/downloads/windows/), and PyQt6 for the window: `py -m pip install PyQt6`. Then double-click the file. |

The .exe files aren't signed, so Windows may say it doesn't know the publisher.

The repack has to be installed already. The first start looks for it and asks where it is if it can't find it. The answer is kept in `aion.conf` next to the program. Don't put the program in Program Files, because it can't save its settings there.

## What it does

- **Play**: starts the database and the servers, opens the launcher when they're up, and can save and stop everything when you close the game.
- **Launcher only (no servers)**: to play on someone else's server.
- **Server settings...**: the Hub's Mods Config (rates, stores, bots, world and dungeons, rifts, quality of life), its presets, and the server ports. "No XP at all" turns all XP off and remembers your rates.
- **Admin accounts...**, **Item mail...**: admin rights, and sending items or kinah to a character.
- **Share server...**: lets friends join over the internet. Windows asks for permission to change the firewall. If you share with the Hub, stop sharing there first.
- **Server profiles**, **Fewer disk writes**, **Glamour skin**, **HD world textures** and **Check for updates**.

The servers run without windows of their own. What they print is in `Server\.aion-py\logs`.

Graphics settings aren't here. On Windows they're in the game launcher.

## Commands

Everything in the window is also a command:

```
aion-py play                        (or: py aion-windows.py play)
aion-py stop
aion-py --help
```

`aion-py shortcuts` adds the window and Play to the Start menu, and `aion-py remove-shortcuts` takes them out again.

## Good to know

- Press **Stop servers** before you shut down the PC, so the servers can save.
- Back up `Server\database` before a big change.
- To update this program, replace its files and keep `aion.conf`.

## How it's made

`build.py` makes `aion-windows.py` from the Linux `aion.py` and `windows_layer.py`, so both versions keep the same settings and fixes:

```
py build.py ..\linux\aion.py aion-windows.py
py build_exe.py aion-windows.py aion-py
```

`tests` has the tests that run on GitHub's Windows machines after every change. They use stand-in servers, not the real ones.

## License

GPL-3.0, like the rest of this repository. See [LICENSE](../../LICENSE).
