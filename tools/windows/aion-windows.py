#!/usr/bin/env python3
"""
aion-windows.py - run the Aion Aetherfall repack on Windows.

The Windows version of aion.py 1.9.0. It does what the Hub's server controls, updater, Mods Config and Share Server do,
in one window, with a few things of its own: server profiles, item mail, no XP at all, stopping the servers when you
close the game. It uses the repack's own Java and MariaDB and the same files as the Hub, so you can use both.

    Double-click it, or:
    py aion-windows.py gui       the window
    py aion-windows.py play      start everything and open the game
    py aion-windows.py stop      save and shut everything down
    py aion-windows.py --help    every command

Python 3.8 or newer. The window also needs PyQt6: py -m pip install PyQt6

This file is made from aion.py and windows_layer.py by build.py; change those, not this.
"""

import argparse
import concurrent.futures
import contextlib
import datetime
import errno
import glob
import hashlib
import html
import http.client
import ipaddress
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib

TOOL_VERSION = "1.9.0"
SCRIPT_PATH = os.path.abspath(os.path.join(os.path.dirname(sys.executable), "aion-py.exe")
                              if getattr(sys, "frozen", False) else __file__)
SCRIPT_DIR = os.path.dirname(SCRIPT_PATH)
CONFIG_PATH = os.path.join(SCRIPT_DIR, "aion.conf")

DEFAULT_UPDATE_URL = ("https://raw.githubusercontent.com/AngelShade/"
                      "Aion-Aetherfall-4.8-Repack/main/latest-update.json")
DEFAULT_DB_IMAGE = "mariadb:11.8"
# Update packages downloaded at the same time. GitHub serves each download at a limited
# speed, so several at once fill a fast connection.
DOWNLOAD_WORKERS = 6
DEFAULT_JAVA_IMAGE = "eclipse-temurin:25-jdk"
MIN_JAVA = 25


# Where the game launcher has the address of the server it connects to.
LAUNCHER_ADDRESS = "Launch settings > Server connection"


class ServerDef:
    def __init__(self, name, short, main_class, ready_key, stop_timeout):
        self.name = name                # folder under Server/
        self.short = short              # label in messages
        self.main_class = main_class
        self.ready_key = ready_key      # its player port in ServerPorts: listening = ready
        self.stop_timeout = stop_timeout


SERVERS = [
    ServerDef("login-server", "login", "com.aionemu.loginserver.LoginServer", "login", 60),
    ServerDef("chat-server", "chat", "com.aionemu.chatserver.ChatServer", "chat", 60),
    ServerDef("game-server", "game", "com.aionemu.gameserver.GameServer", "game", 240),
]
SERVER_BY_NAME = {s.name: s for s in SERVERS}
SERVER_BY_NAME.update({s.short: s for s in SERVERS})

# From Control/RepackInstallation.cs: files that make an install complete.
REQUIRED_FILES = [
    "REPACK.json", "release.json", "Client/Aetherfall Launcher.exe",
    "Client/bin64/aion.bin", "Client/Data/Items/Items.pak",
    "Client/Data/World/World.pak", "Client/Textures/Textures.pak",
    "Client/Mods/Launcher/Assets/atreia.png", "Client/Mods/Launcher/Assets/frame.png",
    "Control/Database-Common.ps1", "Control/Start-Database.ps1", "Control/Start-Servers.ps1",
    "Server/game-server/libs/game-server-4.8-SNAPSHOT.jar",
]


# --------------------------------------------------------------------------
# Output helpers
# --------------------------------------------------------------------------

NO_STREAMS = sys.stdout is None         # started without a console, such as from pythonw.exe
for _name, _mode in (("stdin", "r"), ("stdout", "w"), ("stderr", "w")):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, _mode, encoding="utf-8"))
    elif _mode == "w":
        getattr(sys, _name).reconfigure(encoding="utf-8", errors="replace")

_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code, text):
    return "\033[%sm%s\033[0m" % (code, text) if _COLOR else text


def bold(t): return _c("1", t)
def green(t): return _c("32", t)
def yellow(t): return _c("33", t)
def red(t): return _c("31", t)
def dim(t): return _c("2", t)


def say(msg=""):
    print(msg, flush=True)


def warn(msg):
    print(yellow("! ") + msg, flush=True)


class AionError(Exception):
    """A problem with a clear explanation for the user."""


def human_bytes(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return ("%.0f %s" % (n, unit)) if unit in ("B", "KB") else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f TB" % n


def elapsed(seconds):
    seconds = int(seconds)
    return "%d:%02d" % (seconds // 60, seconds % 60)


def nice_path(path):
    rel = os.path.relpath(path)
    if rel.startswith(".."):
        return path
    return rel if os.sep in rel else "." + os.sep + rel


def ask_yes_no(question, default=False):
    if not sys.stdin.isatty():
        return default
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        answer = input(question + suffix).strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer in ("y", "yes")


# --------------------------------------------------------------------------
# File helpers
# --------------------------------------------------------------------------

def sha256_file(path, progress=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(1 << 20)
            if not block:
                break
            h.update(block)
            if progress:
                progress(len(block))
    return h.hexdigest()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def total_memory_bytes():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def read_json(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def write_bytes_atomic(path, data, mode=None):
    directory = os.path.dirname(path) or "."
    if mode is None:
        try:
            mode = os.stat(path).st_mode & 0o7777
        except OSError:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_text_atomic(path, text, mode=None, bom=False):
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    write_bytes_atomic(path, data, mode)


def tail_lines(path, count=30):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    return [strip_ansi(l) for l in data.splitlines()[-count:]]


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|[\x00-\x08\x0b\x0c\x0e-\x1f]")


def strip_ansi(text):
    return ANSI_RE.sub("", text)


def version_key(value):
    """System.Version-style comparison key ('0.98.14' -> (0, 98, 14, -1))."""
    parts = [int(p) for p in str(value).strip().split(".")]
    if not 1 <= len(parts) <= 4:
        raise ValueError("bad version: %r" % value)
    return tuple(parts + [-1] * (4 - len(parts)))


def json_get_ci(obj, key, default=None):
    """PowerShell property access is case-insensitive; mirror that for JSON."""
    if not isinstance(obj, dict):
        return default
    if key in obj:
        return obj[key]
    lower = key.lower()
    for k, v in obj.items():
        if k.lower() == lower:
            return v
    return default


# --------------------------------------------------------------------------
# Process / network helpers
# --------------------------------------------------------------------------

def listening_ports():
    """TCP ports in LISTEN state, read from /proc (no connections are made)."""
    ports = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                next(f, None)
                for line in f:
                    fields = line.split()
                    if len(fields) > 3 and fields[3] == "0A":
                        ports.add(int(fields[1].rsplit(":", 1)[1], 16))
        except OSError:
            pass
    return ports


def port_listener_names(port):
    """Best effort: names of our own processes listening on a port."""
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                next(f, None)
                for line in f:
                    fields = line.split()
                    if len(fields) > 9 and fields[3] == "0A" and int(fields[1].rsplit(":", 1)[1], 16) == port:
                        inodes.add(fields[9])
        except OSError:
            pass
    names = set()
    if not inodes:
        return names
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        fd_dir = "/proc/%s/fd" % pid
        try:
            for fd in os.listdir(fd_dir):
                try:
                    target = os.readlink(os.path.join(fd_dir, fd))
                except OSError:
                    continue
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    names.add(proc_cmdline(int(pid))[:80] or pid)
                    break
        except OSError:
            continue
    return names


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open("/proc/%d/stat" % pid) as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except (OSError, IndexError):
        return True


def proc_cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except OSError:
        return ""


def proc_environ(pid):
    try:
        with open("/proc/%d/environ" % pid, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    env = {}
    for item in raw.split(b"\0"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return env


def proc_rss(pid):
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def own_pids():
    uid = os.getuid()
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                if os.stat("/proc/" + name).st_uid == uid:
                    yield int(name)
            except OSError:
                continue


def proc_argv0(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read().split(b"\0", 1)[0].decode("utf-8", "replace")
    except OSError:
        return ""


def windows_programs(*names):
    """Our Wine processes whose program (argv[0], a Windows path under Wine)
    is one of the given .exe names, e.g. windows_programs('mysqld.exe')."""
    wanted = {n.lower() for n in names}
    skip = own_ancestors()
    found = []
    for pid in own_pids():
        if pid in skip:
            continue
        exe = proc_argv0(pid).lower()
        if any(re.search(r"(^|[\\/])%s(\s|\"|$)" % re.escape(n), exe) for n in wanted):
            found.append(pid)
    return found


def find_aion_clients():
    return windows_programs("aion.bin", "aion.exe")


def run(cmd, input_data=None, capture=True, check=False, env=None, cwd=None, timeout=None):
    """subprocess.run wrapper returning CompletedProcess with text output."""
    try:
        res = subprocess.run(
            cmd, input=input_data, env=env, cwd=cwd, timeout=timeout,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
        )
    except FileNotFoundError:
        raise AionError("Program not found: %s" % cmd[0])
    if capture:
        res.stdout = (res.stdout or b"").decode("utf-8", "replace")
        res.stderr = (res.stderr or b"").decode("utf-8", "replace")
    if check and res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip() if capture else ""
        raise AionError("%s failed (exit %d)%s" % (os.path.basename(cmd[0]), res.returncode,
                                                   (": " + detail[-800:]) if detail else ""))
    return res


# --------------------------------------------------------------------------
# Configuration and auto-detection
# --------------------------------------------------------------------------

CONFIG_TEMPLATE = """\
# Settings for aion.py. Delete this file to detect everything again.

[paths]
# The repack folder (the one containing REPACK.json, Client and Server).
repack = {repack}

[servers]
# How the database and servers run: auto, docker or native.
#   docker - MariaDB and Java run in containers (nothing to install)
#   native - uses java and mariadbd installed on this system
runtime = {runtime}
db_image = {db_image}
java_image = {java_image}
# native mode only (leave empty to find them automatically):
java =
mariadb_bin_dir =
# Game server memory limit, e.g. 4g. Empty = the repack's default (25% of RAM),
# or AETHERFALL_GS_MAX_HEAP in Server/game-server/config/jvm-options.cmd.
game_max_heap =

[client]
# The Wine prefix, Proton and umu-run used to open the game (same as Faugus).
wine_prefix = {wine_prefix}
proton = {proton}
umu_run = {umu_run}
# Which graphics card runs the game: auto (the NVIDIA card when its driver is
# loaded, like Windows does on gaming laptops), nvidia, or default.
gpu = auto
# The repack's ReShade effects (SMAA, light bloom and colour, fine detail) can't run
# under Proton, so on Linux they're recreated with vkBasalt: on or off.
# Switch with: aion-py reshade on|sharpen|custom|off
# (on = the repack's effects, sharpen = FSR sharpening only, custom = your own vkBasalt.conf)
reshade = off
# FSR sharpening strength, 0 (gentlest) to 1 (sharpest)
reshade_sharpness = 0.8
# AMD graphics: have DXVK report the GPU as NVIDIA, so Aion's engine takes its NVIDIA rendering
# path, the one most tested under DXVK. auto = on for AMD, off = never.
amd_fix = auto
# Who compiles Aion's shaders while it runs: microsoft (the game's own Client/bin64/d3dx9_38.dll,
# the compiler it uses on Windows) or wine (Wine's built-in replacement, which doesn't build every
# shader the way Microsoft's does). Switch with: aion-py shaders microsoft|wine
shader_compiler = microsoft
# Direct3D 9 translation: dxvk (Vulkan, fastest) or wined3d (Wine's own, OpenGL), a fallback for
# graphics glitches. ReShade effects need dxvk. Switch with: aion-py renderer dxvk|wined3d
renderer = dxvk
# How the launcher window is drawn: software (reliable under Proton) or hardware.
# Only the launcher; the game itself always uses the graphics card.
launcher_rendering = software
# The in-game web windows (journey, companions, market) on someone else's shared server don't open under
# Proton without a small fix in Client/bin64/AionIconBridge.dll. on = 'play' makes sure the fix is there.
# Switch with: aion-py web-fix on|off
web_fix = on
"""


def set_config_value(key, value, path=None):
    """Change one 'key = value' line in aion.conf, keeping everything else.
    Returns True if the file changed."""
    path = path or CONFIG_PATH
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return False
    new, n = re.subn(r"(?m)^(\s*%s\s*=)[^\n]*$" % re.escape(key), lambda m: m.group(1) + " " + value, text, count=1)
    if n == 0 or new == text:
        return False
    try:
        write_text_atomic(path, new)
    except OSError:
        return False
    return True


def set_or_add_config_value(key, value, section, path=None):
    """Like set_config_value, but adds 'key = value' under [section] if the key is missing."""
    path = path or CONFIG_PATH
    if set_config_value(key, value, path):
        return True
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return False
    if re.search(r"(?m)^\s*%s\s*=\s*%s\s*$" % (re.escape(key), re.escape(value)), text):
        return False
    m = re.search(r"(?m)^\[%s\][^\n]*\n" % re.escape(section), text)
    line = "%s = %s\n" % (key, value)
    text = text[:m.end()] + line + text[m.end():] if m else text.rstrip("\n") + "\n\n[%s]\n%s" % (section, line)
    write_text_atomic(path, text)
    return True


def load_config(path=CONFIG_PATH):
    cfg = {}
    if not os.path.exists(path):
        return None
    section = ""
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip().lower()
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                cfg["%s.%s" % (section, k.strip().lower())] = os.path.expanduser(v.strip()) if v.strip() else ""
    return cfg


def faugus_data_files():
    home = os.path.expanduser("~")
    return [
        (os.path.join(home, ".local/share/faugus-launcher/games.json"),
         os.path.join(home, ".config/faugus-launcher/config.json")),
        (os.path.join(home, ".var/app/io.github.Faugus.faugus-launcher/data/faugus-launcher/games.json"),
         os.path.join(home, ".var/app/io.github.Faugus.faugus-launcher/config/faugus-launcher/config.json")),
    ]


def detect_faugus_game():
    """Find the Faugus entry for the repack: (prefix, runner, path) or None."""
    best = None
    for games_path, config_path in faugus_data_files():
        try:
            games = read_json(games_path)
        except (OSError, ValueError):
            continue
        if isinstance(games, dict):
            games = list(games.values())
        default_runner = ""
        try:
            default_runner = str(read_json(config_path).get("default-runner", "")).strip('"')
        except (OSError, ValueError, AttributeError):
            pass
        for g in games if isinstance(games, list) else []:
            if not isinstance(g, dict):
                continue
            text = (str(g.get("title", "")) + " " + str(g.get("path", ""))).lower()
            score = 2 if "aetherfall" in text else (1 if "aion" in text else 0)
            if score and (best is None or score > best[0]):
                runner = str(g.get("runner", "") or "")
                if runner in ("", "Default"):
                    runner = default_runner
                best = (score, str(g.get("prefix", "") or ""), runner, str(g.get("path", "") or ""))
    return best[1:] if best else None


def runner_to_protonpath(runner):
    if runner == "Proton-CachyOS (System)":
        return "/usr/share/steam/compatibilitytools.d/proton-cachyos-slr/"
    if runner in ("Linux-Native", "Steam"):
        return ""
    return runner


def detect_umu():
    candidates = [
        os.path.expanduser("~/.local/share/faugus-launcher/umu-run"),
        os.path.expanduser("~/.var/app/io.github.Faugus.faugus-launcher/data/faugus-launcher/umu-run"),
        shutil.which("umu-run") or "",
        "/usr/bin/umu-run",
        os.path.expanduser("~/.local/share/lutris/runtime/umu/umu-run"),
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return ""


def find_repack_candidates(extra=()):
    home = os.path.expanduser("~")
    patterns = []
    for base in list(extra) + [SCRIPT_DIR, os.getcwd()]:
        patterns += [os.path.join(base, "REPACK.json"),
                     os.path.join(base, "Aetherfall-*", "REPACK.json"),
                     os.path.join(base, "Games", "Aetherfall-*", "REPACK.json"),
                     os.path.join(os.path.dirname(base), "REPACK.json")]
    patterns += [os.path.join(home, "Games", "AION", "Games", "Aetherfall-*", "REPACK.json"),
                 os.path.join(home, "Games", "*", "Games", "Aetherfall-*", "REPACK.json"),
                 os.path.join(home, "Games", "Aetherfall-*", "REPACK.json"),
                 os.path.join(home, "Games", "*", "Aetherfall-*", "REPACK.json")]
    found = []
    for pattern in patterns:
        for hit in glob.glob(pattern):
            root = os.path.realpath(os.path.dirname(hit))
            if root not in found and os.path.isdir(os.path.join(root, "Server")):
                found.append(root)

    def ver(root):
        try:
            return version_key(json_get_ci(read_json(os.path.join(root, "release.json")), "Version", "0"))
        except (OSError, ValueError):
            return (0, -1, -1, -1)
    return sorted(found, key=ver, reverse=True)



def default_wine_prefix():
    """Faugus's default prefix if it exists, otherwise one next to the Lutris games folder.
    It must be on a Linux drive: Wine prefixes need links, which exFAT can't store."""
    faugus = os.path.expanduser("~/Faugus/default")
    if os.path.isdir(faugus):
        return faugus
    return os.path.expanduser("~/Games/aion-aetherfall/prefix")


def detect_config():
    faugus = detect_faugus_game()
    extra = []
    if faugus and faugus[2]:
        extra.append(os.path.dirname(faugus[2]))
    repacks = find_repack_candidates(extra)
    prefix = faugus[0] if faugus and faugus[0] else ""
    proton = runner_to_protonpath(faugus[1]) if faugus else ""
    if not prefix:
        prefix = default_wine_prefix()
    if not proton:
        proton = "GE-Proton"
    return {
        "repack": repacks[0] if repacks else "",
        "runtime": "auto",
        "db_image": DEFAULT_DB_IMAGE,
        "java_image": DEFAULT_JAVA_IMAGE,
        "wine_prefix": prefix,
        "proton": proton,
        "umu_run": detect_umu(),
    }


def ensure_config(quiet=False):
    cfg = load_config()
    if cfg is not None:
        return cfg
    values = detect_config()
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(CONFIG_TEMPLATE.format(**values))
    if not quiet:
        say(dim("First run: saved detected settings to %s" % CONFIG_PATH))
        say(dim("  repack:      %s" % (values["repack"] or "(not found)")))
        say(dim("  wine prefix: %s" % (values["wine_prefix"] or "(not found)")))
        say(dim("  proton:      %s" % values["proton"]))
    return load_config()


# --------------------------------------------------------------------------
# The repack folder
# --------------------------------------------------------------------------

class Repack:
    def __init__(self, root):
        if not root:
            raise AionError("Couldn't find the repack folder. Set 'repack =' in %s "
                            "(the folder that contains REPACK.json)." % CONFIG_PATH)
        root = os.path.realpath(os.path.expanduser(root))
        if not os.path.isfile(os.path.join(root, "REPACK.json")):
            raise AionError("%s doesn't look like the repack folder (no REPACK.json). "
                            "Fix 'repack =' in %s." % (root, CONFIG_PATH))
        self.root = root
        self.db_root = self.p("Server", "database")
        self.data_dir = self.p("Server", "database", "data")
        self.state_dir = self.p("Server", ".linux")
        self.logs_dir = os.path.join(self.state_dir, "logs")

    def p(self, *parts):
        return os.path.join(self.root, *parts)

    def server_dir(self, server):
        return self.p("Server", server.name)

    @property
    def version(self):
        try:
            return str(json_get_ci(read_json(self.p("release.json")), "Version", "?"))
        except (OSError, ValueError):
            return "?"

    def credentials(self):
        try:
            cred = read_json(os.path.join(self.db_root, "credentials.json"))
        except (OSError, ValueError) as e:
            raise AionError("Can't read Server/database/credentials.json: %s" % e)
        port = int(json_get_ci(cred, "port", 33306))
        password = str(json_get_ci(cred, "rootPassword", ""))
        return port, password

    def ensure_state_dirs(self):
        os.makedirs(self.logs_dir, exist_ok=True)


# --------------------------------------------------------------------------
# Runtimes: where MariaDB and Java actually run
# --------------------------------------------------------------------------

_COMPILER_CACHE = {}


def java_has_compiler(java):
    """True if this Java includes the compiler module (a JDK, not just a JRE)."""
    if java not in _COMPILER_CACHE:
        try:
            res = run([java, "--list-modules"], timeout=60)
            _COMPILER_CACHE[java] = res.returncode != 0 or "jdk.compiler" in res.stdout
        except (AionError, subprocess.TimeoutExpired, OSError):
            _COMPILER_CACHE[java] = True   # can't tell; don't block on it
    return _COMPILER_CACHE[java]


def java_major(java):
    try:
        res = run([java, "-version"], timeout=30)
    except (AionError, subprocess.TimeoutExpired):
        return 0
    m = re.search(r'version "(\d+)(?:\.(\d+))?', res.stderr + res.stdout)
    if not m:
        return 0
    major = int(m.group(1))
    return int(m.group(2) or 0) if major == 1 else major


def mariadb_version_of(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


class NativeRuntime:
    name = "native"

    def __init__(self, repack, cfg):
        self.r = repack
        self.cfg = cfg
        self.java = self._find_java()
        self.bin = self._find_mariadb_dir()

    def describe(self):
        return "native (java %s, MariaDB %s)" % (
            java_major(self.java) if self.java else "missing",
            ".".join(map(str, self.server_version())) if self.bin else "missing")

    # -- discovery -------------------------------------------------------
    def _find_java(self):
        candidates = []
        if self.cfg.get("servers.java"):
            candidates.append(self.cfg["servers.java"])
        if os.environ.get("JAVA_HOME"):
            candidates.append(os.path.join(os.environ["JAVA_HOME"], "bin", "java"))
        candidates += sorted(glob.glob("/usr/lib/jvm/*/bin/java"))
        if shutil.which("java"):
            candidates.append(shutil.which("java"))
        best = None
        for c in candidates:
            if not (os.path.isfile(c) and os.access(c, os.X_OK)):
                continue
            major = java_major(c)
            if major < MIN_JAVA:
                continue
            # Prefer a JDK (the game server compiles its scripts at startup), then
            # exactly 25 (what the servers are built for), then the newest.
            rank = (1 if java_has_compiler(c) else 0, 1 if major == MIN_JAVA else 0, major)
            if best is None or rank > best[0]:
                best = (rank, c)
        return best[1] if best else ""

    def _find_mariadb_dir(self):
        dirs = []
        if self.cfg.get("servers.mariadb_bin_dir"):
            dirs.append(self.cfg["servers.mariadb_bin_dir"])
        found = shutil.which("mariadbd")
        if found:
            dirs.append(os.path.dirname(found))
        dirs += ["/usr/bin", "/usr/sbin", "/usr/local/bin", "/usr/local/sbin"]
        for d in dirs:
            if os.path.isfile(os.path.join(d, "mariadbd")):
                return d
        return ""

    def tool(self, name):
        for d in (self.bin, "/usr/bin", "/usr/local/bin"):
            if d and os.path.isfile(os.path.join(d, name)):
                return os.path.join(d, name)
        found = shutil.which(name)
        if found:
            return found
        raise AionError("%s is missing. Install MariaDB: sudo pacman -S mariadb" % name)

    def check(self):
        problems = []
        if not self.java:
            problems.append("a Java %d+ JDK (sudo pacman -S jdk-openjdk)" % MIN_JAVA)
        elif not java_has_compiler(self.java):
            problems.append("a full JDK, not just a Java runtime: %s has no Java compiler, which the game "
                            "server needs for its scripts (sudo pacman -S jdk-openjdk)" % self.java)
        if not self.bin:
            problems.append("MariaDB (sudo pacman -S mariadb)")
        if problems:
            raise AionError("Native mode needs: " + " and ".join(problems) +
                            ". Or install Docker and set runtime = docker in aion.conf.")

    def server_version(self):
        try:
            return mariadb_version_of(run([self.tool("mariadbd"), "--version"]).stdout)
        except AionError:
            return None

    # -- process bookkeeping --------------------------------------------
    def _pidfile(self, key):
        return os.path.join(self.r.state_dir, key + ".pid.json")

    def _read_pid(self, key):
        try:
            info = read_json(self._pidfile(key))
            pid = int(info["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if pid_alive(pid) and info.get("marker", "") in proc_cmdline(pid):
            return pid
        return None

    def _spawn(self, key, cmd, cwd, env, marker):
        self.r.ensure_state_dirs()
        log_path = os.path.join(self.r.logs_dir, key + ".log")
        if os.path.exists(log_path):
            os.replace(log_path, log_path + ".1")
        log = open(log_path, "ab")
        try:
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            log.close()
        write_text_atomic(self._pidfile(key), json.dumps(
            {"pid": proc.pid, "marker": marker, "started": time.time(), "cmd": cmd}))
        return proc.pid

    def is_running(self, key):
        return self._read_pid(key) is not None

    def output_tail(self, key, count=40):
        return tail_lines(os.path.join(self.r.logs_dir, key + ".log"), count)

    def memory(self, key):
        pid = self._read_pid(key)
        return proc_rss(pid) if pid else 0

    # -- database ---------------------------------------------------------
    def db_socket(self):
        candidate = os.path.join(self.r.db_root, "linux-mysqld.sock")
        if len(candidate) < 100:
            return candidate
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
        return os.path.join(runtime_dir, "aetherfall-mysqld-%d.sock" % os.getuid())

    def start_db(self, cnf):
        self._spawn("db", [self.tool("mariadbd"), "--defaults-file=" + cnf],
                    self.r.db_root, dict(os.environ), "mariadbd")

    def db_client(self, args, input_data=None, interactive=False):
        cmd = [self.tool("mariadb")] + args
        if interactive:
            return subprocess.call(cmd)
        return run(cmd, input_data=input_data)

    def db_admin(self, args):
        return run([self.tool("mariadb-admin")] + args)

    def db_upgrade(self, args):
        return run([self.tool("mariadb-upgrade")] + args)

    def install_db(self, args, log_out, log_err):
        with open(log_out, "wb") as out, open(log_err, "wb") as err:
            return subprocess.call([self.tool("mariadb-install-db")] + args,
                                   stdout=out, stderr=err, cwd=self.r.db_root)

    def stop_db_hard(self, timeout):
        pid = self._read_pid("db")
        if pid:
            os.kill(pid, signal.SIGTERM)
            self._wait_gone("db", timeout)

    # -- Java servers ------------------------------------------------------
    def start_java(self, server, args, extra_env, folders=()):
        """folders: read-only folders outside the repack that the server needs (Docker has to be told)."""
        env = dict(os.environ)
        env.update(extra_env)
        self._spawn(server.name, [self.java] + args, self.r.server_dir(server), env, server.main_class)

    def stop_java(self, server, timeout):
        pid = self._read_pid(server.name)
        if not pid:
            return True
        os.kill(pid, signal.SIGINT)          # the servers save and exit on Ctrl+C
        if self._wait_gone(server.name, timeout):
            return True
        warn("%s didn't stop within %ds; terminating it." % (server.short, timeout))
        os.kill(pid, signal.SIGTERM)
        if self._wait_gone(server.name, 20):
            return False
        os.kill(pid, signal.SIGKILL)
        self._wait_gone(server.name, 5)
        return False

    def _wait_gone(self, key, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.is_running(key):
                return True
            time.sleep(0.5)
        return not self.is_running(key)


class DockerRuntime:
    name = "docker"

    def __init__(self, repack, cfg):
        self.r = repack
        self.cfg = cfg
        self.db_image = cfg.get("servers.db_image") or DEFAULT_DB_IMAGE
        self.java_image = cfg.get("servers.java_image") or DEFAULT_JAVA_IMAGE
        m = re.match(r"^(.*eclipse-temurin:[^:]*?)-jre(.*)$", self.java_image)
        if m:
            # Earlier versions of this tool used the JRE image, which has no Java
            # compiler; the game server needs one to compile its scripts.
            jdk = m.group(1) + "-jdk" + m.group(2)
            if set_config_value("java_image", jdk):
                say(dim("Switched java_image to %s in aion.conf (the game server needs a JDK)." % jdk))
            self.java_image = jdk
        self._version = None
        self._mode = None
        self._compiler_ok = {}

    def user_mode(self):
        """How to make container files belong to you on the host:
        'uid' (normal Docker), 'root' (rootless Docker: container root is you),
        or 'keep-id' (Podman)."""
        if self._mode is None:
            self._mode = "uid"
            ver = run(["docker", "--version"])
            if "podman" in (ver.stdout + ver.stderr).lower():
                self._mode = "keep-id"
            else:
                sec = run(["docker", "info", "--format", "{{.SecurityOptions}}"])
                if "rootless" in sec.stdout.lower():
                    self._mode = "root"
        return self._mode

    def describe(self):
        return "docker (%s, %s)" % (self.db_image, self.java_image)

    @staticmethod
    def available():
        if not shutil.which("docker"):
            return False, "Docker isn't installed."
        try:
            res = run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=20)
        except subprocess.TimeoutExpired:
            return False, "Docker didn't respond."
        if res.returncode == 0:
            return True, ""
        err = res.stderr.lower()
        if "permission denied" in err:
            return False, ("You don't have permission to use Docker. Add yourself to the docker group "
                           "(sudo usermod -aG docker $USER, then log out and back in).")
        if "cannot connect" in err or "is the docker daemon running" in err:
            return False, "The Docker service isn't running (sudo systemctl start docker)."
        return False, res.stderr.strip() or "Docker isn't working."

    def check(self):
        ok, why = self.available()
        if not ok:
            raise AionError(why)

    @staticmethod
    def cname(key):
        return "aetherfall-" + key

    def ensure_image(self, image):
        if run(["docker", "image", "inspect", image]).returncode == 0:
            return
        say("Downloading %s (first time only)..." % image)
        if subprocess.call(["docker", "pull", image]) != 0:
            raise AionError("Couldn't download the Docker image %s." % image)

    def _base_run(self, key, workdir, detach=True):
        tz = ""
        try:
            link = os.path.realpath("/etc/localtime")
            if "/zoneinfo/" in link:
                tz = link.split("/zoneinfo/", 1)[1]
        except OSError:
            pass
        cmd = ["docker", "run"] + (["-d", "--name", self.cname(key)] if detach else ["--rm", "-i"])
        mode = self.user_mode()
        user = ["--user", "0:0"] if mode == "root" else ["--user", "%d:%d" % (os.getuid(), os.getgid())]
        if mode == "keep-id":
            user += ["--userns", "keep-id"]
        cmd += ["--network", "host", "--init"] + user + [
                "-e", "HOME=/tmp", "-v", "%s:%s" % (self.r.root, self.r.root), "-w", workdir,
                "--label", "aetherfall-linux=1"]
        if tz:
            cmd += ["-e", "TZ=" + tz]
        return cmd

    def _remove(self, key):
        run(["docker", "rm", "-f", self.cname(key)])

    def is_running(self, key):
        res = run(["docker", "inspect", "-f", "{{.State.Running}}", self.cname(key)])
        return res.returncode == 0 and res.stdout.strip() == "true"

    def output_tail(self, key, count=40):
        res = run(["docker", "logs", "--tail", str(count), self.cname(key)])
        return [strip_ansi(l) for l in (res.stdout + res.stderr).splitlines()[-count:]]

    def memory(self, key):
        res = run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", self.cname(key)])
        m = re.match(r"\s*([\d.]+)\s*([KMGT]?i?B)", res.stdout)
        if not m:
            return 0
        scale = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4,
                 "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4}
        return int(float(m.group(1)) * scale.get(m.group(2), 1))

    def server_version(self):
        if self._version is None:
            self.ensure_image(self.db_image)
            res = run(["docker", "run", "--rm", "--entrypoint", "mariadbd", self.db_image, "--version"])
            self._version = mariadb_version_of(res.stdout + res.stderr)
        return self._version

    # -- database ---------------------------------------------------------
    def db_socket(self):
        return "/tmp/aetherfall-mysqld.sock"   # inside the container

    def start_db(self, cnf):
        self.ensure_image(self.db_image)
        self._remove("db")
        cmd = self._base_run("db", self.r.db_root) + ["--entrypoint", "mariadbd", self.db_image,
                                                      "--defaults-file=" + cnf]
        if self.user_mode() == "root":
            cmd.append("--user=root")       # container root is your own user here
        res = run(cmd)
        if res.returncode != 0:
            raise AionError("Docker couldn't start the database: " + res.stderr.strip())

    def _client_cmd(self, program, interactive=False):
        if self.is_running("db"):
            return ["docker", "exec", "-it" if interactive else "-i", self.cname("db"), program]
        self.ensure_image(self.db_image)
        base = self._base_run("tool", self.r.db_root, detach=False)
        if interactive:
            base.insert(3, "-t")
        return base + ["--entrypoint", program, self.db_image]

    def db_client(self, args, input_data=None, interactive=False):
        cmd = self._client_cmd("mariadb", interactive) + args
        if interactive:
            return subprocess.call(cmd)
        return run(cmd, input_data=input_data)

    def db_admin(self, args):
        return run(self._client_cmd("mariadb-admin") + args)

    def db_upgrade(self, args):
        return run(self._client_cmd("mariadb-upgrade") + args)

    def install_db(self, args, log_out, log_err):
        self.ensure_image(self.db_image)
        cmd = self._base_run("tool", self.r.db_root, detach=False) + [
            "--entrypoint", "mariadb-install-db", self.db_image] + args
        if self.user_mode() == "root":
            cmd.append("--user=root")
        with open(log_out, "wb") as out, open(log_err, "wb") as err:
            return subprocess.call(cmd, stdout=out, stderr=err, stdin=subprocess.DEVNULL)

    def stop_db_hard(self, timeout):
        run(["docker", "stop", "-t", str(int(timeout)), self.cname("db")])

    # -- Java servers ------------------------------------------------------
    def image_has_compiler(self, image):
        if image not in self._compiler_ok:
            res = run(["docker", "run", "--rm", "--entrypoint", "java", image, "--list-modules"], timeout=120)
            self._compiler_ok[image] = res.returncode != 0 or "jdk.compiler" in res.stdout
        return self._compiler_ok[image]

    def start_java(self, server, args, extra_env, folders=()):
        self.ensure_image(self.java_image)
        if not self.image_has_compiler(self.java_image):
            raise AionError("The Docker image %s has no Java compiler, which the game server needs to compile "
                            "its scripts. Set java_image = %s in aion.conf." % (self.java_image, DEFAULT_JAVA_IMAGE))
        self._remove(server.name)
        cmd = self._base_run(server.name, self.r.server_dir(server))
        for k, v in extra_env.items():
            cmd += ["-e", "%s=%s" % (k, v)]
        for folder in folders:
            cmd += ["-v", "%s:%s:ro" % (folder, folder)]
        cmd += ["--stop-signal", "SIGINT", "--entrypoint", "java", self.java_image] + args
        res = run(cmd)
        if res.returncode != 0:
            raise AionError("Docker couldn't start the %s server: %s" % (server.short, res.stderr.strip()))

    def stop_java(self, server, timeout):
        if not self.is_running(server.name):
            return True
        start = time.time()
        run(["docker", "stop", "-t", str(int(timeout)), self.cname(server.name)], timeout=timeout + 60)
        return time.time() - start < timeout


def pick_runtime(repack, cfg):
    wanted = (cfg.get("servers.runtime") or "auto").lower()
    if wanted == "docker":
        rt = DockerRuntime(repack, cfg)
        rt.check()
        return rt
    if wanted == "native":
        rt = NativeRuntime(repack, cfg)
        rt.check()
        return rt
    # auto: whatever is already running wins, then Docker, then native.
    docker_ok, docker_why = DockerRuntime.available()
    if docker_ok:
        d = DockerRuntime(repack, cfg)
        if any(d.is_running(k) for k in ["db"] + [s.name for s in SERVERS]):
            return d
    native = NativeRuntime(repack, cfg)
    if any(native.is_running(k) for k in ["db"] + [s.name for s in SERVERS]):
        return native
    if docker_ok:
        return DockerRuntime(repack, cfg)
    if native.java and native.bin:
        return native
    raise AionError(
        "The servers need either Docker or Java %d + MariaDB on this system.\n"
        "  Docker: %s\n"
        "  Native: sudo pacman -S jdk-openjdk mariadb   (then set runtime = native in aion.conf)"
        % (MIN_JAVA, docker_why or "not available"))


# --------------------------------------------------------------------------
# Database (replaces Start-Database.ps1, Stop-Database.ps1 and the
# Initialize-*.ps1 steps of Start-Servers.ps1)
# --------------------------------------------------------------------------

WINDOWS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")


class Database:
    def __init__(self, repack, runtime):
        self.r = repack
        self.rt = runtime
        self.port, self.root_password = repack.credentials()
        self.cnf = os.path.join(repack.db_root, "linux-my.cnf")
        self.client_cnf = os.path.join(repack.db_root, "linux-client.cnf")

    # -- config files ------------------------------------------------------
    def server_cnf_text(self, datadir):
        return "\n".join([
            "# Written by aion.py for the Linux MariaDB. The Windows copy uses my.ini.",
            "[mysqld]",
            "datadir=%s" % datadir,
            "port=%d" % self.port,
            "bind-address=127.0.0.1",
            "socket=%s" % self.rt.db_socket(),
            "pid-file=%s" % os.path.join(datadir, "aetherfall-linux.pid"),
            "log-error=%s" % os.path.join(datadir, "database-error.log"),
            "character-set-server=utf8mb4",
            "collation-server=utf8mb4_general_ci",
            "max_allowed_packet=64M",
            "innodb_buffer_pool_size=128M",
            "default-time-zone=+00:00",
            # The data was created on Windows, where table names are stored in lower case.
            "lower_case_table_names=1",
            # Like the repack's my.ini since 0.98.19: no log line for every closed connection.
            "log-warnings=1",
        ] + self.extra_settings() + [""])

    def extra_settings(self):
        """"Fewer disk writes" (aion-py disk-writes, or the Windows tool): the same extra
        settings the Windows start script adds to my.ini. Later lines win in MariaDB."""
        try:
            extra = DiskWrites(self.r).extra_settings()
        except OSError:
            extra = []
        return ["# Fewer disk writes (Control/database-extra.ini):"] + extra if extra else []

    def write_configs(self):
        write_text_atomic(self.cnf, self.server_cnf_text(self.r.data_dir), mode=0o644)
        self.write_client_cnf(self.root_password)

    def write_client_cnf(self, password):
        text = "[client]\nprotocol=tcp\nhost=127.0.0.1\nport=%d\nuser=root\npassword=%s\n" % (self.port, password)
        write_text_atomic(self.client_cnf, text, mode=0o600)

    # -- queries -----------------------------------------------------------
    def query(self, sql):
        res = self.rt.db_client(["--defaults-extra-file=" + self.client_cnf, "--batch",
                                 "--skip-column-names", "--default-character-set=utf8mb4"],
                                input_data=sql.encode("utf-8"))
        if res.returncode != 0:
            raise AionError("Database query failed: " + (res.stderr or res.stdout).strip()[-600:])
        return res.stdout.strip()

    def query_int(self, sql):
        out = self.query(sql)
        value = out.splitlines()[-1].strip() if out else ""
        try:
            return int(value)
        except ValueError:
            raise AionError("Unexpected database answer to %r: %r" % (sql, value))

    def is_listening(self):
        return self.port in listening_ports()

    def datadir_of_running(self):
        hexed = self.query("SELECT HEX(CONVERT(@@datadir USING utf8mb4))")
        try:
            return bytes.fromhex(hexed.strip()).decode("utf-8")
        except ValueError:
            return hexed

    def assert_own(self):
        """Refuse to touch a database on our port that isn't this repack's."""
        if not self.is_listening():
            raise AionError("The database isn't running.")
        self.write_client_cnf(self.root_password)
        try:
            actual = self.datadir_of_running()
        except AionError as e:
            raise AionError("Something else is using port %d (couldn't log in to it as this repack's "
                            "database: %s)." % (self.port, e))
        if WINDOWS_PATH_RE.match(actual):
            raise AionError(
                "The Windows copy of the database (started through Proton or the Hub) is still running "
                "on port %d.\nRun 'aion-py stop-wine' to shut it down cleanly, then try again." % self.port)
        if os.path.realpath(actual.rstrip("/")) != os.path.realpath(self.r.data_dir):
            raise AionError("Port %d belongs to a different database (%s). Nothing was sent to it."
                            % (self.port, actual))

    # -- start ---------------------------------------------------------------
    def data_version(self):
        try:
            with open(os.path.join(self.r.data_dir, "mysql_upgrade_info"), "rb") as f:
                return f.read().decode("utf-8", "replace").strip("\0 \r\n")
        except OSError:
            return ""

    def ensure_running(self, allow_upgrade=False):
        if self.is_listening():
            self.assert_own()
            self.check_ready()
            return False
        if self.rt.is_running("db"):
            # Started but not listening yet (or stuck): wait for it below.
            self.wait_listening(time.time())
            self.assert_own()
            self.check_ready()
            return False
        self.check_no_windows_db_process()
        self.check_versions(allow_upgrade)
        if not os.path.isdir(os.path.join(self.r.data_dir, "mysql")):
            self.initialize_fresh()          # leaves the new database running
        else:
            self.write_configs()
            started = time.time()
            self.rt.start_db(self.cnf)
            self.wait_listening(started)
        self.assert_own()
        self.upgrade_if_needed()
        if not os.path.exists(os.path.join(self.r.db_root, "ready.json")):
            # No ready.json means the servers have never run on this data, so an
            # unfinished first-time setup can be set aside safely and redone.
            if self.repack_databases():
                say("Found an unfinished first-time database setup; starting it over.")
                self.restart_fresh()
            try:
                self.import_bootstrap()
            except AionError as e:
                self.stop_quietly()
                self.move_aside(self.r.data_dir)
                raise AionError(str(e) + "\nThe next start tries the setup again.")
        return True

    def repack_databases(self):
        out = self.query("SHOW DATABASES LIKE 'aetherfall\\_%'")
        return [line for line in out.splitlines() if line.strip()]

    def stop_quietly(self):
        self.rt.db_admin(["--defaults-extra-file=" + self.client_cnf, "shutdown"])
        deadline = time.time() + 60
        while time.time() < deadline and (self.is_listening() or self.rt.is_running("db")):
            time.sleep(0.5)
        if self.rt.is_running("db"):
            self.rt.stop_db_hard(30)

    def restart_fresh(self):
        self.stop_quietly()
        self.move_aside(self.r.data_dir)
        self.initialize_fresh()
        self.assert_own()

    def check_no_windows_db_process(self):
        for pid in windows_programs("mysqld.exe", "mariadbd.exe"):
            if pid:
                raise AionError(
                    "The Windows copy of the database is still running through Proton (PID %d). Two copies "
                    "must never use the same data.\nRun 'aion-py stop-wine' first." % pid)

    def check_versions(self, allow_upgrade):
        server = self.rt.server_version()
        data = mariadb_version_of(self.data_version())
        if not server:
            raise AionError("Couldn't determine the MariaDB version.")
        if server[:2] < (10, 10):
            raise AionError("MariaDB %s is too old; the repack needs 10.10 or newer (11.8 recommended)."
                            % ".".join(map(str, server)))
        if data and server[:2] < data[:2]:
            raise AionError("Your database was last used by MariaDB %s, but this MariaDB is %s (older). "
                            "Use MariaDB %d.%d or newer." % (".".join(map(str, data)),
                                                              ".".join(map(str, server)), data[0], data[1]))
        if data and server[:2] > data[:2] and not allow_upgrade:
            say(yellow("The database was created by MariaDB %s; this is MariaDB %s." % (
                ".".join(map(str, data)), ".".join(map(str, server)))))
            say("Starting it here upgrades the data, after which the Windows Hub (MariaDB %d.%d) can't open it."
                % data[:2])
            if not ask_yes_no("Upgrade and continue?"):
                raise AionError("Stopped without changing the database. Use MariaDB %d.%d to keep it as is "
                                "(Docker does this automatically)." % data[:2])

    def wait_listening(self, started, timeout=90):
        deadline = started + timeout
        while not self.is_listening():
            if not self.rt.is_running("db"):
                raise AionError("The database stopped during startup.\n" + self.log_excerpt())
            if time.time() > deadline:
                raise AionError("The database didn't start within %ds.\n%s" % (timeout, self.log_excerpt()))
            time.sleep(0.5)

    def log_excerpt(self):
        lines = tail_lines(os.path.join(self.r.data_dir, "database-error.log"), 15)
        if not lines:
            lines = self.rt.output_tail("db", 15)
        return "Last database log lines:\n  " + "\n  ".join(lines) if lines else "(no database log)"

    def upgrade_if_needed(self):
        res = self.query("SELECT VERSION()")
        data = mariadb_version_of(self.data_version())
        server = mariadb_version_of(res)
        # mariadb-upgrade only acts on a new major.minor version (10.11 -> 11.8);
        # patch releases need nothing and leave mysql_upgrade_info unchanged.
        if data and server and server[:2] > data[:2]:
            say("Updating the database's system tables for MariaDB %s..." % res.strip())
            out = self.rt.db_upgrade(["--defaults-extra-file=" + self.client_cnf, "--silent"])
            if out.returncode != 0:
                warn("mariadb-upgrade reported a problem: " + (out.stderr or out.stdout).strip()[-400:])

    def check_ready(self):
        if not os.path.exists(os.path.join(self.r.db_root, "ready.json")):
            raise AionError("The database is running, but its first-time setup never finished. "
                            "See Server/database/setup-errors.log. No reset was attempted.")

    # -- first-time setup (Start-Database.ps1) ---------------------------------
    def move_aside(self, path):
        aside = os.path.basename(path) + ".failed-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        os.rename(path, os.path.join(self.r.db_root, aside))
        say("Kept the unfinished database setup as Server/database/%s; starting a new setup." % aside)

    def initialize_fresh(self):
        data = self.r.data_dir
        if os.path.isdir(data) and os.listdir(data):
            if os.path.exists(os.path.join(self.r.db_root, "ready.json")):
                raise AionError("The database finished setup earlier, but its mysql system folder is now "
                                "missing. Nothing was changed. Restore Server/database/data from a backup.")
            self.move_aside(data)
        building = os.path.join(self.r.db_root, "data.init")
        if os.path.exists(building):
            self.move_aside(building)
        say("Creating the database (first start)...")
        init_cnf = os.path.join(self.r.db_root, "linux-init.cnf")
        write_text_atomic(init_cnf, self.server_cnf_text(building), mode=0o644)
        log_out = os.path.join(self.r.db_root, "install.log")
        log_err = os.path.join(self.r.db_root, "install-errors.log")
        rc = self.rt.install_db(["--defaults-file=" + init_cnf, "--auth-root-authentication-method=normal",
                                 "--skip-test-db"], log_out, log_err)
        os.unlink(init_cnf)
        if rc != 0:
            reason = (tail_lines(log_err, 3) or tail_lines(log_out, 3) or [""])[-1]
            raise AionError("Database initialization failed (exit %d): %s\nSee Server/database/install-errors.log."
                            % (rc, reason))
        if os.path.isdir(data):
            os.rmdir(data)
        os.rename(building, data)
        # Start once without a root password, set it, then continue normally.
        self.write_configs()
        self.write_client_cnf("")
        started = time.time()
        self.rt.start_db(self.cnf)
        self.wait_listening(started)
        pw = self.root_password.replace("\\", "\\\\").replace("'", "\\'")
        self.query("ALTER USER 'root'@'localhost' IDENTIFIED BY '%s'; FLUSH PRIVILEGES;" % pw)
        self.write_client_cnf(self.root_password)

    def import_bootstrap(self):
        bootstrap = os.path.join(self.r.db_root, "bootstrap.sql")
        say("Importing the initial game database...")
        with open(bootstrap, "rb") as f:
            sql = f.read()
        # MariaDB 11 dumps start with a "sandbox mode" marker that clients older
        # than 10.11.8 / 11.0.6 reject. This file is the repack's own; drop them.
        sql = re.sub(rb"(?m)^/\*M!999999\\- enable the sandbox mode \*/[ \t]*\r?\n", b"", sql)
        res = self.rt.db_client(["--defaults-extra-file=" + self.client_cnf, "--binary-mode",
                                 "--default-character-set=utf8mb4"], input_data=sql)
        with open(os.path.join(self.r.db_root, "setup.log"), "w", encoding="utf-8") as f:
            f.write(res.stdout)
        with open(os.path.join(self.r.db_root, "setup-errors.log"), "w", encoding="utf-8") as f:
            f.write(res.stderr)
        if res.returncode != 0:
            raise AionError("Initial schema import failed. See Server/database/setup-errors.log. "
                            "No database reset or deletion was attempted.")
        brokers = os.path.exists(os.path.join(self.r.db_root, "schema", "broker_sellers_initial.sql"))
        ok = self.query_int("SELECT COUNT(*) FROM aetherfall_ls.account_data") == 0
        ok = ok and self.query_int("SELECT COUNT(*) FROM aetherfall_ls.gameservers WHERE id=1") == 1
        players = self.query_int("SELECT COUNT(*) FROM aetherfall_gs.players")
        if brokers:
            sellers = self.query_int(
                "SELECT COUNT(*) FROM aetherfall_gs.players WHERE ((id BETWEEN 999901 AND 999903 AND "
                "race='ELYOS' AND account_id=-900001 AND account_name='aetherfall_market_elyos') OR "
                "(id BETWEEN 999904 AND 999906 AND race='ASMODIANS' AND account_id=-900002 AND "
                "account_name='aetherfall_market_asmodians')) AND deletion_date IS NULL")
            ok = ok and sellers == 6 and players == 6
        else:
            ok = ok and players == 0
        if not ok:
            raise AionError("Fresh database verification failed; the files were preserved.")
        ready = {"version": 1, "initializedAt": datetime.datetime.now().astimezone().isoformat(),
                 "databaseNames": ["aetherfall_gs", "aetherfall_ls", "aetherfall_cs"],
                 "freshAccounts": 0, "freshCharacters": 0}
        if brokers:
            ready["systemBrokerSellers"] = 6
        write_text_atomic(os.path.join(self.r.db_root, "ready.json"), json.dumps(ready, indent=2), bom=True)
        say(green("Database created."))

    # -- Initialize-PlayerbotPopulation.ps1 ----------------------------------------
    def aetherfall_connections(self):
        return self.query_int("SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE USER='aetherfall'")

    def run_init_step(self, step, label):
        """Run a pre-start setup step. If the tables don't exist yet (a database
        from an older repack), the game server creates them itself on start."""
        try:
            step()
        except AionError as e:
            if "doesn't exist" in str(e) or "1146" in str(e):
                say(dim("  (%s: tables not created yet; the game server sets this up itself)" % label))
                return
            raise

    def init_playerbot_population(self):
        sql_path = os.path.join(self.r.db_root, "schema", "playerbot_population_initial.sql")
        if not os.path.exists(sql_path):
            return
        state = self.query_int("SELECT COUNT(*) FROM aetherfall_gs.playerbot_population_state")
        if state != 0:
            valid = self.query_int(
                "SELECT COUNT(*) FROM aetherfall_gs.playerbot_population_state WHERE id=1 AND version=1 "
                "AND revision>=0 AND import_digest REGEXP '^[0-9a-f]{64}$'")
            if state != 1 or valid != 1:
                raise AionError("Bot population state is invalid. Existing bot data was preserved; an offline "
                                "migration is required.")
            return
        legacy = self.r.p("Server", "game-server", "config", "playerbots")
        for name in ("world-bots.properties", "world-server-population.json",
                     "world-population-events.json", "world-population.json"):
            if os.path.exists(os.path.join(legacy, name)):
                raise AionError("Legacy bot population files exist. They need a native offline import; no "
                                "empty population was created.")
        if self.aetherfall_connections() > 0:
            raise AionError("Close the game, login and chat servers, then start again to initialize the "
                            "missing bot population. Keep the database running.")
        for table in ("playerbot_population_accounts", "playerbot_population_members",
                      "playerbot_world_residents", "playerbot_population_events", "playerbot_roster"):
            if self.query_int("SELECT COUNT(*) FROM aetherfall_gs." + table) != 0:
                raise AionError("Existing bot data in %s needs a native offline migration; it was preserved." % table)
        if self.query_int("SELECT COUNT(*) FROM aetherfall_gs.players WHERE account_id BETWEEN -1023999 AND -1000000"):
            raise AionError("Native world-bot characters already exist; no empty population was created.")
        with open(sql_path, encoding="utf-8-sig") as f:
            sql = f.read()
        result = self.query("USE aetherfall_gs;\nSTART TRANSACTION;\n" + sql + "\nSELECT ROW_COUNT();\nCOMMIT;\n")
        if (result.splitlines() or [""])[-1].strip() != "1":
            raise AionError("Bot population initialization was not applied; existing data was preserved.")
        verified = self.query_int(
            "SELECT COUNT(*) FROM aetherfall_gs.playerbot_population_state WHERE id=1 AND version=1 AND "
            "target=0 AND target_until=0 AND revision=0 AND "
            "import_digest='ce010d7da5cf425bb206e2912423e8d0d688911b422e138a07b408d5925c8bc1'")
        if verified != 1:
            raise AionError("Bot population initialization couldn't be verified. Keep the game servers stopped.")
        say("Initialized the bot population for this repack.")

    # -- Initialize-BrokerSellers.ps1 ------------------------------------------------
    def init_broker_sellers(self):
        sql_path = os.path.join(self.r.db_root, "schema", "broker_sellers_initial.sql")
        if not os.path.exists(sql_path):
            return
        valid_query = ("SELECT COUNT(*) FROM aetherfall_gs.players WHERE deletion_date IS NULL AND "
                       "((id BETWEEN 999901 AND 999903 AND race='ELYOS') OR "
                       "(id BETWEEN 999904 AND 999906 AND race='ASMODIANS'))")
        if self.query_int(valid_query) == 6:
            return
        if self.aetherfall_connections() > 0:
            raise AionError("Close the game, login and chat servers before initializing missing market sellers. "
                            "Keep the database running.")
        occupied = self.query_int("SELECT COUNT(*) FROM aetherfall_gs.players WHERE id BETWEEN 999901 AND 999906")
        conflicts = self.query_int(
            "SELECT COUNT(*) FROM aetherfall_gs.players WHERE (id BETWEEN 999901 AND 999903 AND "
            "(race<>'ELYOS' OR account_id<>-900001 OR account_name<>'aetherfall_market_elyos' OR deletion_date "
            "IS NOT NULL)) OR (id BETWEEN 999904 AND 999906 AND (race<>'ASMODIANS' OR account_id<>-900002 OR "
            "account_name<>'aetherfall_market_asmodians' OR deletion_date IS NOT NULL))")
        if conflicts > 0:
            raise AionError("Reserved market seller IDs contain conflicting characters. They were preserved.")
        with open(sql_path, encoding="utf-8-sig") as f:
            sql = f.read()
        try:
            self.query("USE aetherfall_gs;\n" + sql + "\n")
        except AionError as e:
            raise AionError("Market seller initialization failed; conflicting identities are never "
                            "overwritten. " + str(e))
        if self.query_int(valid_query) != 6:
            raise AionError("Market seller initialization couldn't be verified. Keep the servers closed.")
        say("Initialized %d missing market sellers. Existing accounts, characters and listings were kept."
            % (6 - occupied))

    # -- stop -----------------------------------------------------------------------
    def stop(self, timeout=60):
        if not self.is_listening() and not self.rt.is_running("db"):
            return
        if self.is_listening():
            self.assert_own()
            if self.aetherfall_connections() > 0:
                raise AionError("The servers are still connected to the database. Stop them first.")
            res = self.rt.db_admin(["--defaults-extra-file=" + self.client_cnf, "shutdown"])
            if res.returncode != 0:
                warn("Graceful database shutdown failed: " + (res.stderr or res.stdout).strip()[-300:])
        deadline = time.time() + timeout
        while time.time() < deadline and (self.is_listening() or self.rt.is_running("db")):
            time.sleep(0.5)
        if self.rt.is_running("db"):
            warn("The database is taking long to stop; asking it to terminate.")
            self.rt.stop_db_hard(30)


# --------------------------------------------------------------------------
# Servers (replaces Start-Servers.ps1 and the start.bat windows)
# --------------------------------------------------------------------------

SHIM_JAVA = """#!/bin/sh
# aion.py probe: records the java command the repack's start.sh would run.
printf '%s\\0' "$@" > "$AION_PROBE_ARGS"
env -0 > "$AION_PROBE_ENV"
exit 0
"""
SHIM_JPS = "#!/bin/sh\nexit 0\n"
PROBE_ENV_IGNORE = {"PWD", "OLDPWD", "SHLVL", "_", "AION_PROBE_ARGS", "AION_PROBE_ENV", "PATH"}


def batch_settings(path, env, depth=0, locked=()):
    """Apply the SET lines of a Windows batch file (as used by start.bat and
    config/jvm-options.cmd) to env. Stops at the first label. Names in
    locked keep their current value (settings from aion.conf)."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return env
    base = os.path.dirname(path)
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("::") or re.match(r"(?i)^@?rem(\s|$)", line):
            continue
        if line.startswith(":"):
            break
        rest, cond = line, True
        m = re.match(r"(?i)^if\s+(not\s+)?defined\s+(\S+)\s+(.*)$", line)
        if m:
            neg, var, rest = m.groups()
            cond = (var.upper() not in env) if neg else (var.upper() in env)
        m = re.match(r"(?i)^if\s+exist\s+(\"[^\"]*\"|\S+)\s+(.*)$", rest)
        if m:
            rest = m.group(2)
        if not cond:
            continue
        m = re.match(r'(?i)^call\s+"?([^"]+?)"?\s*$', rest)
        if m and depth < 3:
            target = m.group(1).replace("%~dp0", base + os.sep).replace("\\", os.sep)
            target = os.path.normpath(target if os.path.isabs(target) else os.path.join(base, target))
            batch_settings(target, env, depth + 1, locked)
            continue
        m = re.match(r'(?i)^set\s+"([^=]+)=(.*)"\s*$', rest) or re.match(r"(?i)^set\s+([^=\s]+)=(.*?)\s*$", rest)
        if m and m.group(1).strip().upper() not in locked:
            env[m.group(1).strip().upper()] = expand_batch_vars(m.group(2), env)
    return env


def expand_batch_vars(text, env):
    return re.sub(r"%([A-Za-z0-9_]+)%", lambda m: env.get(m.group(1).upper(), ""), text)


def split_batch_args(text):
    args, cur, quoted, have = [], [], False, False
    for ch in text:
        if ch == '"':
            quoted = not quoted
            have = True
        elif ch in " \t" and not quoted:
            if have:
                args.append("".join(cur))
                cur, have = [], False
        else:
            cur.append(ch)
            have = True
    if have:
        args.append("".join(cur))
    return args


class Servers:
    def __init__(self, repack, runtime, cfg):
        self.r = repack
        self.rt = runtime
        self.cfg = cfg

    def windows_jvm_settings(self, server):
        """AETHERFALL_* values from start.bat / config/jvm-options.cmd."""
        env = {}
        if server.name == "game-server":
            batch_settings(os.path.join(self.r.server_dir(server), "config", "jvm-options.cmd"), env)
        values = {k: v for k, v in env.items() if k.startswith("AETHERFALL_")}
        if self.cfg.get("servers.game_max_heap") and server.name == "game-server":
            values["AETHERFALL_GS_MAX_HEAP"] = self.cfg["servers.game_max_heap"]
        return values

    def java_command(self, server):
        """The JVM arguments for a server, as the repack's own start.sh would
        use them (falls back to reading start.bat)."""
        folder = self.r.server_dir(server)
        settings = self.windows_jvm_settings(server)
        start_sh = os.path.join(folder, "start.sh")
        if os.path.exists(start_sh):
            probed = self._probe_start_sh(server, start_sh, settings)
            if probed:
                return probed
        parsed = self._parse_start_bat(server, settings)
        if parsed:
            return parsed
        heap = ["-Xms1024m", "-XX:MaxRAMPercentage=25"] if server.name == "game-server" else ["-Xmx512m"]
        return heap + ["-XX:+UseNUMA", "-cp", "libs/*", server.main_class], {}

    def _probe_start_sh(self, server, start_sh, settings):
        folder = self.r.server_dir(server)
        probe_dir = tempfile.mkdtemp(prefix="aion-probe-")
        copy = os.path.join(folder, ".aion-probe-start.sh")
        try:
            for name, body in (("java", SHIM_JAVA), ("jps", SHIM_JPS)):
                p = os.path.join(probe_dir, name)
                with open(p, "w") as f:
                    f.write(body)
                os.chmod(p, 0o755)
            with open(start_sh, "rb") as f:
                script = f.read().replace(b"\r\n", b"\n")
            with open(copy, "wb") as f:
                f.write(script)
            args_file = os.path.join(probe_dir, "args")
            env_file = os.path.join(probe_dir, "env")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("JAVA_", "AETHERFALL_", "MSYSTEM"))}
            env.update(settings)
            env.update({"PATH": probe_dir + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
                        "AION_PROBE_ARGS": args_file, "AION_PROBE_ENV": env_file})
            base_env = dict(env)
            subprocess.run(["bash", copy], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            if not os.path.exists(args_file):
                return None
            with open(args_file, "rb") as f:
                args = [a.decode("utf-8", "replace") for a in f.read().split(b"\0")[:-1]]
            extra = {}
            if os.path.exists(env_file):
                with open(env_file, "rb") as f:
                    for item in f.read().split(b"\0"):
                        if b"=" in item:
                            k, v = item.decode("utf-8", "replace").split("=", 1)
                            if k not in PROBE_ENV_IGNORE and base_env.get(k) != v:
                                extra[k] = v
            if server.main_class not in args or "-cp" not in args:
                return None
            return args, extra
        except (OSError, subprocess.SubprocessError):
            return None
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
            try:
                os.unlink(copy)
            except OSError:
                pass

    def _parse_start_bat(self, server, settings):
        bat = os.path.join(self.r.server_dir(server), "start.bat")
        try:
            with open(bat, encoding="utf-8-sig", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            return None
        env = {k.upper(): v for k, v in settings.items()}
        locked = {"AETHERFALL_GS_MAX_HEAP"} if self.cfg.get("servers.game_max_heap") else set()
        batch_settings(bat, env, locked=locked)
        for raw in lines:
            m = re.search(r'(?i)(?:^|["\s\\])java(?:\.exe)?"?\s+(.*)$', raw.strip())
            if m and server.main_class in raw:
                args = split_batch_args(expand_batch_vars(m.group(1), env))
                fixed = []
                for i, a in enumerate(args):
                    if i > 0 and args[i - 1] in ("-cp", "-classpath"):
                        a = a.replace("\\", "/")
                    if a.lower().startswith("-dconsoleencoding="):
                        a = "-DconsoleEncoding=UTF-8"
                    fixed.append(a)
                return fixed, {}
        return None

    # -- lifecycle ----------------------------------------------------------
    def running(self):
        return [s for s in SERVERS if self.rt.is_running(s.name)]

    def check_ports_free(self):
        ports = ServerPorts(self.r)
        ports.assert_startable()
        busy = sorted(set(ports.values.values()) & listening_ports())
        if busy:
            detail = []
            for port in busy:
                names = port_listener_names(port)
                detail.append("%d%s" % (port, (" (" + ", ".join(sorted(names)) + ")") if names else ""))
            raise AionError("These ports are already in use: %s.\nClose that "
                            "program first, or choose other ports with 'aion-py ports set'." % ", ".join(detail))

    def start(self, servers=None):
        servers = servers or SERVERS
        started, share = {}, ShareServer(self.r)
        for server in servers:
            if self.rt.is_running(server.name):
                continue
            if server.name == "game-server":
                try:
                    ScrollTimes(self.r).refresh()
                except OSError as e:
                    warn("Couldn't update how long scrolls last: %s" % e)
            args, extra = self.java_command(server)
            if not any(a.startswith("-Djava.net.preferIPv4Stack") for a in args):
                # Plain IPv4 sockets. Java's default IPv6 sockets list 127.0.0.1
                # ports in /proc/net/tcp6, where Wine's port table (and so the
                # game launcher's "Login port open" check) doesn't look.
                args = ["-Djava.net.preferIPv4Stack=true"] + list(args)
            shared = server.name == "game-server" and share.on
            self.rt.start_java(server, args, dict(extra, **share.environment()) if shared else extra,
                               [share.base] if shared else [])
            started[server.name] = time.time()
            time.sleep(1.0)
        return started

    def wait_ready(self, started_at, timeout=900):
        """Wait until every server listens on its player port, reporting
        progress. Raises with log excerpts if a server stops."""
        begin = time.time()
        ready = set()
        wanted = ServerPorts(self.r)
        last_note = begin
        while True:
            ports = listening_ports()
            for server in SERVERS:
                if server.name in ready:
                    continue
                if wanted.ready(server) in ports:
                    ready.add(server.name)
                    say("  %-6s %s %s" % (server.short, green("ready"), dim("(%s)" % elapsed(time.time() - begin))))
                elif not self.rt.is_running(server.name):
                    raise AionError(self.crash_report(server, started_at.get(server.name, begin)))
            if len(ready) == len(SERVERS):
                return
            now = time.time()
            if now - last_note >= 15:
                last_note = now
                waiting = [s for s in SERVERS if s.name not in ready]
                for server in waiting:
                    failure = self.startup_failure(server)
                    if failure:
                        raise AionError(failure)
                note = self.last_log_line(waiting[-1])
                say(dim("  ... %s still loading (%s)%s" % (", ".join(s.short for s in waiting), elapsed(now - begin),
                                                         (": " + note[:90]) if note else "")))
            if now - begin > timeout:
                raise AionError("The servers didn't become ready within %d minutes. Check 'aion-py logs'."
                                % (timeout // 60))
            time.sleep(1)

    def last_log_line(self, server):
        for line in reversed(tail_lines(os.path.join(self.r.server_dir(server), "log", "server_console.log"), 5)):
            line = line.strip()
            if line:
                # "2026-11-16T00:13:11,993+01:00 INFO  [main] com.x.Class - message" -> "message"
                return line.split(" - ", 1)[1].strip() if " - " in line else line
        return ""

    def startup_failure(self, server):
        """A Java server whose main thread died keeps running without ever
        opening its port. Spot that in its output instead of waiting."""
        out = [l for l in self.rt.output_tail(server.name, 80) if l.strip()]
        for i, line in enumerate(out):
            if 'Exception in thread "main"' in line:
                lines = ["The %s server failed during startup (it's still running but won't finish loading):"
                         % server.short]
                lines += ["  " + l for l in out[i:i + 15]]
                if any("Could not find compiler" in l for l in out[i:]):
                    lines.append("It needs a Java compiler (a JDK) to compile its scripts.")
                lines.append("Run '%s stop', fix the cause, then start again." % nice_path(SCRIPT_PATH))
                return "\n".join(lines)
        return ""

    def crash_report(self, server, since):
        lines = ["The %s server stopped during startup." % server.short]
        out = [l for l in self.rt.output_tail(server.name, 25) if l.strip()]
        if out:
            lines.append("Last output:")
            lines += ["  " + l for l in out[-25:]]
        err = os.path.join(self.r.server_dir(server), "log", "server_errors.log")
        try:
            if os.path.getmtime(err) >= since - 5:
                lines.append("From log/server_errors.log:")
                lines += ["  " + l for l in tail_lines(err, 20)]
        except OSError:
            pass
        return "\n".join(lines)

    def stop(self):
        ok = True
        for server in reversed(SERVERS):
            if self.rt.is_running(server.name):
                say("  stopping %s..." % server.short)
                ok = self.rt.stop_java(server, server.stop_timeout) and ok
        return ok


# --------------------------------------------------------------------------
# Client (replaces Prepare-Client.ps1 and launching from the Hub)
# --------------------------------------------------------------------------

def wine_dos_path(prefix, unix_path):
    """How Wine shows a Linux path in this prefix (deepest drive root wins,
    like ntdll's find_drive_rootA)."""
    unix_path = os.path.realpath(unix_path)
    drives = []
    dosdevices = os.path.join(prefix, "dosdevices")
    try:
        for entry in sorted(os.listdir(dosdevices)):
            if re.match(r"^[a-z]:$", entry):
                try:
                    st = os.stat(os.path.join(dosdevices, entry))
                    drives.append((entry[0].upper(), st.st_dev, st.st_ino))
                except OSError:
                    continue
    except OSError:
        pass
    if not drives:
        drives = [("Z", os.stat("/").st_dev, os.stat("/").st_ino)]
    current = unix_path
    while True:
        try:
            st = os.stat(current)
            for letter, dev, ino in drives:
                if st.st_dev == dev and st.st_ino == ino:
                    rest = os.path.relpath(unix_path, current)
                    rest = "" if rest == "." else rest.replace("/", "\\")
                    return "%s:\\%s" % (letter, rest)
        except OSError:
            pass
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return "Z:" + unix_path.replace("/", "\\")


def ownership_ascii(text):
    """ConvertTo-OwnershipAscii: escape every non-ASCII UTF-16 code unit."""
    out = []
    for ch in text:
        code = ord(ch)
        if code < 0x80:
            out.append(ch)
        elif code <= 0xFFFF:
            out.append("\\u%04x" % code)
        else:
            code -= 0x10000
            out.append("\\u%04x\\u%04x" % (0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF)))
    return "".join(out)


def read_ownership_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    return text.lstrip("\ufeff")


def ps_json_strings(value):
    """The inside of a JSON string as PowerShell 7 and 5.1 would write it."""
    std = json.dumps(value, ensure_ascii=False)[1:-1]
    ps51 = std
    for ch, esc in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("'", "\\u0027")):
        ps51 = ps51.replace(ch, esc)
    return std, ps51


def json_string_pairs(old, new):
    (o1, o2), (n1, n2) = ps_json_strings(old), ps_json_strings(new)
    pairs = [(o1, n1)]
    if o2 != o1:
        pairs.append((o2, n2))
    return pairs


HEX64_RE = re.compile(r'(?<=")[a-fA-F0-9]{64}(?=")')


def prepare_client(repack, win_client):
    """Port of Control/Prepare-Client.ps1: rebases the client's mod metadata
    from the folder it was packaged in to where it is now."""
    client = repack.p("Client")
    state_path = os.path.join(client, "Mods", "portable-client.json")
    if not os.path.exists(state_path):
        return "No portable client metadata; nothing to prepare."
    try:
        with open(repack.p("Control", "Prepare-Client.ps1"), encoding="utf-8-sig", errors="replace") as f:
            new_style = "ConvertTo-OwnershipAscii" in f.read()
    except OSError:
        new_style = True
    state_text = read_ownership_text(state_path)
    state = json.loads(state_text)
    for rel, key, what in (("bin64/Game.dll", "gameDllSha256", "Client binary"),
                           ("bin64/aion.bin", "aionBinSha256", "Client startup binary")):
        want = str(json_get_ci(state, key, "")).lower()
        if want and not os.path.isfile(os.path.join(client, rel)):
            raise AionError("Client/%s is missing. Run 'aion-py verify --repair'." % rel)
        if want and sha256_file(os.path.join(client, rel)).lower() != want:
            raise AionError("%s changed after packaging (%s). No files were changed." % (what, rel))
    old = str(json_get_ci(state, "preparedRoot", ""))
    if old.lower() == win_client.lower():
        hd_textures_ensure(repack, win_client)
        return "Client paths already prepared for this folder."
    if not old:
        return "No packaged client path recorded; nothing to prepare."

    fwd_old, fwd_new = old.replace("\\", "/"), win_client.replace("\\", "/")
    replacements = []
    if new_style:
        replacements.append((ownership_ascii(json.dumps(old)[1:-1]), ownership_ascii(json.dumps(win_client)[1:-1])))
    for a, b in json_string_pairs(old, win_client):
        replacements.append((a, b))
    if new_style:
        replacements.append((ownership_ascii(fwd_old), ownership_ascii(fwd_new)))
    replacements.append((fwd_old, fwd_new))

    docs = {}
    client_real = os.path.realpath(client)
    for rel in json_get_ci(state, "metadataFiles", []) or []:
        path = os.path.normpath(os.path.join(client, rel.replace("\\", "/")))
        if not os.path.realpath(path).startswith(client_real + os.sep):
            raise AionError("Invalid portable metadata path: %s" % rel)
        if not os.path.exists(path):
            continue
        with open(path, "rb") as f:
            before = f.read()
        text = read_ownership_text(path) if new_style else before.decode("utf-8-sig")
        for a, b in replacements:
            text = text.replace(a, b)
        if new_style:
            text = ownership_ascii(text)
        json.loads(text)
        docs[path] = {"before": before, "text": text, "aliases": [sha256_bytes(before)]}

    if new_style:
        # Restore states refer to the hashes of other metadata files: rebase
        # those references too, until nothing changes (chained restores).
        for _ in range(20):
            mapping = {}
            for d in docs.values():
                h = sha256_bytes(d["text"].encode("utf-8"))
                if h not in d["aliases"]:
                    d["aliases"].append(h)
                for alias in d["aliases"]:
                    mapping[alias] = h
            changed = False
            for d in docs.values():
                updated = HEX64_RE.sub(lambda m: mapping.get(m.group(0).lower(), m.group(0)), d["text"])
                if updated != d["text"]:
                    d["text"] = updated
                    changed = True
            if not changed:
                break
        else:
            raise AionError("Portable restore metadata couldn't be reconciled. No files were changed.")
        for d in docs.values():
            json.loads(d["text"])

    ini_path = os.path.join(client, "Mods", "GraphicsOverhaul", "PostFX", "ReShade.ini")
    ini_before = None
    if os.path.exists(ini_path):
        with open(ini_path, "rb") as f:
            ini_before = f.read()
        ini_text = ini_before.decode("utf-8-sig", "replace").replace(old, win_client).replace(fwd_old, fwd_new)
    with open(state_path, "rb") as f:
        state_before = f.read()

    written = []
    try:
        for path, d in docs.items():
            written.append(path)
            with open(path, "wb") as f:
                f.write(d["text"].encode("utf-8"))
        if ini_before is not None:
            with open(ini_path, "wb") as f:
                f.write(ini_text.encode("utf-8"))
        state["preparedRoot"] = win_client
        if new_style:
            write_bytes_atomic(state_path, (ownership_ascii(json.dumps(state, indent=4)) + "\n").encode("ascii"))
        else:
            write_text_atomic(state_path, json.dumps(state, indent=4, ensure_ascii=False), bom=True)
    except BaseException:
        for path in written:
            with open(path, "wb") as f:
                f.write(docs[path]["before"])
        if ini_before is not None:
            with open(ini_path, "wb") as f:
                f.write(ini_before)
        with open(state_path, "wb") as f:
            f.write(state_before)
        raise
    hd_textures_ensure(repack, win_client)
    return "Client paths prepared for this folder (%s)." % win_client


def hd_textures_ensure(repack, win_client):
    """Prepare-Client.ps1 runs 'HDTextures.ps1 -Action Ensure'; so do we."""
    hd = HDTextures(repack, win_client)
    if not hd.available():
        return
    try:
        hd.run("ensure", quiet=True)
    except AionError as e:
        warn("HD textures: %s" % e)


def prefix_processes(prefix):
    """Our processes running in this Wine prefix (Proton, wineserver, .exe)."""
    if not prefix:
        return []
    want = os.path.realpath(prefix)
    found = []
    skip = own_ancestors()
    for pid in own_pids():
        if pid in skip:
            continue
        env = proc_environ(pid)
        cmd = proc_cmdline(pid)
        if env and env.get("WINEPREFIX") and os.path.realpath(env["WINEPREFIX"]) in (want, os.path.join(want, "pfx")):
            found.append((pid, cmd))
        elif want in cmd and is_launcher_process(pid):
            # Processes we can't read the environment of (e.g. inside Proton's
            # container) but that are clearly Proton/umu/Faugus for this prefix.
            found.append((pid, cmd))
    return found


LAUNCHER_NAMES = {"umu-run", "proton", "pv-adverb", "srt-bwrap", "wineserver", "wine", "wine64",
                  "wine-preloader", "wine64-preloader", "steam-runtime-launcher-service"}


def is_launcher_process(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
    except OSError:
        return False
    if not argv:
        return False
    names = [os.path.basename(a) for a in argv[:3]]
    if any(n in LAUNCHER_NAMES for n in names):
        return True
    return len(argv) > 2 and os.path.basename(argv[0]).startswith("python") and argv[1:3] == ["-m", "faugus.runner"]


def own_ancestors():
    """This process and its parents (never close the terminal running us)."""
    pids, pid = set(), os.getpid()
    while pid > 1 and pid not in pids:
        pids.add(pid)
        try:
            with open("/proc/%d/stat" % pid) as f:
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return pids


# --------------------------------------------------------------------------
# ReShade effects on Linux, through vkBasalt
# --------------------------------------------------------------------------

VKBASALT_LAYER_DIRS = ("/usr/share/vulkan/implicit_layer.d", "/etc/vulkan/implicit_layer.d",
                       "/usr/local/share/vulkan/implicit_layer.d", "~/.local/share/vulkan/implicit_layer.d")

# The parts of ReShade.fxh the repack's two shaders use, written for vkBasalt's ReShade FX compiler.
VKBASALT_RESHADE_FXH = """#pragma once
// Minimal ReShade.fxh for the repack's Aion shaders under vkBasalt (written by aion.py).
namespace ReShade
{
    float GetAspectRatio() { return BUFFER_WIDTH * BUFFER_RCP_HEIGHT; }
    float2 GetPixelSize() { return float2(BUFFER_RCP_WIDTH, BUFFER_RCP_HEIGHT); }
    float2 GetScreenSize() { return float2(BUFFER_WIDTH, BUFFER_HEIGHT); }
#define AspectRatio GetAspectRatio()
#define PixelSize GetPixelSize()
#define ScreenSize GetScreenSize()
    texture BackBufferTex : COLOR;
    sampler BackBuffer { Texture = BackBufferTex; };
}

void PostProcessVS(in uint id : SV_VertexID, out float4 position : SV_Position, out float2 texcoord : TEXCOORD)
{
    texcoord.x = (id == 2) ? 2.0 : 0.0;
    texcoord.y = (id == 1) ? 2.0 : 0.0;
    position = float4(texcoord * float2(2.0, -2.0) + float2(-1.0, 1.0), 0.0, 1.0);
}
"""


AION_RCAS_FX = """// FSR sharpening: AMD FidelityFX FSR 1 RCAS (Robust Contrast Adaptive Sharpening) for vkBasalt.
// Written by aion.py; rewritten before every launch with the strength from aion.conf.
// Ported from FsrRcasF in ffx_fsr1.h of AMD FidelityFX FSR 1:
// Copyright (c) 2021 Advanced Micro Devices, Inc. All rights reserved.
// Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
// associated documentation files (the "Software"), to deal in the Software without restriction,
// including without limitation the rights to use, copy, modify, merge, publish, distribute,
// sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is
// furnished to do so, subject to the following conditions: The above copyright notice and this
// permission notice shall be included in all copies or substantial portions of the Software.
// THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT
// NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
// NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM,
// DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
// OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
#include "ReShade.fxh"

// AMD's scale, in stops: 0.0 is the strongest, and every 1.0 halves it.
uniform float Sharpness < ui_type = "slider"; ui_min = 0.0; ui_max = 2.0; > = 0.4;

#define FSR_RCAS_LIMIT (0.25 - (1.0 / 16.0))

float3 RcasLoad(float2 uv, float2 offset)
{
    return tex2Dlod(ReShade::BackBuffer, float4(uv + offset * ReShade::PixelSize, 0.0, 0.0)).rgb;
}

float3 RcasPS(float4 vpos : SV_Position, float2 uv : TEXCOORD) : SV_Target
{
    // The 3x3 neighbourhood RCAS uses:   b
    //                                  d e f
    //                                    h
    float3 b = RcasLoad(uv, float2( 0.0, -1.0));
    float3 d = RcasLoad(uv, float2(-1.0,  0.0));
    float3 e = RcasLoad(uv, float2( 0.0,  0.0));
    float3 f = RcasLoad(uv, float2( 1.0,  0.0));
    float3 h = RcasLoad(uv, float2( 0.0,  1.0));
    // Min and max of the ring.
    float3 mn4 = min(min(b, d), min(f, h));
    float3 mx4 = max(max(b, d), max(f, h));
    // Limiters: the most sharpening possible before clipping (guarded against dividing by zero).
    float3 hitMin = min(mn4, e) / max(4.0 * mx4, 1e-5);
    float3 hitMax = (1.0 - max(mx4, e)) / min(4.0 * mn4 - 4.0, -1e-5);
    float3 lobeRGB = max(-hitMin, hitMax);
    float lobe = max(-FSR_RCAS_LIMIT, min(max(lobeRGB.r, max(lobeRGB.g, lobeRGB.b)), 0.0)) * exp2(-Sharpness);
    // Resolve.
    return (lobe * (b + d + f + h) + e) / (4.0 * lobe + 1.0);
}

technique AionRCAS < ui_label = "FSR sharpening (RCAS)"; >
{
    pass
    {
        VertexShader = PostProcessVS;
        PixelShader = RcasPS;
    }
}
"""

RESHADE_MODES = {"off": "off", "no": "off", "false": "off", "0": "off",
                 "on": "on", "repack": "on", "yes": "on", "true": "on", "1": "on",
                 "sharpen": "sharpen", "fsr": "sharpen", "rcas": "sharpen", "custom": "custom", "own": "custom"}
RESHADE_NAMES = {"off": "off", "on": "the repack's effects", "sharpen": "FSR sharpening only",
                 "custom": "your own effects"}


def vkbasalt_installed():
    for d in VKBASALT_LAYER_DIRS:
        if glob.glob(os.path.join(os.path.expanduser(d), "vkBasalt*.json")):
            return True
    return False


class PostEffects:
    """The repack's ReShade preset (SMAA, then Aion_LightAndColor, then Aion_FineDetail, in the
    preset's order), rebuilt as a vkBasalt configuration. The repack's own shader files are
    copied, with the values from its preset (AionEnhanced.ini, which updates keep), into
    Client/Mods/GraphicsOverhaul/vkBasalt."""

    SHADERS = (("aion_light", "AionPresentation.fx"), ("aion_detail", "AionDetail.fx"))
    POSTFX = "Client/Mods/GraphicsOverhaul/PostFX"

    def __init__(self, repack):
        self.r = repack
        self._resolver = Updater(repack)
        self.out = self._resolver.live_path("Client/Mods/GraphicsOverhaul/vkBasalt")
        self.conf = os.path.join(self.out, "vkBasalt.conf")
        self.log = os.path.join(self.out, "vkBasalt.log")

    def source(self, *parts):
        return self._resolver.live_path("/".join((self.POSTFX,) + parts))

    @property
    def custom_conf(self):
        return os.path.join(self.out, "my-effects.conf")

    @property
    def rcas_path(self):
        return os.path.join(self.out, "AionRCAS.fx")

    def available(self, mode="on"):
        """The repack's effects need its shader files; FSR sharpening and your own don't."""
        if mode != "on":
            return True
        return all(os.path.isfile(self.source("Shaders", f)) for _, f in self.SHADERS)

    @staticmethod
    def stops(strength):
        """aion.conf's strength (0-1, 1 = sharpest) as AMD's sharpness in stops (0 = sharpest)."""
        try:
            strength = float(strength)
        except (TypeError, ValueError):
            strength = 0.8
        strength = min(1.0, max(0.0, strength))
        return round(2.0 * (1.0 - strength), 3)

    def _support_files(self, strength):
        """The include file and the FSR sharpening shader, for every mode that uses vkBasalt."""
        os.makedirs(os.path.join(self.out, "include"), exist_ok=True)
        write_text_atomic(os.path.join(self.out, "include", "ReShade.fxh"), VKBASALT_RESHADE_FXH)
        rcas = AION_RCAS_FX.replace("ui_max = 2.0; > = 0.4;", "ui_max = 2.0; > = %s;" % self.stops(strength))
        write_text_atomic(self.rcas_path, rcas)
        return os.path.join(self.out, "include")

    def write_custom_template(self, include):
        """A starting point for your own effects; written once, never changed afterwards."""
        if os.path.exists(self.custom_conf):
            return False
        text = "\n".join([
            "# Your own vkBasalt effects for Aion Aetherfall. aion.py uses this file while ReShade is set",
            "# to your own effects ('aion-py reshade custom') and never changes it.",
            "#",
            "# 'effects' runs left to right, separated by colons. vkBasalt's built-in ones: cas (AMD CAS",
            "# sharpening), dls (denoised luma sharpening), fxaa, smaa and lut. A ReShade .fx shader gets a",
            "# name of your choice set to its path, and that name goes in 'effects' too.",
            "effects = aion_rcas",
            "",
            "# FSR 1's sharpening (RCAS), kept up to date by aion.py. Its strength is reshade_sharpness in",
            "# aion.conf ('aion-py reshade sharpen 0.6' changes it).",
            'aion_rcas = "%s"' % self.rcas_path,
            "",
            "# Examples:",
            "#   effects = cas",
            "#   casSharpness = 0.4",
            "#",
            "#   effects = smaa:aion_rcas",
            '#   lumasharpen = "/home/you/reshade-shaders/Shaders/LumaSharpen.fx"',
            "#   effects = lumasharpen",
            "",
            "# Where shaders look for their #include files and textures. A downloaded shader collection",
            "# usually needs these pointed at its own Shaders and Textures folders.",
            'reshadeIncludePath = "%s"' % include,
            'reshadeTexturePath = "%s"' % include,
            "",
            "toggleKey = Scroll_Lock",
            "enableOnLaunch = True",
            "depthCapture = off",
            ""])
        write_text_atomic(self.custom_conf, text)
        return True

    def config_for(self, mode, strength=0.8):
        """Write what the mode needs and return the vkBasalt config file to use."""
        if mode == "custom":
            self.write_custom_template(self._support_files(strength))
            return self.custom_conf
        if mode == "sharpen":
            include = self._support_files(strength)
            lines = [
                "# Written by aion.py: FSR 1's sharpening (RCAS) only; rewritten before every launch.",
                "# Strength: reshade_sharpness in aion.conf (0-1). Scroll Lock switches it in game.",
                "effects = aion_rcas",
                'aion_rcas = "%s"' % self.rcas_path,
                'reshadeIncludePath = "%s"' % include,
                'reshadeTexturePath = "%s"' % include,
                "toggleKey = Scroll_Lock",
                "enableOnLaunch = True",
                "depthCapture = off",
            ]
            write_text_atomic(self.conf, "\n".join(lines) + "\n")
            return self.conf
        self._support_files(strength)
        return self.write()

    def preset_values(self):
        """{'AionPresentation.fx': {'BloomStrength': '0.14', ...}, ...} from the repack's preset."""
        values, section = {}, None
        try:
            with open(self.source("AionEnhanced.ini"), encoding="utf-8-sig", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    m = re.match(r"^\[(.+)\]$", line)
                    if m:
                        section = m.group(1)
                    elif section and "=" in line:
                        k, v = line.split("=", 1)
                        values.setdefault(section, {})[k.strip()] = v.strip()
        except OSError:
            pass
        return values

    def write(self):
        if not self.available():
            raise AionError("The repack's ReShade shaders are missing (Client/Mods/GraphicsOverhaul/PostFX/Shaders).")
        os.makedirs(os.path.join(self.out, "include"), exist_ok=True)
        presets = self.preset_values()
        paths = {}
        for name, fname in self.SHADERS:
            with open(self.source("Shaders", fname), encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
            for key, value in presets.get(fname, {}).items():
                if re.match(r"^-?[0-9]+(\.[0-9]+)?$", value):
                    text = re.sub(r"(uniform\s+float\s+%s\s*<[^>]*>\s*=\s*)[-0-9.]+(\s*;)" % re.escape(key),
                                  lambda m: m.group(1) + value + m.group(2), text)
            dest = os.path.join(self.out, fname)
            write_text_atomic(dest, text)
            paths[name] = dest
        write_text_atomic(os.path.join(self.out, "include", "ReShade.fxh"), VKBASALT_RESHADE_FXH)
        include = os.path.join(self.out, "include")
        lines = [
            "# Written by aion.py from the repack's ReShade preset; rewritten before every launch.",
            "# To change the effect strength, edit the values in",
            "# Client/Mods/GraphicsOverhaul/PostFX/AionEnhanced.ini (updates keep that file).",
            "# Scroll Lock switches the effects off and on in game, like ReShade in the repack.",
            "effects = smaa:" + ":".join(name for name, _ in self.SHADERS),
        ] + ['%s = "%s"' % (name, path) for name, path in paths.items()] + [
            'reshadeIncludePath = "%s"' % include,
            'reshadeTexturePath = "%s"' % include,
            "toggleKey = Scroll_Lock",
            "enableOnLaunch = True",
            "depthCapture = off",
            "smaaEdgeDetection = luma",
            "smaaThreshold = 0.05",
            "smaaMaxSearchSteps = 32",
            "smaaMaxSearchStepsDiag = 16",
            "smaaCornerRounding = 25",
        ]
        write_text_atomic(self.conf, "\n".join(lines) + "\n")
        return self.conf


def prefix_user_reg(prefix):
    """The Wine prefix's per-user registry file (umu prefixes may also have a pfx link)."""
    if not prefix:
        return None
    for path in (os.path.join(prefix, "user.reg"), os.path.join(prefix, "pfx", "user.reg")):
        if os.path.isfile(path):
            return path
    return None


def wine_reg_dword(text, key, name):
    """Value of a REG_DWORD in Wine registry file text, or None. key uses single backslashes."""
    header = "[" + key.replace("\\", "\\\\").lower() + "]"
    inside = False
    for line in text.split("\n"):
        if line.startswith("["):
            inside = line.lower().startswith(header)
            continue
        if inside:
            m = re.match(r'^"%s"=dword:([0-9a-fA-F]{8})\s*$' % re.escape(name), line, re.I)
            if m:
                return int(m.group(1), 16)
    return None


def set_wine_reg_dword(text, key, name, value):
    """Return Wine registry file text with key\\name set to a REG_DWORD (key added if missing)."""
    escaped = key.replace("\\", "\\\\")
    header = "[" + escaped.lower() + "]"
    entry = '"%s"=dword:%08x' % (name, value)
    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if line.lower().startswith(header)), None)
    if start is None:
        now = int(time.time())
        block = ["[%s] %d" % (escaped, now), "#time=%x" % ((now + 11644473600) * 10000000), entry, ""]
        while lines and lines[-1] == "":
            lines.pop()
        return "\n".join(lines + [""] + block)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines))
    for i in range(start + 1, end):
        if re.match(r'^"%s"=' % re.escape(name), lines[i], re.I):
            lines[i] = entry
            return "\n".join(lines)
    at = start + 1
    while at < end and lines[at].startswith("#"):
        at += 1
    lines.insert(at, entry)
    return "\n".join(lines)


def prefix_has_dotnet(prefix):
    """True if Microsoft's .NET Framework 4 is in the prefix (its runtime, clr.dll). Without it,
    Proton runs .NET programs on Wine Mono, whose decompression can't unpack the client's .pak
    files: the launcher then stops at "Preparing custom quests" with "Corrupted data ReadInternal".
    None if the prefix hasn't been created yet."""
    for root in (prefix, os.path.join(prefix, "pfx")):
        windows = os.path.join(root, "drive_c", "windows")
        if os.path.isdir(windows):
            return any(os.path.isfile(os.path.join(windows, "Microsoft.NET", fw, "v4.0.30319", "clr.dll"))
                       for fw in ("Framework64", "Framework"))
    return None


DOTNET_ADVICE = ("The launcher needs Microsoft .NET 4.8 in the Wine prefix: Proton's built-in stand-in can't "
                 "unpack the game's quest and interface files. Install it once (10-20 minutes) with: "
                 "%s winetricks dotnet48")

# The game's d3dx9_38.dll hands shaders written for Pixel Shader 1.x (some ground, shadow and distant-model
# shaders at high settings) to d3dx9_31.dll, the last Microsoft compiler that builds them. The game doesn't
# ship it (on Windows the DirectX runtime does), so Wine's stand-in is loaded, which can't build them
# ("texld is not supported for the current target"): those shaders are skipped and draw as black ground
# and black distant models.
LEGACY_D3DX9 = "d3dx9_31"
LEGACY_D3DX9_ADVICE = ("Microsoft's %s.dll isn't in the Wine prefix, so some ground and shadow shaders can't be built "
                       "and draw black. Install it once (about 100 MB download) with: %%s winetricks %s"
                       % (LEGACY_D3DX9, LEGACY_D3DX9))


def prefix_has_microsoft_dll(prefix, name):
    """True if Microsoft's own copy of a system DLL is in the prefix's 64-bit system32, False if it's
    Wine's stand-in or missing, None if the prefix hasn't been created yet."""
    for root in (prefix, os.path.join(prefix, "pfx")):
        windows = os.path.join(root, "drive_c", "windows")
        if os.path.isdir(windows):
            try:
                with open(os.path.join(windows, "system32", name + ".dll"), "rb") as f:
                    data = f.read()
            except OSError:
                return False
            return b"Wine builtin DLL" not in data[:4096] and "Microsoft".encode("utf-16-le") in data
    return None


def game_setting(client_dir, name):
    """A setting the game reads at start: Client/system.ovr (plain text) overrides Client/system.cfg
    (each line XORed with 0xFF). '' if neither has it."""
    pattern = re.compile(r'^\s*%s\s*=\s*"([^"]*)"' % re.escape(name), re.I)
    value = ""
    try:
        with open(os.path.join(client_dir, "system.cfg"), "rb") as f:
            for raw in f.read().split(b"\n"):
                raw = raw.rstrip(b"\r")
                if raw and not raw.startswith(b"--"):
                    m = pattern.match(bytes(b ^ 0xFF for b in raw).decode("latin-1"))
                    if m:
                        value = m.group(1)
    except OSError:
        pass
    try:
        with open(os.path.join(client_dir, "system.ovr"), encoding="latin-1") as f:
            for line in f:
                m = pattern.match(line)
                if m:
                    value = m.group(1)
    except OSError:
        pass
    return value


class LauncherRendering:
    """The WPF launcher draws its see-through window through Direct3D 9, which Proton
    turns into Vulkan (DXVK). That path can leave most of the window undrawn (only the
    background and the Play button), so by default the launcher draws in software.
    WPF reads HKCU\\Software\\Microsoft\\Avalon.Graphics\\DisableHWAcceleration;
    aion.bin doesn't use WPF, so the game keeps the graphics card."""
    KEY = r"Software\Microsoft\Avalon.Graphics"
    NAME = "DisableHWAcceleration"

    def __init__(self, client):
        self.client = client

    def want_software(self):
        return (self.client.cfg.get("client.launcher_rendering") or "software").strip().lower() not in (
            "hardware", "gpu", "off", "no", "false", "0")

    def pending(self):
        """True if the prefix's registry doesn't match the setting yet."""
        path = prefix_user_reg(self.client.prefix)
        if not path:
            return False
        with open(path, "rb") as f:
            text = f.read().decode("latin-1")
        current = wine_reg_dword(text, self.KEY, self.NAME)
        return (current == 1) != self.want_software()

    def create_prefix(self):
        """A brand-new prefix has no registry file yet. Let Proton create the prefix with
        the value already set, so the launcher's very first start draws in software too."""
        c = self.client
        cmd = [c.umu, "reg", "add", "HKCU\\" + self.KEY, "/v", self.NAME, "/t", "REG_DWORD", "/d", "1", "/f"]
        try:
            return subprocess.call(cmd, env=c.proton_env(), cwd=c.prefix, stdout=subprocess.DEVNULL) == 0
        except OSError:
            return False

    def apply(self):
        """Write the setting into user.reg. Only call while nothing runs in the prefix
        (wineserver keeps the registry in memory and writes it back when it exits)."""
        path = prefix_user_reg(self.client.prefix)
        if not path:
            return False
        with open(path, "rb") as f:
            text = f.read().decode("latin-1")
        current = wine_reg_dword(text, self.KEY, self.NAME)
        software = self.want_software()
        if (current == 1) == software:
            return False
        write_bytes_atomic(path, set_wine_reg_dword(text, self.KEY, self.NAME, 1 if software else 0).encode("latin-1"))
        return True


def amd_gpu_present():
    """An AMD graphics chip (PCI vendor 0x1002) handled by the kernel's DRM drivers."""
    for path in glob.glob("/sys/class/drm/card*/device/vendor"):
        try:
            with open(path) as f:
                if f.read().strip().lower() == "0x1002":
                    return True
        except OSError:
            continue
    return False


# Aion runs on a heavily modified CryEngine 1, which takes AMD-only code paths (DF depth formats for
# shadows). With an NVIDIA GPU reported, it takes the path most tested under DXVK (as on an NVIDIA
# laptop). The black ground tiles once blamed on this also show with wined3d; see GAME_D3DX9. DXVK ships the same fix
# for Far Cry 1, the original CryEngine game. DXVK_CONFIG adds to the repack's own Client/dxvk.conf.
# hideAmdGpu alone: with a custom vendor ID as well, DXVK skips hideAmdGpu and keeps the AMD device ID
# and name, so the game would see a mixed identity. hideAmdGpu reports a whole NVIDIA card.
DXVK_AMD_FIX = "d3d9.hideAmdGpu = True; d3d9.supportDFFormats = False"

# Aion compiles its shaders from Client/Shaders/shaders.pak while it runs, through this DLL, and keeps
# them in Client/Shaders/Cache. Wine skips the game's own (Microsoft) copy for its built-in one unless
# told otherwise; for this old D3DX version that compiles with vkd3d-shader's HLSL compiler.
GAME_D3DX9 = "d3dx9_38"


class ShaderCache:
    """Client/Shaders/Cache: shaders the game compiled. The cache names don't say which compiler built
    them or which GPU brand the game believed it had, so a cache built one way is reused the other way.
    When either changes, the cache is moved aside (one backup kept) and the game rebuilds it."""

    def __init__(self, client):
        self.client = client
        self.r = client.r
        self.dir = self.r.p("Client", "Shaders", "Cache")
        self.stamp = os.path.join(self.r.state_dir, "shader-cache.json")
        self.backup = os.path.join(self.r.state_dir, "backups", "shader-cache")

    def key(self):
        legacy = prefix_has_microsoft_dll(self.client.prefix, LEGACY_D3DX9) if self.client.prefix else None
        return {"compiler": self.client.shader_compiler(), "gpu": self.client.reported_gpu(),
                "legacy_compiler": "microsoft" if legacy else "wine",
                "shader_model": game_setting(self.r.p("Client"), "r_ShaderModel")}

    def count(self):
        n = 0
        for _, _, files in os.walk(self.dir):
            n += len(files)
        return n

    def built_with(self):
        try:
            data = read_json(self.stamp)
            return {k: str(data.get(k) or "") for k in self.key()}
        except (OSError, ValueError, AttributeError):
            return None

    def pending(self):
        return self.built_with() != self.key()

    def reset(self):
        """Move the compiled shaders to Server/.linux/backups/shader-cache, leaving the empty
        folders, and record what the next cache will be built with. Returns how many were moved."""
        moved = self.count() if os.path.isdir(self.dir) else 0
        if moved:
            folders = [d for d in os.listdir(self.dir) if os.path.isdir(os.path.join(self.dir, d))]
            if os.path.lexists(self.backup):
                shutil.rmtree(self.backup)
            os.makedirs(os.path.dirname(self.backup), exist_ok=True)
            shutil.move(self.dir, self.backup)
            os.makedirs(self.dir)
            for d in folders:
                os.makedirs(os.path.join(self.dir, d), exist_ok=True)
        os.makedirs(self.r.state_dir, exist_ok=True)
        data = dict(self.key(), cleared=time.strftime("%Y-%m-%d %H:%M:%S"), moved=moved)
        write_text_atomic(self.stamp, json.dumps(data, indent=2) + "\n")
        return moved


def nvidia_driver_loaded():
    try:
        return bool(os.listdir("/proc/driver/nvidia/gpus"))
    except OSError:
        return False


class Client:
    def __init__(self, repack, cfg):
        self.r = repack
        self.cfg = cfg
        self.prefix = os.path.expanduser(cfg.get("client.wine_prefix", "") or default_wine_prefix())
        self.proton = cfg.get("client.proton", "") or "GE-Proton"
        self.umu = cfg.get("client.umu_run", "") or detect_umu()
        self.process = None

    def ensure_prefix_dir(self):
        """Create an empty prefix folder in your home folder; umu-run fills it on first start."""
        if self.prefix and not os.path.isdir(self.prefix):
            home = os.path.realpath(os.path.expanduser("~"))
            target = os.path.realpath(self.prefix)
            if target.startswith(home + os.sep):
                os.makedirs(target, exist_ok=True)
                return True
        return False

    def reshade_mode(self):
        return RESHADE_MODES.get((self.cfg.get("client.reshade") or "off").strip().lower(), "off")

    def reshade_on(self):
        return self.reshade_mode() != "off"

    def reshade_strength(self):
        return self.cfg.get("client.reshade_sharpness") or "0.8"

    def gpu_mode(self):
        want = (self.cfg.get("client.gpu") or "auto").strip().lower()
        if want in ("default", "off", "none", "integrated", "igpu"):
            return "default"
        if want == "nvidia":
            return "nvidia"
        return "nvidia" if nvidia_driver_loaded() else "default"

    def amd_fix(self):
        """True if DXVK should report the AMD GPU as NVIDIA for the game."""
        want = (self.cfg.get("client.amd_fix") or "auto").strip().lower()
        if want in ("off", "no", "false", "0") or self.gpu_mode() == "nvidia" or self.renderer() != "dxvk":
            return False
        return want in ("on", "yes", "true", "1") or amd_gpu_present()

    def renderer(self):
        return "wined3d" if (self.cfg.get("client.renderer") or "dxvk").strip().lower() == "wined3d" else "dxvk"

    def game_d3dx9(self):
        return self.r.p("Client", "bin64", GAME_D3DX9 + ".dll")

    def shader_compiler_wanted(self):
        return "wine" if (self.cfg.get("client.shader_compiler") or "microsoft").strip().lower() == "wine" \
            else "microsoft"

    def shader_compiler(self):
        """'microsoft': the game's own d3dx9_38.dll compiles its shaders, as on Windows. Wine would
        otherwise use its built-in copy, since it replaces Microsoft DLLs in a game folder by default."""
        if self.shader_compiler_wanted() == "microsoft" and os.path.isfile(self.game_d3dx9()):
            return "microsoft"
        return "wine"

    def reported_gpu(self):
        """The graphics chip brand the game is told about (its shaders can depend on it)."""
        if self.gpu_mode() == "nvidia" or self.amd_fix():
            return "nvidia"
        return "amd" if amd_gpu_present() else "other"

    def windows_client_path(self):
        return wine_dos_path(self.prefix, self.r.p("Client")) if self.prefix else "Z:" + self.r.p("Client").replace("/", "\\")

    def prepare(self):
        return prepare_client(self.r, self.windows_client_path())

    def proton_env(self):
        env = dict(os.environ)
        env["WINEPREFIX"] = self.prefix
        env["PROTONPATH"] = self.proton
        env.setdefault("GAMEID", "umu-default")
        if self.gpu_mode() == "nvidia":
            # PRIME render offload: run the game on the NVIDIA card instead of the
            # integrated GPU (where DXVK has to emulate Aion's depth format).
            env.setdefault("__NV_PRIME_RENDER_OFFLOAD", "1")
            env.setdefault("__VK_LAYER_NV_optimus", "NVIDIA_only")
            env.setdefault("__GLX_VENDOR_LIBRARY_NAME", "nvidia")
            env.setdefault("DXVK_FILTER_DEVICE_NAME", "NVIDIA")
        # Wine's built-in powershell.exe does nothing and reports success, which is
        # what the launcher needs: its PowerShell steps are handled by this tool.
        overrides = [o for o in env.get("WINEDLLOVERRIDES", "").split(";")
                     if o and not o.strip().lower().startswith(("powershell.exe", GAME_D3DX9, LEGACY_D3DX9))]
        overrides.append("powershell.exe=b")
        if self.shader_compiler() == "microsoft":
            # Aion compiles its shaders while it runs. Use Microsoft's compilers for that, as on Windows:
            # the game's own d3dx9_38.dll, and for its Pixel Shader 1.x shaders d3dx9_31.dll, which
            # 'winetricks d3dx9_31' puts in the prefix (see LEGACY_D3DX9). Wine's stand-ins can't build
            # all of them, and the game skips a shader that fails: black ground and black distant models.
            overrides.append(GAME_D3DX9 + "=n,b")
            overrides.append(LEGACY_D3DX9 + "=n,b")
        env["WINEDLLOVERRIDES"] = ";".join(overrides)
        if self.renderer() == "wined3d":
            env["PROTON_USE_WINED3D"] = "1"
        else:
            if self.amd_fix():
                env["DXVK_CONFIG"] = "; ".join(x for x in (env.get("DXVK_CONFIG", "").strip(" ;"), DXVK_AMD_FIX) if x)
            # Proton switches DXVK's log off; keep it (Server/.linux/logs/dxvk/aion_d3d9.log) for diagnosing
            # graphics problems. DXVK runs as a Windows DLL, so it gets the Z: (whole file system) path.
            if "DXVK_LOG_PATH" not in env:
                logs = os.path.join(self.r.logs_dir, "dxvk")
                try:
                    os.makedirs(logs, exist_ok=True)
                    env["DXVK_LOG_PATH"] = "Z:" + logs.replace("/", "\\")
                    env.setdefault("DXVK_LOG_LEVEL", "info")
                except OSError:
                    pass
        if self.reshade_on() and self.renderer() == "wined3d":
            warn("ReShade effects need the dxvk renderer; starting without them ('aion-py renderer dxvk').")
        elif self.reshade_on():
            if not vkbasalt_installed():
                warn("ReShade effects are on, but vkBasalt isn't installed (paru -S vkbasalt). Starting without them.")
            else:
                try:
                    effects = PostEffects(self.r)
                    env["VKBASALT_CONFIG_FILE"] = effects.config_for(self.reshade_mode(), self.reshade_strength())
                    env["VKBASALT_LOG_FILE"] = effects.log
                    env["ENABLE_VKBASALT"] = "1"
                except (AionError, OSError) as e:
                    warn("ReShade effects: %s Starting without them." % e)
        return env

    def winetricks(self, verbs):
        """Install Windows components (e.g. dotnet48) into the game's prefix
        with umu-run's built-in winetricks. Runs in the foreground."""
        if not self.umu:
            raise AionError("umu-run wasn't found. Install Faugus Launcher or umu-launcher, or set "
                            "'umu_run =' in %s." % CONFIG_PATH)
        if not self.prefix or not os.path.isdir(self.prefix):
            raise AionError("The Wine prefix %s doesn't exist. Set 'wine_prefix =' in %s."
                            % (self.prefix or "(not set)", CONFIG_PATH))
        return subprocess.call([self.umu, "winetricks", "-q"] + list(verbs), env=self.proton_env(),
                               cwd=self.prefix)

    def launch(self):
        if not self.umu:
            raise AionError("umu-run wasn't found. Install Faugus Launcher or umu-launcher, or set "
                            "'umu_run =' in %s." % CONFIG_PATH)
        if not self.prefix:
            raise AionError("No Wine prefix configured. Set 'wine_prefix =' in %s." % CONFIG_PATH)
        exe = self.r.p("Client", "Aetherfall Launcher.exe")
        if not os.path.exists(exe):
            raise AionError("Client/Aetherfall Launcher.exe is missing.")
        env = self.proton_env()
        self.r.ensure_state_dirs()
        log_path = os.path.join(self.r.logs_dir, "client.log")
        log = open(log_path, "wb")
        notes = ["aion.py %s, %s" % (TOOL_VERSION, time.strftime("%Y-%m-%d %H:%M:%S")),
                 "renderer: %s" % ("wined3d (PROTON_USE_WINED3D=1)" if self.renderer() == "wined3d" else "dxvk"),
                 "shader compiler: %s" % ("Microsoft (the game's d3dx9_38.dll)" if self.shader_compiler() == "microsoft"
                                          else "Wine's built-in"),
                 "%s.dll in the prefix: %s" % (LEGACY_D3DX9, {True: "Microsoft's", False: "Wine's stand-in",
                                                              None: "(no prefix yet)"}[
                     prefix_has_microsoft_dll(self.prefix, LEGACY_D3DX9)]),
                 "WINEDLLOVERRIDES: %s" % env.get("WINEDLLOVERRIDES", ""),
                 "DXVK_CONFIG: %s" % (env.get("DXVK_CONFIG") or "(none)"),
                 "DXVK log: %s" % (env.get("DXVK_LOG_PATH") or "(off)"),
                 "ReShade effects: %s" % RESHADE_NAMES[self.reshade_mode()]]
        log.write(("".join("# %s\n" % n for n in notes) + "\n").encode("utf-8"))
        log.flush()
        try:
            self.process = subprocess.Popen([self.umu, exe], cwd=self.r.p("Client"), env=env,
                                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                            start_new_session=True)
        finally:
            log.close()
        return log_path


# --------------------------------------------------------------------------
# Updater (port of Control/Update-Repack.ps1)
# --------------------------------------------------------------------------

PATCH_PATH_BAD = re.compile(r"(^|[\\/])\.\.([\\/]|$)|[:\x00-\x1f]")


class Progress:
    def __init__(self, label, total, unit="bytes"):
        self.label, self.total, self.unit = label, total, unit
        self.done = 0
        self.start = time.time()
        self.last = self.start if not sys.stdout.isatty() else 0.0
        self.tty = sys.stdout.isatty()
        self._lock = threading.Lock()

    def add(self, n, current=""):
        with self._lock:
            self.done += n
            self.show(current)

    def show(self, current="", force=False):
        now = time.time()
        if not force and now - self.last < (0.5 if self.tty else 10):
            return
        self.last = now
        if self.unit == "bytes":
            amount = "%s / %s" % (human_bytes(self.done), human_bytes(self.total))
            rate = self.done / max(now - self.start, 0.001)
            extra = "  %s/s" % human_bytes(rate) if self.label.startswith("Download") else ""
        else:
            amount = "%d / %d" % (self.done, self.total)
            extra = ""
        pct = (100.0 * self.done / self.total) if self.total else 100.0
        line = "  %s: %5.1f%%  %s%s" % (self.label, pct, amount, extra)
        if self.tty:
            sys.stdout.write("\r" + line[:110].ljust(110))
            sys.stdout.flush()
        else:
            say(line)

    def finish(self):
        self.done = self.total
        self.show(force=True)
        if self.tty:
            sys.stdout.write("\n")
            sys.stdout.flush()


class Updater:
    def __init__(self, repack):
        self.r = repack
        self.root = repack.root
        self.updates_dir = repack.p("Updates")
        self._listing = {}
        self._dirs = {}
        self._made = set()

    # -- paths ------------------------------------------------------------------
    @staticmethod
    def assert_patch_path(rel):
        if (not rel or PATCH_PATH_BAD.search(rel) or rel.startswith(("/", "\\"))
                or rel.replace("\\", "/").lower().startswith("server/database/data")):
            raise AionError("Unsafe path in patch manifest: %r" % rel)

    def _dir_listing(self, directory):
        if directory not in self._listing:
            try:
                self._listing[directory] = {n.lower(): n for n in os.listdir(directory)}
            except OSError:
                self._listing[directory] = None
        return self._listing[directory]

    def _resolve(self, cur, part):
        exact = os.path.join(cur, part)
        if os.path.lexists(exact):
            return exact
        listing = self._dir_listing(cur)
        actual = listing.get(part.lower()) if listing else None
        return os.path.join(cur, actual or part)

    def live_path(self, rel):
        """Resolve a patch path the way Windows would (case-insensitively)."""
        parts = [p for p in re.split(r"[\\/]", rel) if p and p != "."]
        if not parts:
            return self.root
        key = "/".join(parts[:-1])
        cur = self._dirs.get(key)
        if cur is None:
            cur = self.root
            for part in parts[:-1]:
                cur = self._resolve(cur, part)
            if os.path.isdir(cur):
                self._dirs[key] = cur
        return self._resolve(cur, parts[-1])

    def ensure_dir(self, directory):
        if directory not in self._made:
            os.makedirs(directory, exist_ok=True)
            self._made.add(directory)

    @staticmethod
    def move_file(src, dst):
        """Rename src to dst; copy and delete only if they're on different drives."""
        try:
            os.replace(src, dst)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            shutil.copy2(src, dst)
            os.unlink(src)

    def makedirs_for(self, path):
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
            p = parent
            while p.startswith(self.root) and p != self.root:
                self._listing.pop(os.path.dirname(p), None)
                p = os.path.dirname(p)

    @staticmethod
    def stage_path(stage, rel):
        return os.path.join(stage, "payload", *[p for p in re.split(r"[\\/]", rel) if p])

    # -- network ------------------------------------------------------------------
    @staticmethod
    def assert_https(url):
        if not re.match(r"^https://[^\s@/]+/\S*$", url or ""):
            raise AionError("Expected a direct HTTPS URL without credentials: %r" % url)
        return url

    def fetch_text(self, url):
        req = urllib.request.Request(self.assert_https(url), headers={"User-Agent": "Aetherfall-Updater"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8-sig")

    def download_verified(self, url, dest, size, sha, progress=None, stop=None):
        if not re.match(r"^[0-9a-fA-F]{64}$", sha or "") or size < 0:
            raise AionError("Invalid update checksum or size.")
        if os.path.isfile(dest) and os.path.getsize(dest) == size and sha256_file(dest) == sha.lower():
            if progress:
                progress.add(size)
            return
        self.assert_https(url)
        partial = dest + ".partial"
        for attempt in range(1, 4):
            counted = 0
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Aetherfall-Updater"})
                with urllib.request.urlopen(req, timeout=30) as resp, open(partial, "wb") as out:
                    length = resp.headers.get("Content-Length")
                    if length is not None and int(length) != size:
                        raise AionError("Downloaded update size differs from its manifest: %s" % os.path.basename(dest))
                    h = hashlib.sha256()
                    while True:
                        if stop is not None and stop.is_set():
                            raise AionError("Download stopped.")
                        block = resp.read(256 * 1024)
                        if not block:
                            break
                        counted += len(block)
                        if counted > size:
                            raise AionError("Update download exceeds its declared size.")
                        h.update(block)
                        out.write(block)
                        if progress:
                            progress.add(len(block), os.path.basename(dest))
                if counted != size:
                    raise OSError("download ended early")
                if h.hexdigest() != sha.lower():
                    raise AionError("Downloaded update checksum mismatch: %s" % os.path.basename(dest))
                os.replace(partial, dest)
                return
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                if progress:
                    progress.add(-counted)
                if attempt == 3:
                    raise AionError("Download failed after 3 attempts (%s): %s" % (os.path.basename(dest), e))
                if stop is not None:
                    if stop.wait(3 * attempt):
                        raise AionError("Download stopped.")
                else:
                    time.sleep(3 * attempt)
            finally:
                if os.path.exists(partial):
                    try:
                        os.unlink(partial)
                    except OSError:
                        pass

    def download_many(self, jobs, progress, workers=DOWNLOAD_WORKERS):
        """download_verified for (url, dest, size, sha) jobs, several at a time."""
        stop = threading.Event()
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(self.download_verified, url, dest, size, sha, progress, stop)
                       for url, dest, size, sha in jobs]
            try:
                for fut in concurrent.futures.as_completed(futures):
                    fut.result()
            except BaseException:
                stop.set()
                for fut in futures:
                    fut.cancel()
                raise

    # -- the update -----------------------------------------------------------------
    def installation_problem(self):
        for rel in REQUIRED_FILES:
            path = self.live_path(rel)
            if not os.path.isfile(path) or os.path.getsize(path) == 0:
                return "The repack is incomplete: missing %s." % rel
        if os.path.exists(self.r.p(".aetherfall-extracting")):
            return "The full base extraction hasn't finished. Open Setup and click RESUME first."
        return None

    def current_version(self):
        return str(json_get_ci(read_json(self.r.p("release.json")), "Version"))

    def update_url(self):
        try:
            url = json_get_ci(read_json(self.r.p("Client", "Mods", "Launcher", "update.json")), "UpdateUrl", "")
        except (OSError, ValueError):
            url = ""
        return url or DEFAULT_UPDATE_URL

    def local_patches(self, current):
        found = []
        for d in (self.root, self.updates_dir):
            for name in (os.listdir(d) if os.path.isdir(d) else []):
                m = re.match(r"^Aetherfall-Patch-(.+)\.(zip|json)$", name, re.I)
                if m:
                    try:
                        if version_key(m.group(1)) > version_key(current):
                            found.append((version_key(m.group(1)), os.path.join(d, name)))
                    except ValueError:
                        continue
        return [p for _, p in sorted(found)]

    def check(self):
        current = self.current_version()
        manifest = json.loads(self.fetch_text(self.update_url()))
        return current, manifest

    def run(self, patch_file=None, repair_list=None, assume_yes=False, before_install=None):
        problem = self.installation_problem()
        if problem:
            raise AionError(problem)
        current = self.current_version()
        remote = None
        url = self.update_url()
        if not patch_file and not url:
            local = self.local_patches(current)
            patch_file = local[-1] if local else None
        if not patch_file:
            remote = json.loads(self.fetch_text(url))
            if not isinstance(remote, dict) or remote.get("schema") != 1 or not remote.get("version"):
                raise AionError("Invalid remote update manifest.")
            rver = str(remote["version"])
            if repair_list is not None:
                if version_key(rver) != version_key(current):
                    raise AionError("Update the repack first, then run verify --repair again.")
            elif version_key(rver) <= version_key(current):
                say("Aion Aetherfall %s is already up to date." % current)
                return False
            else:
                say("Update available: %s -> %s (download up to %s)." % (
                    current, rver, human_bytes(int(remote.get("downloadBytes") or 0))))
                if not assume_yes and not ask_yes_no("Install it now?", default=True):
                    return False
            os.makedirs(self.updates_dir, exist_ok=True)
            chunked = remote.get("patchFormat") == "chunked-v1"
            patch_file = os.path.join(self.updates_dir, "Aetherfall-Patch-%s.%s" % (rver, "json" if chunked else "zip"))
            say("Downloading the patch manifest...")
            prog = Progress("Download manifest", int(remote["patchBytes"]))
            self.download_verified(str(remote["patchUrl"]), patch_file, int(remote["patchBytes"]),
                                   str(remote["patchSha256"]), prog)
            prog.finish()
        if not os.path.exists(patch_file):
            raise AionError("Patch file not found: %s" % patch_file)
        if before_install:
            before_install()

        stage = self.r.p("Control", ".update-stage-" + os.urandom(4).hex())
        backup = self.r.p("Control", "UpdateBackups", "backup-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
        try:
            chunked = patch_file.lower().endswith(".json")
            if chunked:
                manifest_path = patch_file
            else:
                say("Extracting the patch archive...")
                with zipfile.ZipFile(patch_file) as z:
                    z.extractall(stage)
                manifest_path = os.path.join(stage, "patch-manifest.json")
            if not os.path.exists(manifest_path):
                raise AionError("The patch archive is missing patch-manifest.json.")
            say("Reading the patch manifest...")
            patch = read_json(manifest_path)
            if ((chunked and (patch.get("schema") != 2 or patch.get("format") != "chunked-v1"))
                    or (not chunked and patch.get("schema") != 1) or not patch.get("version")):
                raise AionError("Unsupported patch manifest schema.")
            target = str(patch["version"])
            if remote and target != str(remote["version"]):
                raise AionError("Update channel and patch versions differ.")
            if version_key(target) < version_key(current):
                raise AionError("Refusing to downgrade Aion Aetherfall from %s to %s." % (current, target))
            if repair_list is not None:
                if target != current:
                    raise AionError("Update the repack first, then run verify --repair again.")
                wanted = {p.lower() for p in repair_list}
                patch["files"] = [f for f in patch["files"] if str(f["path"]).lower() in wanted]
                patch["removed"] = []
            elif target == current:
                say("Aion Aetherfall %s is already installed." % current)
                return False
            for rem in patch.get("removed") or []:
                self.assert_patch_path(str(rem["path"]))
            if chunked:
                self.stage_chunked(patch, stage, os.path.dirname(patch_file))
            files = [f for f in patch["files"] if not f.get("_unchanged")]
            self.verify_staged(files, stage)
            written, kept = self.install(patch, files, stage, backup)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        if kept:
            say("Kept your settings: " + ", ".join(kept))
        if repair_list is not None:
            say(green("Repaired %d files." % len(written)))
        else:
            say(green("Updated Aion Aetherfall from %s to %s (%d files updated, %d settings kept)." % (
                current, target, len(written), len(kept))))
            say(dim("Replaced files were backed up to %s" % os.path.relpath(backup, self.root)))
        return True

    def stage_chunked(self, patch, stage, manifest_dir):
        asset_map = {}
        for a in patch.get("assets") or []:
            name = str(a.get("file", ""))
            if (not re.match(r"^Aetherfall-Chunk-[0-9a-f]{64}\.zip$", name) or name in asset_map
                    or not 0 < int(a.get("bytes", 0)) < 2147483648 or not re.match(r"^[0-9a-f]{64}$", str(a.get("sha256", "")))):
                raise AionError("Invalid chunk asset in update manifest.")
            asset_map[name] = a
        cache = os.path.join(self.updates_dir, "Chunks")
        os.makedirs(cache, exist_ok=True)
        seen, needed, plans = set(), {}, []
        reused = 0
        files = patch["files"]
        lives = []
        for f in files:
            rel = str(f["path"])
            self.assert_patch_path(rel)
            if rel.lower() in seen:
                raise AionError("Duplicate update path: %s" % rel)
            seen.add(rel.lower())
            total = 0
            for part in f["parts"]:
                if (not 0 < int(part["bytes"]) <= 33554432 or not re.match(r"^[0-9a-f]{64}$", str(part["sha256"]))
                        or str(part["asset"]) not in asset_map):
                    raise AionError("Invalid file chunk: %s" % rel)
                total += int(part["bytes"])
            if total != int(f["bytes"]) or not re.match(r"^[0-9a-f]{64}$", str(f["sha256"])):
                raise AionError("Invalid chunked file: %s" % rel)
            live = self.live_path(rel)
            lives.append(live if os.path.isfile(live) else None)

        def inspect(item):
            """(file matches, [part already on disk?]) for one installed file."""
            f, live = item
            if live is None:
                return False, [False] * len(f["parts"])
            if os.path.getsize(live) == int(f["bytes"]) and sha256_file(live) == f["sha256"]:
                return True, None
            local = []
            with open(live, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                offset = 0
                for part in f["parts"]:
                    n = int(part["bytes"])
                    ok = False
                    if size >= offset + n:
                        fh.seek(offset)
                        ok = sha256_bytes(fh.read(n)) == part["sha256"]
                    local.append(ok)
                    offset += n
            return False, local

        prog = Progress("Checking installed files", len(files), unit="files")
        existing = [(f, live) for f, live in zip(files, lives) if live is not None]
        results = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2)) as pool:
            for (f, _), result in zip(existing, pool.map(inspect, existing)):
                results[id(f)] = result
                prog.add(1)
        for f, live in zip(files, lives):
            matches, local = results[id(f)] if live is not None else inspect((f, None))
            if live is None:
                prog.add(1)
            if matches:
                f["_unchanged"] = True
                reused += 1
                continue
            for ok, part in zip(local, f["parts"]):
                if not ok:
                    needed[str(part["asset"])] = asset_map[str(part["asset"])]
            plans.append((f, local))
        prog.finish()

        ready, pending, network = {}, [], 0
        for asset in sorted(needed.values(), key=lambda a: a["file"]):
            offline = os.path.join(manifest_dir, asset["file"])
            cached = os.path.join(cache, asset["file"])
            for candidate in (offline, cached):
                if (os.path.isfile(candidate) and os.path.getsize(candidate) == int(asset["bytes"])
                        and sha256_file(candidate) == asset["sha256"]):
                    ready[asset["file"]] = candidate
                    break
            else:
                pending.append(asset)
                network += int(asset["bytes"])
        assemble_bytes = sum(int(f["bytes"]) for f, _ in plans)
        # downloads + the staged new files. Replaced and removed files are moved into the
        # backup folder and the staged files are moved into place, so neither needs more room.
        need = network + assemble_bytes
        free = shutil.disk_usage(self.root).free
        say("Update plan: %d packages / %s to download; %d files already up to date." % (
            len(pending), human_bytes(network), reused))
        if free < need:
            warn("The update may need about %s of free space; %s is free." % (human_bytes(need), human_bytes(free)))
            if not ask_yes_no("Continue anyway?"):
                raise AionError("Stopped before changing anything. Free up space and run the update again "
                                "(downloaded parts are kept).")

        if pending:
            prog = Progress("Downloading", network)
            self.download_many([(str(a["url"]), os.path.join(cache, a["file"]), int(a["bytes"]), a["sha256"])
                                for a in pending], prog)
            for asset in pending:
                ready[asset["file"]] = os.path.join(cache, asset["file"])
            prog.finish()

        prog = Progress("Assembling", assemble_bytes)
        stop = threading.Event()

        def assemble(batch):
            """Write a run of planned files into the staging folder (one worker's share)."""
            archives, order = {}, []
            try:
                for f, local in batch:
                    if stop.is_set():
                        return
                    rel = str(f["path"])
                    live = self.live_path(rel)
                    dest = self.stage_path(stage, rel)
                    self.ensure_dir(os.path.dirname(dest))
                    src = open(live, "rb") if any(local) else None
                    whole = hashlib.sha256() if len(f["parts"]) > 1 else None
                    try:
                        with open(dest, "wb") as out:
                            offset = 0
                            for i, part in enumerate(f["parts"]):
                                n = int(part["bytes"])
                                if local[i]:
                                    if not src:
                                        raise AionError("Installed file changed during update: %s" % rel)
                                    src.seek(offset)
                                    data = src.read(n)
                                else:
                                    asset = str(part["asset"])
                                    if asset not in archives:
                                        if len(order) >= 16:
                                            archives.pop(order.pop(0)).close()
                                        archives[asset] = zipfile.ZipFile(ready[asset])
                                        order.append(asset)
                                    try:
                                        data = archives[asset].read(part["sha256"])
                                    except KeyError:
                                        raise AionError("Missing update chunk: %s" % rel)
                                if len(data) != n or sha256_bytes(data) != part["sha256"]:
                                    raise AionError("Update chunk checksum mismatch: %s" % rel)
                                if whole:
                                    whole.update(data)
                                out.write(data)
                                offset += n
                                prog.add(n)
                    finally:
                        if src:
                            src.close()
                    # The bytes were checked while they were written, so verify_staged needn't read them again.
                    if whole:
                        digest = whole.hexdigest()
                    else:
                        digest = str(f["parts"][0]["sha256"]) if f["parts"] else hashlib.sha256(b"").hexdigest()
                    if digest != str(f["sha256"]).lower():
                        raise AionError("Staged file checksum mismatch in patch: %s" % rel)
                    f["_verified"] = True
            finally:
                for z in archives.values():
                    z.close()

        # Most of an update is small files, where creating each file is the slow part,
        # so a few workers write them at once.
        batches = [plans[i:i + 512] for i in range(0, len(plans), 512)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as pool:
            futures = [pool.submit(assemble, b) for b in batches]
            try:
                for fut in concurrent.futures.as_completed(futures):
                    fut.result()
            except BaseException:
                stop.set()
                for fut in futures:
                    fut.cancel()
                raise
        prog.finish()

    def verify_staged(self, files, stage):
        files = [f for f in files if not f.get("_verified")]
        total = sum(int(f["bytes"]) for f in files)
        prog = Progress("Verifying", total)
        for f in files:
            rel = str(f["path"])
            self.assert_patch_path(rel)
            staged = self.stage_path(stage, rel)
            if (not os.path.isfile(staged) or os.path.getsize(staged) != int(f["bytes"])
                    or sha256_file(staged, lambda n: prog.add(n)) != str(f["sha256"]).lower()):
                raise AionError("Staged file checksum mismatch in patch: %s" % rel)
        prog.finish()

    @staticmethod
    def merge_properties(current, incoming):
        """Merge-Properties: keep the player's lines, append keys only the update has."""
        with open(current, "rb") as f:
            raw = f.read()
        bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw.decode("utf-8-sig", "replace")
        pattern = re.compile(r"^\s*([^#!\s][^=]*?)\s*=")
        keys = set()
        for line in re.split(r"\r?\n", text):
            m = pattern.match(line)
            if m:
                keys.add(m.group(1))
        added = []
        with open(incoming, "rb") as f:
            for line in re.split(r"\r?\n", f.read().decode("utf-8-sig", "replace")):
                m = pattern.match(line)
                if m and m.group(1) not in keys:
                    added.append(line.strip())
                    keys.add(m.group(1))
        if not added:
            return False
        nl = "\r\n" if "\r\n" in text else "\n"
        if text and not text.endswith("\n"):
            text += nl
        text += nl + "# Added by the Aetherfall update; your existing values are kept." + nl + nl.join(added) + nl
        write_text_atomic(current, text, bom=bom)
        return True

    def install(self, patch, files, stage, backup):
        preserve = {str(r["path"]).lower(): str(r["mode"]) for r in (patch.get("preserve") or [])}
        shipped = {}
        if preserve:
            try:
                for e in read_json(self.r.p("FILES.json")).get("files", []):
                    shipped[str(e["path"]).lower()] = str(e["sha256"]).lower()
            except (OSError, ValueError):
                pass
        kept, written, removed = [], [], []
        order = sorted(files, key=lambda f: 2 if str(f["path"]).lower() == "release.json"
                       else (1 if str(f["path"]).lower() == "files.json" else 0))
        os.makedirs(backup, exist_ok=True)

        def backup_path(rel):
            bk = os.path.join(backup, *re.split(r"[\\/]", rel))
            self.ensure_dir(os.path.dirname(bk))
            return bk

        # Files are moved, not copied: the replaced file into the backup folder, then the
        # checked new file from the staging folder into place. Same safety, a fraction of the work.
        total = sum(int(f["bytes"]) for f in order)
        prog = Progress("Installing", total)
        try:
            for f in order:
                rel = str(f["path"])
                dest = self.live_path(rel)
                mode = preserve.get(rel.lower())
                want = str(f["sha256"]).lower()
                if mode and os.path.isfile(dest):
                    live = sha256_file(dest)
                    if live != want and live != shipped.get(rel.lower()):
                        if mode == "properties":
                            written.append((rel, True))
                            shutil.copy2(dest, backup_path(rel))
                            self.merge_properties(dest, self.stage_path(stage, rel))
                        kept.append(rel)
                        prog.add(int(f["bytes"]))
                        continue
                staged = self.stage_path(stage, rel)
                existed = os.path.isfile(dest)
                written.append((rel, existed))
                if existed:
                    try:
                        os.chmod(staged, os.stat(dest).st_mode & 0o7777)
                    except OSError:
                        pass
                    self.move_file(dest, backup_path(rel))
                else:
                    self.makedirs_for(dest)
                self.move_file(staged, dest)
                prog.add(int(f["bytes"]))
            prog.finish()
            rems = patch.get("removed") or []
            if rems:
                prog = Progress("Removing old files", len(rems), unit="files")
                for rem in rems:
                    rel = str(rem["path"])
                    dest = self.live_path(rel)
                    if os.path.isfile(dest):
                        removed.append(rel)
                        self.move_file(dest, backup_path(rel))
                    prog.add(1)
                prog.finish()
        except BaseException:
            say("")
            warn("The update failed; restoring the previous files...")
            for rel in reversed(removed):
                dest = self.live_path(rel)
                bk = os.path.join(backup, *re.split(r"[\\/]", rel))
                try:
                    if os.path.isfile(bk):
                        self.makedirs_for(dest)
                        self.move_file(bk, dest)
                except OSError as e:
                    warn("Couldn't restore %s: %s" % (rel, e))
            for rel, existed in reversed(written):
                dest = self.live_path(rel)
                bk = os.path.join(backup, *re.split(r"[\\/]", rel))
                try:
                    if os.path.isfile(bk):
                        self.makedirs_for(dest)
                        self.move_file(bk, dest)
                    elif not existed and os.path.isfile(dest):
                        os.unlink(dest)
                except OSError as e:
                    warn("Couldn't restore %s: %s" % (rel, e))
            raise
        written = [rel for rel, _ in written]
        return written, kept


# --------------------------------------------------------------------------
# Optional HD world textures (port of Control/HDTextures.ps1)
# --------------------------------------------------------------------------

HD_FILE_RE = re.compile(r"^Levels/[A-Za-z0-9_]+/[A-Za-z0-9_]+\.pak$")
HD_SHARED_RE = re.compile(r"^Mods/GraphicsOverhaul/packages/[a-f0-9]{16}/Levels/[A-Za-z0-9_]+/[A-Za-z0-9_]+\.pak$")
DOTNET_EPOCH_TICKS = 621355968000000000


def dotnet_ticks(st):
    """A file's LastWriteTimeUtc.Ticks, as the Windows tools record it."""
    return st.st_mtime_ns // 100 + DOTNET_EPOCH_TICKS


class HDTextures:
    def __init__(self, repack, win_client=None):
        self.r = repack
        self.client = repack.p("Client")
        self.win_client = win_client
        self.mod = os.path.join(self.client, "Mods", "HDTextures")
        self.contract_path = os.path.join(self.mod, "component.json")
        self.state_path = os.path.join(self.mod, "installed.json")
        self._resolver = Updater(repack)

    # -- helpers ---------------------------------------------------------------
    def available(self):
        return os.path.isfile(self.contract_path)

    def within(self, root, rel):
        rel = str(rel)
        parts = re.split(r"[\\/]", rel)
        if os.path.isabs(rel) or re.match(r"^[A-Za-z]:", rel) or ".." in parts:
            raise AionError("Invalid HD texture path.")
        root = os.path.realpath(root)
        full = os.path.normpath(os.path.join(root, *[p for p in parts if p]))
        if not full.startswith(root.rstrip(os.sep) + os.sep):
            raise AionError("HD texture path escapes its folder.")
        if not os.path.lexists(full) and full.startswith(self.r.root + os.sep):
            full = self._resolver.live_path(os.path.relpath(full, self.r.root))
        return full

    def assert_closed(self):
        if find_aion_clients():
            raise AionError("Close Aion normally before changing textures.")

    def state(self):
        try:
            return read_json(self.state_path)
        except (OSError, ValueError):
            return None

    def latest(self):
        c = read_json(self.contract_path)
        if c.get("schema") != 1 or c.get("id") != "aetherfall-world-hd" or len(c.get("files") or []) < 1:
            raise AionError("Unsupported HD texture component.")
        return c

    def compatible(self, latest, version):
        if version == latest.get("assetVersion"):
            return latest
        rec = [r for r in latest.get("compatibleComponents") or [] if r.get("assetVersion") == version]
        if (len(rec) != 1 or not re.match(r"^compatibility/[0-9.]+\.json$", str(rec[0].get("path")))
                or not re.match(r"^[a-f0-9]{64}$", str(rec[0].get("sha256")))):
            raise AionError("This HD selection requires its matching texture pack.")
        path = self.within(self.mod, rec[0]["path"])
        if sha256_file(path) != rec[0]["sha256"]:
            raise AionError("HD compatibility metadata checksum failed. No textures changed.")
        prev = read_json(path)
        if (prev.get("schema") != 1 or prev.get("id") != latest["id"] or prev.get("assetVersion") != version
                or len(prev.get("files") or []) != len(latest["files"])
                or prev.get("graphicsPackageId") != latest.get("graphicsPackageId")
                or prev.get("graphicsManifest") != latest.get("graphicsManifest")
                or len(prev.get("shared") or []) != len(latest.get("shared") or [])):
            raise AionError("Invalid HD compatibility metadata.")
        for e in latest["files"]:
            old = [o for o in prev["files"] if o.get("path") == e["path"]]
            if (len(old) != 1 or old[0].get("standardSha256") != e["standardSha256"]
                    or int(old[0].get("standardBytes")) != int(e["standardBytes"])):
                raise AionError("HD compatibility requires the same standard recovery archives.")
        for e in latest.get("shared") or []:
            old = [o for o in prev["shared"] if o.get("path") == e["path"]]
            if (len(old) != 1 or old[0].get("packagePath") != e["packagePath"]
                    or old[0]["standardEntry"].get("original") != e["standardEntry"].get("original")
                    or old[0]["standardEntry"].get("staged") != e["standardEntry"].get("staged")):
                raise AionError("HD compatibility requires the same shared graphics recovery data.")
        return prev

    @staticmethod
    def stamp(path):
        st = os.stat(path)
        return {"bytes": st.st_size, "ticks": dotnet_ticks(st)}

    @staticmethod
    def write_json(path, value):
        write_bytes_atomic(path, json.dumps(value, indent=2, ensure_ascii=False).encode("utf-8"))

    def find_zip(self, contract=None):
        """The saved ZIP, or the pack's file name in Downloads or the repack folder."""
        contract = contract or self.latest()
        name = contract.get("archiveFile") or ""
        state = self.state() or {}
        candidates = [str(state.get("archivePath") or "")]
        if name:
            for d in (os.path.expanduser("~/Downloads"), self.r.root, os.path.dirname(self.r.root),
                      os.path.join(os.path.expanduser("~"), "Downloads")):
                candidates.append(os.path.join(d, name))
        for c in candidates:
            if c and os.path.isfile(c):
                return c
        return ""

    # -- the manager -------------------------------------------------------------
    def run(self, action, archive=None, quiet=False):
        """action: enable | disable | ensure | verify. Mirrors HDTextures.ps1."""
        def out(msg):
            if not quiet:
                say(msg)
        if not (os.path.isfile(self.r.p("REPACK.json")) and os.path.exists(os.path.join(self.client, "bin64", "aion.bin"))):
            raise AionError("The Client folder of this repack is incomplete (bin64/aion.bin is missing).")
        latest = self.latest()
        state = self.state()
        enabled = bool(state and state.get("enabled"))
        source_contract = self.compatible(latest, str(state.get("assetVersion"))) if enabled else latest
        contract = source_contract
        source_owned = {}
        archive_stamp = None
        if action == "enable":
            if not archive:
                raise AionError("Give the downloaded HD ZIP: %s hd-textures on <zip>" % nice_path(SCRIPT_PATH))
            archive = os.path.realpath(os.path.expanduser(archive))
            if not os.path.isfile(archive):
                raise AionError("%s doesn't exist." % archive)
            say("Checking the downloaded HD pack...")
            archive_stamp = self.stamp(archive)
            prog = Progress("Checking", archive_stamp["bytes"])
            archive_hash = sha256_file(archive, prog.add)
            prog.finish()
            if self.stamp(archive) != archive_stamp:
                raise AionError("The selected HD ZIP changed during verification. Retry with the complete matching pack.")
            contract = None
            if archive_stamp["bytes"] == int(latest["archiveBytes"]) and archive_hash == latest["archiveSha256"]:
                contract = latest
            else:
                for cand in latest.get("compatibleComponents") or []:
                    prev = self.compatible(latest, str(cand.get("assetVersion")))
                    if archive_stamp["bytes"] == int(prev["archiveBytes"]) and archive_hash == prev["archiveSha256"]:
                        contract = prev
                        break
            if not contract:
                raise AionError("The HD ZIP checksum does not match any supported pack. Download the complete "
                                "%s again." % (latest.get("archiveFile") or "pack"))
            if enabled:
                source_owned = {e["path"]: e for e in source_contract["files"]}
        if contract.get("schema") != 1 or contract.get("id") != "aetherfall-world-hd" or len(contract.get("files") or []) < 1:
            raise AionError("Unsupported HD texture component.")
        core = json_get_ci(read_json(self.r.p("release.json")), "Version", "0")
        if version_key(core) < version_key(contract["minimumCoreVersion"]):
            raise AionError("Update the repack before installing these HD textures (needs %s or newer)."
                            % contract["minimumCoreVersion"])
        owned = {}
        for e in contract["files"]:
            if not HD_FILE_RE.match(str(e.get("path"))) or e["path"] in owned:
                raise AionError("Invalid or duplicate texture archive.")
            owned[e["path"]] = e
        for s in contract.get("shared") or []:
            if s.get("path") not in owned or not HD_SHARED_RE.match(str(s.get("packagePath"))):
                raise AionError("Invalid shared graphics archive.")
        if action in ("ensure", "verify") and not enabled:
            out("Standard world textures are active.")
            return
        if action == "disable" and not enabled:
            out("Standard textures are already active.")
            return
        if action in ("enable", "disable"):
            self.assert_closed()
        stamps = dict((state or {}).get("stamps") or {})
        actual = {}
        files_total = sum(int(e["hdBytes"]) for e in contract["files"]) + \
            sum(int(owned[s["path"]]["hdBytes"]) for s in contract.get("shared") or [])
        check = Progress("Checking textures", files_total) if action != "ensure" and not quiet else None

        def verify_current(rel, entry, allow_standard, fast):
            path = self.within(self.client, rel)
            if not os.path.isfile(path):
                raise AionError("Texture archive is missing: %s. No textures were changed." % rel)
            st, saved = self.stamp(path), stamps.get(rel)
            if fast and saved and int(saved.get("bytes", -1)) == st["bytes"] and int(saved.get("ticks", -1)) == st["ticks"]:
                h = entry["hdSha256"]
            else:
                h = sha256_file(path, check.add if check else None)
            src = source_owned.get(entry["path"])
            if (h != entry["hdSha256"] and (not src or h != src["hdSha256"])
                    and (not allow_standard or h != entry["standardSha256"])):
                raise AionError("Texture archive differs from this pack: %s. No textures were changed." % rel)
            actual[rel] = h

        for e in contract["files"]:
            verify_current(e["path"], e, action == "enable", action == "ensure")
        for s in contract.get("shared") or []:
            verify_current(s["packagePath"], owned[s["path"]], action == "enable", action == "ensure")
        if check:
            check.finish()
        graphics_path = self.within(self.client, contract["graphicsManifest"])
        graphics = read_json(graphics_path)
        if graphics.get("packageId") != contract.get("graphicsPackageId"):
            raise AionError("The graphics package does not match this HD pack.")
        for s in contract.get("shared") or []:
            m = [f for f in graphics.get("files") or [] if f.get("path") == s["path"]]
            src = source_owned.get(s["path"])
            o = owned[s["path"]]
            if (len(m) != 1 or m[0].get("original") != s["standardEntry"].get("original")
                    or (m[0].get("staged") not in (o["standardSha256"], o["hdSha256"])
                        and (not src or m[0].get("staged") != src["hdSha256"]))):
                raise AionError("Shared graphics data changed. Install a compatible HD pack before proceeding.")
        if action == "verify":
            out("HD texture archives and shared graphics data verified.")
            return
        target_hd = action != "disable"
        repair = False
        for i, f in enumerate(graphics.get("files") or []):
            s = [x for x in contract.get("shared") or [] if x["path"] == f.get("path")]
            if s:
                expected = s[0]["hdEntry"] if target_hd else s[0]["standardEntry"]
                if f.get("staged") != expected.get("staged"):
                    graphics["files"][i] = expected
                    repair = True
        graphics["clientRoot"] = self.win_client or graphics.get("clientRoot") or self.client
        if action == "ensure" and not repair:
            out("HD texture selection verified.")
            return
        if repair:
            self.assert_closed()
        cache = (state or {}).get("cacheRoot") or os.path.join(self.mod, "standard-cache", contract["assetVersion"])
        if re.match(r"^[A-Za-z]:[\\/]", str(cache)):
            raise AionError("The standard texture recovery copy is recorded at a Windows path (%s). "
                            "Switch HD textures off in the Windows Hub first." % cache)
        if not os.path.isabs(cache):
            cache = self.within(self.client, cache)
        tx_base = os.path.join(self.mod, ".transactions")
        tx = os.path.join(tx_base, uuid.uuid4().hex)
        os.makedirs(tx)
        changed = []
        keep_recovery = False
        docs = {}
        info_path = os.path.join(self.mod, "mod.json")
        for p in (graphics_path, self.state_path, info_path):
            try:
                with open(p, "rb") as f:
                    docs[p] = f.read()
            except OSError:
                docs[p] = None

        def copy_verified(src, dest, want):
            tmp = dest + ".hd-new"
            try:
                shutil.copyfile(src, tmp)
                if sha256_file(tmp) != want:
                    raise AionError("Texture copy verification failed.")
                os.replace(tmp, dest)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)

        def replace_archive(rel, source, desired, asset):
            target = self.within(self.client, rel)
            if actual[rel] == desired:
                return
            restore = self.within(cache, asset)
            if actual[rel] != owned[asset]["standardSha256"]:
                restore = self.within(tx, "before/" + rel)
                os.makedirs(os.path.dirname(restore), exist_ok=True)
                shutil.copyfile(target, restore)
                if sha256_file(restore) != actual[rel]:
                    raise AionError("Rollback snapshot failed.")
            changed.append((target, restore, actual[rel]))
            copy_verified(source, target, desired)
            actual[rel] = desired

        try:
            if action == "enable":
                if self.stamp(archive) != archive_stamp:
                    raise AionError("The selected HD ZIP changed after verification. Retry with the complete matching pack.")
                reserve = int(contract["hdBytes"]) * 2 + int(contract["standardBytes"]) + 536870912
                if shutil.disk_usage(self.client).free < reserve:
                    raise AionError("Free at least %d GiB on the game drive before installing HD textures."
                                    % -(-reserve // (1 << 30)))
                with zipfile.ZipFile(archive) as z:
                    try:
                        meta = json.loads(z.read("hd-pack-manifest.json").decode("utf-8-sig"))
                    except KeyError:
                        raise AionError("This is not an Aetherfall HD texture pack.")
                    if meta.get("assetVersion") != contract["assetVersion"] or meta.get("id") != contract["id"]:
                        raise AionError("HD pack version mismatch.")
                    prog = Progress("Preparing HD textures", len(contract["files"]), unit="files")
                    for e in contract["files"]:
                        try:
                            member = z.getinfo("payload/" + e["path"])
                        except KeyError:
                            member = None
                        if not member or member.file_size != int(e["hdBytes"]):
                            raise AionError("HD ZIP is missing a required texture archive.")
                        dest = self.within(tx, "payload/" + e["path"])
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        with z.open(member) as src, open(dest, "wb") as dst:
                            shutil.copyfileobj(src, dst, 1 << 20)
                        if sha256_file(dest) != e["hdSha256"]:
                            raise AionError("HD texture checksum failed.")
                        prog.add(1)
                    prog.finish()
                for e in contract["files"]:
                    baseline = self.within(cache, e["path"])
                    if not os.path.exists(baseline):
                        if actual[e["path"]] != e["standardSha256"]:
                            raise AionError("Standard texture recovery is unavailable for this existing HD installation.")
                        os.makedirs(os.path.dirname(baseline), exist_ok=True)
                        shutil.copyfile(self.within(self.client, e["path"]), baseline)
                    if sha256_file(baseline) != e["standardSha256"]:
                        raise AionError("Standard texture cache checksum failed.")
            if action == "disable":
                for e in contract["files"]:
                    if sha256_file(self.within(cache, e["path"])) != e["standardSha256"]:
                        raise AionError("Standard texture recovery checksum failed. No textures changed.")
            if action in ("enable", "disable"):
                prog = Progress("Installing HD textures" if target_hd else "Restoring standard textures",
                                len(contract["files"]), unit="files")
                for e in contract["files"]:
                    src = self.within(tx, "payload/" + e["path"]) if target_hd else self.within(cache, e["path"])
                    want = e["hdSha256"] if target_hd else e["standardSha256"]
                    replace_archive(e["path"], src, want, e["path"])
                    prog.add(1)
                prog.finish()
                for s in contract.get("shared") or []:
                    e = owned[s["path"]]
                    want = e["hdSha256"] if target_hd else e["standardSha256"]
                    replace_archive(s["packagePath"], self.within(self.client, e["path"]), want, e["path"])
            if repair:
                self.write_json(graphics_path, graphics)
            saved = {rel: self.stamp(self.within(self.client, rel)) for rel in actual}
            client_root = os.path.realpath(self.client)
            cache_value = cache[len(client_root) + 1:] if cache.startswith(client_root + os.sep) else cache
            if action == "enable":
                archive_value = archive
            else:
                archive_value = str((state or {}).get("archivePath") or "")
            self.write_json(self.state_path, {"schema": 1, "assetVersion": contract["assetVersion"], "enabled": target_hd,
                                              "cacheRoot": cache_value, "stamps": saved, "archivePath": archive_value})
            if target_hd:
                self.write_json(info_path, {"Title": "HD world textures",
                                            "Description": "Optional 2x world textures. Switch them in Aetherfall Hub under Mods & tools.",
                                            "Listed": True, "Files": []})
            elif os.path.exists(info_path):
                os.unlink(info_path)
        except BaseException as failure:
            try:
                for target, source, want in reversed(changed):
                    shutil.copyfile(source, target)
                    if sha256_file(target) != want:
                        raise AionError("Texture rollback checksum failed.")
                for p, data in docs.items():
                    if data is not None:
                        write_bytes_atomic(p, data)
                    elif os.path.exists(p):
                        os.unlink(p)
            except BaseException as e:
                keep_recovery = True
                raise AionError("Texture rollback needs recovery. Keep this folder and report the error: %s. %s"
                                % (tx, e))
            raise failure
        finally:
            if not keep_recovery and tx.startswith(tx_base + os.sep) and os.path.isdir(tx):
                shutil.rmtree(tx, ignore_errors=True)
        out(green("HD world textures enabled.") if target_hd else green("Standard world textures restored."))


# --------------------------------------------------------------------------
# "Glamour skin" (Mods/RealisticSkin) on/off, using the originals the updater
# backed up. The repack has no switch for it; this restores the files it replaced.
# --------------------------------------------------------------------------

class GlamourSkin:
    def __init__(self, repack):
        self.r = repack
        self.mod = repack.p("Client", "Mods", "RealisticSkin")
        self.stash = os.path.join(self.mod, "glamour-files")
        self.state_path = os.path.join(self.mod, "linux-state.json")
        self._resolver = Updater(repack)

    def entries(self, record=None):
        """[(rel, glamour_sha256, bytes)] from Client/Mods/InstalledMods.json (or another copy of it)."""
        try:
            features = read_json(record or self.r.p("Client", "Mods", "InstalledMods.json")).get("features") or {}
        except (OSError, ValueError, AttributeError):
            features = {}
        out = []
        for e in features.get("RealisticSkin") or []:
            path = str(e.get("path") or "")
            parts = re.split(r"[\\/]", path)
            if not path or os.path.isabs(path) or ".." in parts or not re.match(r"^[a-f0-9]{64}$", str(e.get("installedSha256"))):
                raise AionError("Unexpected entry in the Glamour skin record: %r" % path)
            out.append(("Client/" + "/".join(p for p in parts if p), e["installedSha256"], int(e.get("bytes") or 0)))
        return out

    def state(self):
        try:
            return read_json(self.state_path)
        except (OSError, ValueError):
            return {}

    def live(self, rel):
        return self._resolver.live_path(rel)

    def stash_path(self, rel):
        return os.path.join(self.stash, *rel.split("/"))

    @staticmethod
    def _find_ci(base, rel):
        cur = base
        for part in rel.split("/"):
            exact = os.path.join(cur, part)
            if os.path.lexists(exact):
                cur = exact
                continue
            try:
                names = {n.lower(): n for n in os.listdir(cur)}
            except OSError:
                return None
            if part.lower() not in names:
                return None
            cur = os.path.join(cur, names[part.lower()])
        return cur

    def backups(self):
        """Update backup folders, newest first, with the file list of the version they replaced."""
        out = []
        for d in sorted(glob.glob(self.r.p("Control", "UpdateBackups", "backup-*")), reverse=True):
            listed = None
            try:
                listed = {str(e["path"]).lower(): str(e["sha256"]).lower()
                          for e in read_json(os.path.join(d, "FILES.json")).get("files", [])}
            except (OSError, ValueError, KeyError, TypeError):
                pass
            out.append((d, listed))
        return out

    def glamour_versions(self, backups):
        """rel (lower case) -> every Glamour skin hash recorded by this or an earlier repack version.
        Updates replace the Glamour textures too (0.98.15 changed 33 of them), and the update backups
        then hold the older Glamour versions, which must never be taken for the originals."""
        seen = {}
        records = [self.r.p("Client", "Mods", "InstalledMods.json")]
        records += [f for f in (self._find_ci(d, "Client/Mods/InstalledMods.json") for d, _ in backups) if f]
        for record in records:
            try:
                for rel, h, _ in self.entries(record):
                    seen.setdefault(rel.lower(), set()).add(h)
            except AionError:
                continue
        return seen

    def originals(self, entries):
        """rel -> ('file', path, sha256) | ('absent', None, None) | None (unknown)."""
        known = (self.state().get("files") or {})
        backups = self.backups()
        glamour_hashes = self.glamour_versions(backups)
        found = {}
        for rel, glamour, _ in entries:
            want = (known.get(rel) or {}).get("original")
            result = None
            for d, listed in backups:
                cand = self._find_ci(d, rel)
                if not cand or not os.path.isfile(cand):
                    continue
                h = sha256_file(cand)
                if h == glamour or (not want and h in glamour_hashes.get(rel.lower(), ())):
                    continue
                if (want and h == want) or (not want and listed and listed.get(rel.lower()) == h):
                    result = ("file", cand, h)
                    break
            if result is None:
                if want == "absent":
                    result = ("absent", None, None)
                elif not want and backups and backups[-1][1] is not None and rel.lower() not in backups[-1][1]:
                    # Not part of the version before the first update: the mod added it.
                    result = ("absent", None, None)
            found[rel] = result
        return found

    def status(self):
        entries = self.entries()
        if not entries:
            return None
        counts = {"glamour": 0, "other": 0, "missing": 0}
        for rel, glamour, _ in entries:
            p = self.live(rel)
            if not os.path.isfile(p):
                counts["missing"] += 1
            elif sha256_file(p) == glamour:
                counts["glamour"] += 1
            else:
                counts["other"] += 1
        return counts, len(entries)

    def off(self):
        if find_aion_clients():
            raise AionError("Close Aion before changing character textures.")
        entries = self.entries()
        if not entries:
            raise AionError("This repack has no Glamour skin record (Client/Mods/InstalledMods.json).")
        say("Checking %d Glamour skin files..." % len(entries))
        current = {}
        for rel, glamour, _ in entries:
            p = self.live(rel)
            current[rel] = sha256_file(p) if os.path.isfile(p) else None
        todo = [(rel, g, b) for rel, g, b in entries if current[rel] == g]
        if not todo:
            say("The Glamour skin is already off.")
            return
        say("Looking for the original files in Control/UpdateBackups...")
        orig = self.originals(todo)
        missing = [rel for rel, _, _ in todo if orig.get(rel) is None]
        if missing:
            raise AionError("No original copy of %d file(s) was found in Control/UpdateBackups (for example %s). "
                            "Nothing was changed." % (len(missing), missing[0]))
        need = sum(int(os.path.getsize(o[1])) for o in orig.values() if o and o[0] == "file")
        if shutil.disk_usage(self.r.p("Client")).free < need + (512 << 20):
            raise AionError("Free at least %s on the game drive first." % human_bytes(need + (512 << 20)))
        done = []   # (dest, stashed copy)
        prog = Progress("Restoring original textures", len(todo), unit="files")
        try:
            for rel, glamour, _ in todo:
                dest, kept = self.live(rel), self.stash_path(rel)
                os.makedirs(os.path.dirname(kept), exist_ok=True)
                os.replace(dest, kept)
                done.append((dest, kept))
                kind, src, h = orig[rel]
                if kind == "file":
                    tmp = dest + ".orig-new"
                    try:
                        shutil.copyfile(src, tmp)
                        if sha256_file(tmp) != h:
                            raise AionError("Copy verification failed for %s." % rel)
                        os.replace(tmp, dest)
                    finally:
                        if os.path.exists(tmp):
                            os.unlink(tmp)
                prog.add(1)
            prog.finish()
        except BaseException:
            say("")
            warn("Putting the Glamour skin files back...")
            for dest, kept in reversed(done):
                if os.path.exists(dest):
                    os.unlink(dest)
                os.replace(kept, dest)
            raise
        files = dict(self.state().get("files") or {})
        for rel, glamour, _ in todo:
            kind, _, h = orig[rel]
            files[rel] = {"glamour": glamour, "original": h if kind == "file" else "absent"}
        write_bytes_atomic(self.state_path, json.dumps({"schema": 1, "enabled": False, "files": files},
                                                        indent=2).encode("utf-8"))
        say(green("Glamour skin is off: %d character texture files are back to the originals." % len(todo)))

    def on(self):
        if find_aion_clients():
            raise AionError("Close Aion before changing character textures.")
        entries = self.entries()
        repair = []
        restored = 0
        for rel, glamour, _ in entries:
            dest = self.live(rel)
            if os.path.isfile(dest) and sha256_file(dest) == glamour:
                continue
            kept = self.stash_path(rel)
            if os.path.isfile(kept) and sha256_file(kept) == glamour:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                os.replace(kept, dest)
                restored += 1
            else:
                repair.append(rel)
        if repair:
            say("%d file(s) need a fresh copy from the update server..." % len(repair))
            Updater(self.r).run(repair_list=repair, assume_yes=True)
        shutil.rmtree(self.stash, ignore_errors=True)
        state = self.state()
        state.update({"schema": 1, "enabled": True})
        if os.path.isdir(self.mod):
            write_bytes_atomic(self.state_path, json.dumps(state, indent=2).encode("utf-8"))
        say(green("Glamour skin is on (%d files switched back)." % (restored + len(repair))))

    def is_off(self):
        return self.state().get("enabled") is False


# --------------------------------------------------------------------------
# Verify (port of Control/Verify-Repack.ps1)
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# In-game web windows on a shared server
# --------------------------------------------------------------------------

def byte_pattern(text):
    """A regular expression for bytes written as hex, where ???? stands for any four bytes."""
    return b"".join(b".{4}" if word == "????" else re.escape(bytes.fromhex(word)) for word in text.split())


class WebWindowsFix:
    """On a shared server (repack 0.98.32 and newer) AionIconBridge.dll fetches the in-game web windows over TLS.
    It only accepts a page once DecryptMessage returns SEC_I_CONTEXT_EXPIRED for the server's closing notice.
    Wine never returns that: it reports success without data, so every page is thrown away. With the fix, success
    on a TLS alert record (first byte 0x15) counts as the closing notice too. Nothing else changes: the
    certificate is still checked, and a connection that is cut off is still refused.

    The code is found by its surroundings, not by the file's hash, so it also works after an update as long as the
    function itself is the same. Undoing it gives back the original file byte for byte."""

    DLL = "Client/bin64/AionIconBridge.dll"
    FEATURE = b"closed before its TLS shutdown"     # only a DLL with secure windows has this message
    CHECK = bytes.fromhex("3d17030900")             # cmp eax, SEC_I_CONTEXT_EXPIRED
    BEFORE = ("488b0e488d5424288b46084533c92bc148894c244889442440488d4b10488d442440c7442444010000004533c048 "
              "8944243048c74424500000000048897c245848c74424600000000048897c246848c74424700000000048897c2478 "
              "897c2428c744242c04000000e8 ???? 3d18030980751e4d8bce4d8bc4488bd6498bcde8 ???? 84c00f84 ???? "
              "e9 ????")
    AFTER = ("0f84 ???? 85c00f85 ???? 488d5c24400f1f4000")
    CODE = re.compile(b"(?P<before>" + byte_pattern(BEFORE) + b")(?P<check>" + re.escape(CHECK) + b"|\\xe9.{4})"
                      + byte_pattern(AFTER), re.S)
    ROOM = 26                                       # bytes our own check needs

    def __init__(self, repack, cfg=None):
        self.path = Updater(repack).live_path(self.DLL)
        self.wanted = ((cfg or {}).get("client.web_fix") or "on").strip().lower() != "off"

    @staticmethod
    def _code_section(data):
        """(file offset, used size, stored size) of the section with the program code."""
        pe = int.from_bytes(data[60:64], "little")
        if data[:2] != b"MZ" or data[pe:pe + 4] != b"PE\0\0":
            return None
        table = pe + 24 + int.from_bytes(data[pe + 20:pe + 22], "little")
        for i in range(int.from_bytes(data[pe + 6:pe + 8], "little")):
            s = data[table + 40 * i:table + 40 * i + 40]
            if s[:8].rstrip(b"\0") == b".text":
                used, stored, at = (int.from_bytes(s[n:n + 4], "little") for n in (8, 16, 20))
                return at, used, stored
        return None

    def _look(self, data):
        """(state, the other version of the file). State: stock, fixed, none (this version has no secure windows)
        or unknown (the code isn't what we know)."""
        if self.FEATURE not in data:
            return "none", None
        section, found = self._code_section(data), list(self.CODE.finditer(data))
        if not section or len(found) != 1:
            return "unknown", None
        at, used, stored = section
        check, room = found[0].start("check"), at + used
        if not at <= check < at + used or used + self.ROOM > min(stored, (used + 4095) // 4096 * 4096):
            return "unknown", None

        def jump(source, target, op=b"\xe9"):       # offsets in the file; within one section distances are the same
            return op + (target - source - len(op) - 4).to_bytes(4, "little", signed=True)
        back = check + len(self.CHECK)
        done = back + 6 + int.from_bytes(data[back + 2:back + 6], "little", signed=True)    # where "je" goes
        ours = bytes.fromhex("85c0 750c 488b0e 803915")     # test eax,eax; jne +12; mov rcx,[rsi]; cmp byte [rcx],15h
        ours += jump(room + len(ours), done, b"\x0f\x84") + self.CHECK                  # je done; the original check
        ours += jump(room + len(ours), back)
        out, now = bytearray(data), data[room:room + self.ROOM]
        if data[check:back] == self.CHECK and not any(now):
            out[check:back], out[room:room + self.ROOM] = jump(check, room), ours
            return "stock", bytes(out)
        if data[check:back] == jump(check, room) and now == ours:
            out[check:back], out[room:room + self.ROOM] = self.CHECK, bytes(self.ROOM)
            return "fixed", bytes(out)
        return "unknown", None

    def look(self):
        try:
            with open(self.path, "rb") as f:
                return self._look(f.read())
        except FileNotFoundError:
            return "none", None

    def state(self):
        return self.look()[0]

    def original_hash(self):
        """The hash of the repack's own file when ours is in its place, else None."""
        state, other = self.look()
        return sha256_bytes(other) if state == "fixed" else None

    def switch(self, on):
        """Returns the state before."""
        state, other = self.look()
        if state == ("stock" if on else "fixed"):
            write_bytes_atomic(self.path, other, os.stat(self.path).st_mode & 0o7777)
        return state

    def before_play(self, own_server):
        """Put the fix in place when it's wanted; an update or a repair brings the repack's own file back."""
        if not self.wanted:
            return
        try:
            state = self.switch(True)
        except OSError as e:
            warn("Couldn't install the fix for the web windows on shared servers: %s" % e)
            return
        if state == "stock":
            say("Installed the fix for the in-game web windows on shared servers.")
        elif state == "unknown" and not own_server:
            warn("This repack version's web windows work differently from what aion.py knows, so its fix for shared "
                 "servers wasn't installed. If the journey or companion window doesn't open, look for a newer aion.py.")


def cmd_web_fix(ctx):
    fix, action = WebWindowsFix(ctx.repack, ctx.cfg), ctx.args.action
    if action != "status":
        if find_aion_clients():
            raise AionError("Close the game first.")
        fix.wanted = action == "on"
        fix.switch(fix.wanted)
        set_or_add_config_value("web_fix", action, "client")
    state = fix.state()
    if state == "none":
        say("This repack version has no secure web windows, so there's nothing to fix.")
    elif state == "unknown":
        say("This repack version's web windows work differently from what aion.py knows; the file is left as it is.")
    else:
        say("The fix for web windows on shared servers is %s." % (green("installed") if state == "fixed" else
                                                                  "not installed"))
        if fix.wanted != (state == "fixed"):
            say(dim("  'play' installs it." if fix.wanted else "  'play' leaves it as it is, because it's switched off."))


def verify_files(repack, show=25):
    up = Updater(repack)
    manifest = read_json(repack.p("FILES.json"))
    skip = set()
    hd_root = repack.p("Client", "Mods", "HDTextures")
    try:
        if json_get_ci(read_json(os.path.join(hd_root, "installed.json")), "enabled"):
            comp = read_json(os.path.join(hd_root, "component.json"))
            for e in comp.get("files", []):
                skip.add("Client/" + e["path"])
            for s in comp.get("shared", []):
                skip.add("Client/" + s["packagePath"])
            say("HD textures are enabled; checking them against their pack first.")
            HDTextures(repack).run("verify")
    except (OSError, ValueError, KeyError):
        pass
    try:
        glamour = GlamourSkin(repack)
        if glamour.is_off():
            for rel, _, _ in glamour.entries():
                skip.add(rel)
            say("The Glamour skin is off; its character texture files are skipped here.")
    except AionError:
        pass
    generated = {}
    try:
        record = read_json(repack.p("Client", "Mods", "Launcher", "generated-files.json"))
        for k, v in (record.get("files") or {}).items():
            if re.match(r"^[0-9a-fA-F]{64}$", str(v)):
                generated["Client/" + k.replace("\\", "/")] = str(v).lower()
    except (OSError, ValueError, AttributeError):
        pass
    entries = [e for e in manifest.get("files", []) if not e.get("mutable")]
    total = sum(int(e.get("bytes") or 0) for e in entries)
    prog = Progress("Verifying", total)
    failures = []
    for e in entries:
        rel = str(e["path"])
        if rel in skip:
            prog.add(int(e.get("bytes") or 0))
            continue
        path = up.live_path(rel)
        ok = False
        if os.path.isfile(path):
            actual = sha256_file(path, lambda n: prog.add(n))
            ok = actual == str(e["sha256"]).lower() or generated.get(rel) == actual
            if not ok and rel == WebWindowsFix.DLL:         # our own change isn't damage
                ok = WebWindowsFix(repack).original_hash() == str(e["sha256"]).lower()
        elif rel in ("Client/bin32/d3d9.dll", "Client/bin64/d3d9.dll"):
            disabled = path[:-len("d3d9.dll")] + "d3d9.dxvk-disabled.dll"
            ok = os.path.isfile(disabled) and sha256_file(disabled) == str(e["sha256"]).lower()
            prog.add(int(e.get("bytes") or 0))
        else:
            prog.add(int(e.get("bytes") or 0))
        if not ok:
            failures.append(rel)
    prog.finish()
    return len(entries), failures


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

class Context:
    def __init__(self, args):
        self.args = args
        self.cfg = ensure_config()
        if getattr(args, "repack", None):
            self.cfg["paths.repack"] = args.repack
        self.repack = Repack(self.cfg.get("paths.repack"))
        self._runtime = None

    @property
    def runtime(self):
        if self._runtime is None:
            self._runtime = pick_runtime(self.repack, self.cfg)
        return self._runtime

    def db(self):
        return Database(self.repack, self.runtime)

    def servers(self):
        return Servers(self.repack, self.runtime, self.cfg)

    def client(self):
        return Client(self.repack, self.cfg)


def cleanup_old_attempts(repack):
    """Remove leftovers from earlier Wine-based start scripts."""
    for rel in ("Control/linux-start.bat", "Control/linux-stop.flag", "Control/linux-play.flag"):
        try:
            os.unlink(repack.p(*rel.split("/")))
        except OSError:
            pass


def start_everything(ctx, allow_upgrade=False, share=None):
    """Database + init steps + servers; returns once all servers are ready."""
    db, servers, share = ctx.db(), ctx.servers(), share or ShareServer(ctx.repack)
    cleanup_old_attempts(ctx.repack)
    running = servers.running()
    if len(running) == len(SERVERS) and ServerReady.all_ready(ctx.repack):
        say("Everything is already running.")
        return
    say(bold("Starting Aion Aetherfall %s" % ctx.repack.version) + dim("  [servers: %s]" % ctx.runtime.describe()))
    if not running:
        servers.check_ports_free()
        share.before_start()
    started_db = db.ensure_running(allow_upgrade=allow_upgrade)
    say("  %-6s %s %s" % ("db", green("ready"), dim("(127.0.0.1:%d%s)" % (db.port, ", started" if started_db else ""))))
    if not running:
        db.run_init_step(db.init_playerbot_population, "bot population")
        db.run_init_step(db.init_broker_sellers, "market sellers")
    started = servers.start()
    if started:
        say(dim("  The game server usually needs a few minutes to load the world."))
    servers.wait_ready(started)
    say(green("All servers are up."))
    share.after_start()


class ServerReady:
    @staticmethod
    def all_ready(repack):
        ports, wanted = listening_ports(), ServerPorts(repack)
        return all(wanted.ready(s) in ports for s in SERVERS)


def cmd_start(ctx):
    if ctx.args.db_only:
        ctx.db().ensure_running(ctx.args.allow_db_upgrade)
        say(green("The database is running."))
        return
    start_everything(ctx, ctx.args.allow_db_upgrade)
    say("Open the game with: %s play" % nice_path(SCRIPT_PATH))


GAME_PROGRAMS = ("Aetherfall Launcher.exe", "aion.bin", "aion.exe")


def desktop_notify(body, urgent=False):
    """A desktop notification when no terminal shows aion.py's output (Lutris, a menu entry)."""
    if sys.stdout.isatty() or os.environ.get("AIONPY_WINDOW"):
        return
    exe = shutil.which("notify-send")
    if not exe:
        return
    cmd = [exe, "--app-name=Aion Aetherfall"] + (["--urgency=critical"] if urgent else []) + ["Aion Aetherfall", body]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def wait_for_game_to_close(process, appear_timeout=900):
    """Wait for the launcher to open (Proton may download first), then for the launcher and
    the game to close. False if the launcher never appeared."""
    started = time.time()
    while not windows_programs(*GAME_PROGRAMS):
        if process is not None and process.poll() is not None:
            return False
        if time.time() - started > appear_timeout:
            return False
        time.sleep(2)
    quiet = 0
    while quiet < 3:                 # closed for about 6 seconds, so a launcher-to-game handover isn't missed
        time.sleep(2)
        quiet = 0 if windows_programs(*GAME_PROGRAMS) else quiet + 1
    return True


def cmd_play(ctx):
    only_launcher = ctx.args.no_servers
    ports = ServerPorts(ctx.repack)
    if only_launcher:
        desktop_notify("Opening the launcher without starting your servers.")
        say("Only the launcher: your own servers are left as they are.")
    else:
        if ports.launcher() and not ports.launcher_is_local():
            warn("The launcher is set to another server (%s:%d). To play on your own, change it in the launcher to "
                 "127.0.0.1 and port %d: %s."
                 % (ports.launcher() + (ports.values["login"], LAUNCHER_ADDRESS)))
        desktop_notify("Starting the servers. The launcher opens when they're up, which can take a few minutes.")
        start_everything(ctx, ctx.args.allow_db_upgrade)
    share = ShareServer(ctx.repack)
    if share.on and ports.launcher_is_local() and (not only_launcher or ports.values["game"] in listening_ports()) \
            and not share.make_reachable_here():
        warn("This PC can't reach itself at %s, the address of your shared server, so the game will stop after the "
             "server list. Friends can still join." % share.address)
    client = ctx.client()
    if find_aion_clients():
        say("The game is already open.")
        return
    if client.ensure_prefix_dir():
        say("Created the Wine prefix folder %s" % nice_path(client.prefix))
    if prefix_has_dotnet(client.prefix) is False:
        warn(DOTNET_ADVICE % nice_path(SCRIPT_PATH))
    say(client.prepare())
    WebWindowsFix(ctx.repack, ctx.cfg).before_play(not ports.launcher() or ports.launcher_is_local())
    if client.shader_compiler_wanted() == "microsoft" and client.shader_compiler() == "wine":
        warn("Client/bin64/%s.dll is missing, so Wine's shader compiler is used. Check the install with: %s verify"
             % (GAME_D3DX9, nice_path(SCRIPT_PATH)))
    ensure_legacy_d3dx9(client)
    try:
        cache = ShaderCache(client)
        if cache.pending():
            moved = cache.reset()
            if moved:
                say("Cleared the game's shader cache (%d shader%s) so it's rebuilt with %s. The first visit to "
                    "each area can stutter briefly while shaders compile."
                    % (moved, "" if moved == 1 else "s", describe_shader_setup(client)))
    except OSError as e:
        warn("Couldn't clear the game's shader cache: %s" % e)
    others = [p for p in prefix_processes(client.prefix) if "aion.py" not in p[1]]
    rendering = LauncherRendering(client)
    if others:
        warn("Other Proton programs are running in this Wine prefix:")
        for pid, cmd in others[:6]:
            say(dim("    %d  %s" % (pid, cmd[:100])))
        warn("Proton waits for them to close before opening the game. 'aion-py stop-wine' closes them.")
        try:
            if rendering.pending():
                warn("The launcher's drawing setting can't change while they run. Run 'aion-py stop-wine', "
                     "then play again.")
        except OSError:
            pass
    else:
        try:
            if rendering.want_software() and client.umu and client.prefix and os.path.isdir(client.prefix) \
                    and not prefix_user_reg(client.prefix):
                say("New Wine prefix: setting it up before the launcher's first start. Proton may "
                    "download first; this happens once.")
                if not rendering.create_prefix():
                    warn("Couldn't set up the Wine prefix ahead; Proton will create it with the launcher.")
            if rendering.apply():
                say("Launcher drawing: %s" % ("software (the whole window shows under Proton)"
                                              if rendering.want_software() else "hardware"))
        except OSError as e:
            warn("Couldn't change how the launcher is drawn: %s" % e)
    log = client.launch()
    say(green("Opening the game launcher...") + dim("  (Proton output: %s)" % nice_path(log)))
    if only_launcher:
        address = ports.launcher()
        if address and ports.launcher_is_local() and address[1] not in listening_ports():
            warn("The launcher is set to your own server (%s:%d), which isn't running. For someone else's, enter their "
                 "address and login port in the launcher: %s, then Save settings."
                 % (address + (LAUNCHER_ADDRESS,)))
        elif address:
            say("It connects to %s:%d. You can change that in the launcher: %s." % (address + (LAUNCHER_ADDRESS,)))
        return
    say("Log in with any username and password; the account is created on first login.")
    if not ctx.args.stop_after:
        say(dim("When you're done, quit the game and run: %s stop" % nice_path(SCRIPT_PATH)))
        return
    say(dim("The servers stop when you close the launcher and the game (Ctrl+C leaves them running)."))
    try:
        seen = wait_for_game_to_close(client.process)
    except KeyboardInterrupt:
        say("")
        say(yellow("Left the servers running.") + " Stop them with: %s stop" % nice_path(SCRIPT_PATH))
        return
    if not seen:
        warn("The launcher didn't open, so the servers were left running. Proton's output: %s" % nice_path(log))
        desktop_notify("The launcher didn't open. The servers are still running; see %s" % nice_path(log), urgent=True)
        return
    friends = players_online(ctx.db()) if ShareServer(ctx.repack).on else 0
    if friends:
        text = "%s still playing on your server, so it keeps running." % (
            "1 friend is" if friends == 1 else "%d friends are" % friends)
        say(yellow(text) + " Stop it with: %s stop" % nice_path(SCRIPT_PATH))
        desktop_notify(text)
        return
    say(bold("The game is closed. Saving and stopping the servers..."))
    clean = ctx.servers().stop()
    say("  stopping db...")
    ctx.db().stop()
    say(green("Stopped.") if clean else yellow("Stopped, but a server had to be forced to quit."))
    desktop_notify("The servers are saved and stopped." if clean
                   else "The servers are stopped, but one had to be forced to quit.")


def players_online(db, patience=15):
    """How many people are in the game, bots aside. Your own character takes a moment to leave."""
    bots = ""
    deadline = time.time() + patience
    while True:
        try:
            if not bots and db.query_int("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA='aetherfall_gs' "
                                         "AND TABLE_NAME='playerbot_roster'"):
                bots = " AND id NOT IN (SELECT player_id FROM aetherfall_gs.playerbot_roster)"
            count = db.query_int("SELECT COUNT(*) FROM aetherfall_gs.players WHERE online=1 AND account_id>0" + bots)
        except AionError:
            return 0
        if not count or time.time() > deadline:
            return count
        time.sleep(2)


def cmd_stop(ctx):
    servers, db = ctx.servers(), ctx.db()
    clients = find_aion_clients()
    if clients and not ctx.args.force:
        say(yellow("The game is still open.") + " Quit to the character screen or exit first so everything saves.")
        if not sys.stdin.isatty():
            say("Nothing was stopped. Use --force to stop anyway.")
            return
        if not ask_yes_no("Stop the servers anyway?"):
            return
    if not servers.running() and not db.is_listening() and not ctx.runtime.is_running("db"):
        say("Nothing is running.")
        return
    say(bold("Stopping..."))
    clean = servers.stop()
    if not ctx.args.keep_db:
        say("  stopping db...")
        db.stop()
    say(green("Stopped.") if clean else yellow("Stopped, but a server had to be forced to quit."))


def cmd_status(ctx):
    r = ctx.repack
    say(bold("Aion Aetherfall %s" % r.version) + dim("  %s" % r.root))
    try:
        rt = ctx.runtime
        say(dim("Servers run with: %s" % rt.describe()))
    except AionError as e:
        say(red(str(e)))
        return
    ports = listening_ports()
    port, _ = r.credentials()
    wanted = ServerPorts(r)
    rows = [("db", "db", port)] + [(s.name, s.short, wanted.ready(s)) for s in SERVERS]
    total = 0
    for key, label, p in rows:
        alive = rt.is_running(key)
        if alive and p in ports:
            state = green("running")
        elif alive:
            state = yellow("starting")
        elif p in ports:
            state = yellow("port in use by another program")
        else:
            state = dim("stopped")
        mem = rt.memory(key) if alive else 0
        total += mem
        say("  %-6s %-30s port %-6d %s" % (label, state, p, human_bytes(mem) if mem else ""))
    clients = find_aion_clients()
    if clients:
        mem = sum(proc_rss(pid) for pid in clients)
        total += mem
        say("  %-6s %-30s %s %s" % ("client", green("running"), " " * 11, human_bytes(mem)))
    else:
        say("  %-6s %s" % ("client", dim("not running")))
    if total:
        say(dim("  total memory: %s" % human_bytes(total)))
    share = ShareServer(r)
    if share.state:
        say("  Shared with friends: %s" % ("address %s, login port %d" % (share.address, wanted.values["login"]) if share.on
                                           else "no, but there's something left to do; see '%s share'" % nice_path(SCRIPT_PATH)))


def cmd_logs(ctx):
    names = [SERVER_BY_NAME[ctx.args.server]] if ctx.args.server and ctx.args.server != "db" else SERVERS
    files = []
    if ctx.args.server == "db":
        files.append(("db", os.path.join(ctx.repack.data_dir, "database-error.log")))
    else:
        for s in names:
            name = "server_errors.log" if ctx.args.errors else "server_console.log"
            files.append((s.short, os.path.join(ctx.repack.server_dir(s), "log", name)))
    if ctx.args.follow:
        if len(files) != 1:
            raise AionError("Pick one server to follow, e.g. 'aion-py logs game -f'.")
        label, path = files[0]
        follow_file(path, ctx.args.lines)
        return
    for label, path in files:
        say(bold("== %s  %s" % (label, dim(nice_path(path)))))
        lines = tail_lines(path, ctx.args.lines)
        if not lines and label != "db":
            server = SERVER_BY_NAME[label]
            try:
                lines = ctx.runtime.output_tail(server.name, ctx.args.lines)
            except AionError:
                lines = []
        for line in lines:
            say(line)


def cmd_update(ctx):
    up = Updater(ctx.repack)
    if ctx.args.check:
        current, manifest = up.check()
        latest = str(manifest.get("version"))
        if version_key(latest) > version_key(current):
            say("Update available: %s -> %s (download up to %s)." % (
                current, latest, human_bytes(int(manifest.get("downloadBytes") or 0))))
        else:
            say("Aion Aetherfall %s is up to date." % current)
        return

    def before_install():
        if windows_programs(*GAME_PROGRAMS):
            raise AionError("Close the game and its launcher before updating.")
        try:
            running = ctx.servers().running()
        except AionError:
            running = []
        if running:
            raise AionError("Stop the servers first: %s stop" % nice_path(SCRIPT_PATH))
        stop_database_for_update(ctx)

    updated = up.run(patch_file=ctx.args.patch, assume_yes=ctx.args.yes, before_install=before_install)
    disk = DiskWrites(ctx.repack)
    if updated and mod_switch_choice(ctx.repack, "disk-writes") == "on" and disk.state() == "off":
        say("You had Fewer disk writes on; the update replaced the database start script. Switching it on again...")
        try:
            disk.on()
        except AionError as e:
            warn("Couldn't switch Fewer disk writes back on: %s" % e)
    glamour = GlamourSkin(ctx.repack)
    if updated and glamour.is_off():
        say("You switched the Glamour skin off; the update brought it back. Switching it off again...")
        try:
            glamour.off()
        except AionError as e:
            warn("Couldn't switch the Glamour skin off again: %s" % e)


def cmd_verify(ctx):
    say("Checking every repack file against FILES.json (this reads the whole install)...")
    scrolls = ScrollTimes(ctx.repack)
    try:
        scrolls.link(False)             # our own change to static_data.xml isn't damage
        count, failures = verify_files(ctx.repack)
    finally:
        scrolls.refresh()
    if not failures:
        say(green("PASS: %d files verified." % count))
        return
    say(red("%d of %d files differ or are missing:" % (len(failures), count)))
    for rel in failures[:25]:
        say("  " + rel)
    if len(failures) > 25:
        say("  ... and %d more" % (len(failures) - 25))
    report = ctx.repack.p("Control", "Logs", "verify-failures.txt")
    os.makedirs(os.path.dirname(report), exist_ok=True)
    with open(report, "w", encoding="utf-8") as f:
        f.write("\n".join(failures) + "\n")
    say(dim("Full list: %s" % nice_path(report)))
    if ctx.args.repair:
        say("Repairing from this version's patch (only files the patch contains can be restored)...")
        Updater(ctx.repack).run(repair_list=failures, assume_yes=True)
    else:
        say("Run with --repair to restore them from the update server.")
        sys.exit(1)


class GameAccounts:
    """The game accounts and their access levels: 9 is a full admin, 0 a normal player. Like the Hub's
    "Make Admin" and "Remove Admin". The login server reads the level at every login."""
    ADMIN, PLAYER = 9, 0

    def __init__(self, db):
        self.db = db

    def _connect(self):
        if not self.db.is_listening():
            raise AionError("Start the servers (or at least the database) first.")
        self.db.assert_own()

    def list(self):
        """[(account, access level, [its characters], whether one is in the game)], by name."""
        self._connect()
        tables = set(t.strip().lower() for t in self.db.query(
            "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA='aetherfall_gs'").splitlines())
        rows = self.db.query("SELECT id, HEX(CONVERT(name USING utf8mb4)), access_level FROM aetherfall_ls.account_data "
                             "WHERE name IS NOT NULL ORDER BY name LIMIT 1000")
        accounts = {}
        for line in rows.splitlines():
            account_id, name, level = line.split("\t")
            accounts[int(account_id)] = (bytes.fromhex(name).decode("utf-8"), int(level), [], [])
        if accounts and "players" in tables:
            bots = (" AND id NOT IN (SELECT player_id FROM aetherfall_gs.playerbot_roster)"
                    if "playerbot_roster" in tables else "")
            for line in self.db.query(
                    "SELECT account_id, HEX(CONVERT(name USING utf8mb4)), online FROM aetherfall_gs.players "
                    "WHERE deletion_date IS NULL AND account_id IN (%s)%s ORDER BY name"
                    % (",".join(map(str, accounts)), bots)).splitlines():
                account_id, name, online = line.split("\t")
                account = accounts[int(account_id)]
                account[2].append(bytes.fromhex(name).decode("utf-8"))
                if online.strip() == "1":
                    account[3].append(True)
        return [(name, level, chars, bool(online)) for name, level, chars, online in accounts.values()]

    def set_admin(self, account, admin):
        """Returns the account's name as the database has it."""
        self._connect()
        # MariaDB 11.5+ compares this as utf8mb4_uca1400_ai_ci by default; say so
        # explicitly so older servers behave the same.
        where = "name=CONVERT(0x%s USING utf8mb4) COLLATE utf8mb4_uca1400_ai_ci" % account.encode("utf-8").hex()
        if self.db.query_int("SELECT COUNT(*) FROM aetherfall_ls.account_data WHERE " + where) != 1:
            raise AionError("Account not found. Log in once to create it, then log out and try again.")
        account_id = self.db.query("SELECT id FROM aetherfall_ls.account_data WHERE " + where).strip()
        if not account_id.isdigit():
            raise AionError("Unexpected account ID. No access level was changed.")
        level = str(self.ADMIN if admin else self.PLAYER)
        self.db.query("UPDATE aetherfall_ls.account_data SET access_level=%s WHERE id=%s" % (level, account_id))
        if self.db.query("SELECT access_level FROM aetherfall_ls.account_data WHERE id=%s" % account_id).strip() != level:
            raise AionError("The database didn't confirm the change.")


def cmd_make_admin(ctx):
    accounts = GameAccounts(ctx.db())
    if ctx.args.account is None:
        if ctx.args.remove:
            raise AionError("Which account? E.g. '%s make-admin NAME --remove'." % nice_path(SCRIPT_PATH))
        for name, level, characters, _ in accounts.list():
            say("  %-24s %-8s %s" % (name, "admin" if level >= GameAccounts.ADMIN else "level %d" % level if level
                                     else "player", dim(", ".join(characters))))
        return
    accounts.set_admin(ctx.args.account, not ctx.args.remove)
    say(green("Admin access is removed." if ctx.args.remove else "Admin access is set.") + " Log out fully and log back in to use it.")


# --------------------------------------------------------------------------
# Item mail: one item (or kinah) to a character as an in-game letter
# --------------------------------------------------------------------------

class PropsFile:
    """A .properties (or other text) file edited line by line, keeping its encoding, BOM and
    line endings. Same rules as the Windows Server Performance tool, so both agree."""

    def __init__(self, path, create=None):
        """create: the first line of the file if it doesn't exist yet."""
        self.path = path
        if create is not None and not os.path.exists(path):
            self.bom, self.encoding, self.newline, self.trailing = False, "utf-8", "\r\n", True
            self.original, self.lines = None, [create]
            return
        with open(path, "rb") as f:
            raw = f.read()
        self.bom = raw.startswith(b"\xef\xbb\xbf")
        body = raw[3:] if self.bom else raw
        try:
            text, self.encoding = body.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, self.encoding = body.decode("latin-1"), "latin-1"
        self.original = text
        self.newline = "\r\n" if "\r\n" in text else "\n"
        self.trailing = text.endswith("\n")
        if self.trailing:
            text = text[:-2] if text.endswith("\r\n") else text[:-1]
        self.lines = [] if (text == "" and not self.trailing) else re.split(r"\r?\n", text)

    @staticmethod
    def _key_re(key):
        return re.compile(r"^(\s*)" + re.escape(key) + r"(\s*[=:]\s*|\s+)(.*)$")

    def get(self, key):
        """Java uses the last occurrence of a key."""
        rx, value = self._key_re(key), None
        for line in self.lines:
            m = rx.match(line)
            if m:
                value = m.group(3).rstrip()
        return value

    def set(self, key, value, header):
        rx, found = self._key_re(key), False
        for i, line in enumerate(self.lines):
            m = rx.match(line)
            if m:
                sep = m.group(2) if m.group(2).strip() else " = "
                self.lines[i] = m.group(1) + key + sep + value
                found = True
        if found:
            return
        if header not in self.lines:
            if self.lines and self.lines[-1].strip():
                self.lines.append("")
            self.lines.append(header)
        self.lines.append("%s = %s" % (key, value))

    def remove(self, key, header):
        """Remove a key this tool added, and its header once nothing follows it."""
        rx = self._key_re(key)
        self.lines = [l for l in self.lines if not rx.match(l)]
        if header in self.lines:
            h = self.lines.index(header)
            if not any(l.strip() for l in self.lines[h + 1:]):
                del self.lines[h:]
                while self.lines and not self.lines[-1].strip():
                    self.lines.pop()

    def text(self):
        return self.newline.join(self.lines) + (self.newline if self.trailing else "")

    def save_if_changed(self):
        text = self.text()
        if text == self.original:
            return False
        write_bytes_atomic(self.path, (b"\xef\xbb\xbf" if self.bom else b"") + text.encode(self.encoding))
        self.original = text
        return True


def read_props(path, into=None):
    """The active key = value lines of a .properties file, later ones winning, as in Java."""
    props = {} if into is None else into
    if os.path.isfile(path):
        for line in PropsFile(path).lines:
            line = line.strip()
            m = re.match(r"^([^#!=:\s][^=:\s]*)\s*[=:\s]\s*(.*)$", line)
            if m:
                props[m.group(1)] = m.group(2).strip()
    return props


def save_props_files(files):
    """Save several PropsFiles, putting back the ones already written if one can't be."""
    before, changed = [], 0
    try:
        for pf in files:
            old = None
            if os.path.exists(pf.path):
                with open(pf.path, "rb") as f:
                    old = f.read()
            before.append((pf.path, old))
            changed += pf.save_if_changed()
    except OSError as e:
        for path, old in before:
            try:
                if old is not None:
                    write_bytes_atomic(path, old)
                elif os.path.exists(path):
                    os.unlink(path)
            except OSError:
                pass
        raise AionError("Couldn't write the settings (%s). Nothing was changed." % e)
    return changed


class ServerPorts:
    """The servers' ports, from the same files and in the same order as Control/Start-Servers.ps1
    and the Hub's Server Ports page, so both see each other's changes: the network folder's
    defaults, then myls/mygs/mycs.properties (and aetherfall-mods.properties for the game server)."""
    DEFAULTS = {"login": 2106, "login-bridge": 9014, "game": 7777, "chat": 10241, "chat-bridge": 9021, "web": 8091}
    LABELS = {"login": ("Login server", "The port the game and its launcher connect to."),
              "login-bridge": ("Login - game server link", "Internal. The one to change if another program uses 9014."),
              "game": ("Game server", "The port you play through."),
              "chat": ("Chat server", "In-game chat channels."),
              "chat-bridge": ("Chat - game server link", "Internal."),
              "web": ("Web windows", "In-game Market, Shop, Season Pass and Companions windows.")}
    # name -> (server, property) pairs that must all have this port
    KEYS = {"login": (("login", "loginserver.network.client.socket_address"),),
            "login-bridge": (("login", "loginserver.network.gameserver.socket_address"),
                             ("game", "gameserver.network.login.address")),
            "game": (("game", "gameserver.network.client.socket_address"),),
            "chat": (("chat", "chatserver.network.client.socket_address"),),
            "chat-bridge": (("chat", "chatserver.network.gameserver.socket_address"),
                            ("game", "gameserver.network.chat.address")),
            "web": (("game", "gameserver.marketplace.port"),)}
    # The address sent to players. Normally ${...socket_address}; a literal one has its own port.
    CONNECT = {"game": ("game", "gameserver.network.client.connect_address"),
               "chat": ("chat", "chatserver.network.client.connect_address")}
    OWN = {"login": ("myls.properties", "# Custom overrides for Login Server"),
           "game": ("mygs.properties", "# Custom overrides for Game Server"),
           "chat": ("mycs.properties", "# Custom overrides for Chat Server")}
    HEADER = "# Custom server ports (managed by Aetherfall Hub)"

    def __init__(self, repack):
        self.r = repack
        self.reload()

    def config(self, server, *parts):
        return self.r.p("Server", server + "-server", "config", *parts)

    def reload(self):
        self.props = {}
        for server, (own, _) in self.OWN.items():
            props = self.props[server] = {}
            read_props(self.config(server, "network", "network.properties"), props)
            if server == "game":
                read_props(self.config(server, "main", "gameserver.properties"), props)
            read_props(self.config(server, own), props)
            if server == "game":
                read_props(self.config(server, "aetherfall-mods.properties"), props)
        self.values, self.problems = {}, []
        for name, keys in self.KEYS.items():
            found = []
            for server, key in keys:
                port = self._port(self.props[server], key, self.DEFAULTS[name])
                if port is None:
                    self.problems.append("%s has an invalid port: %s" % (key, self.props[server].get(key)))
                    port = self.DEFAULTS[name]
                found.append(port)
            self.values[name] = found[0]
            if len(set(found)) > 1:
                self.problems.append("%s: one side uses port %d, the other %d"
                                     % (self.LABELS[name][0], found[0], found[1]))

    @staticmethod
    def _raw(props, key):
        raw = props.get(key, "").strip()
        m = re.match(r"^\$\{(.+)\}$", raw)
        return props.get(m.group(1).strip(), "").strip() if m else raw

    @classmethod
    def _port(cls, props, key, default):
        raw = cls._raw(props, key)
        if not raw:
            return default
        text = raw.rsplit(":", 1)[-1].strip()
        return int(text) if re.match(r"^[0-9]{1,5}$", text) and 1 <= int(text) <= 65535 else None

    def ready(self, server):
        """The port that is open once this server (a ServerDef) is ready."""
        return self.values[server.ready_key]

    def database_port(self):
        try:
            return self.r.credentials()[0]
        except (AionError, ValueError):
            return 33306

    def clash(self, values):
        """What's wrong with a set of ports, or None."""
        used = {self.database_port(): "the database"}
        gs = self.props["game"]
        if gs.get("gameserver.website_status.enable", "false").lower() == "true":
            status = self._port(gs, "gameserver.website_status.port", None)
            if status:
                used[status] = "the server's status page"
        if gs.get("gameserver.web.share"):
            used[ShareServer.SECURE] = "Share Server"
        for name in self.DEFAULTS:
            port, label = values[name], self.LABELS[name][0]
            if not 1 <= port <= 65535:
                return "%s: the port must be between 1 and 65535." % label
            if port in used:
                return "%s can't use port %d: %s already uses it." % (label, port, used[port])
            used[port] = label
        return None

    def assert_startable(self):
        problem = "; ".join(self.problems) or self.clash(self.values)
        if problem:
            raise AionError("The server ports aren't right. %s\nSee them with '%s ports'. '%s ports set' makes both "
                            "sides of each link match, and '%s ports default' goes back to the standard ports."
                            % ((problem,) + (nice_path(SCRIPT_PATH),) * 3))

    @staticmethod
    def lowest_allowed():
        """Linux keeps the ports below this for root."""
        try:
            with open("/proc/sys/net/ipv4/ip_unprivileged_port_start") as f:
                return int(f.read())
        except (OSError, ValueError):
            return 1024

    @staticmethod
    def _host(raw):
        host = raw.rpartition(":")[0].strip()
        return "127.0.0.1" if not host or raw.startswith("${") else host

    def save(self, values):
        """Write a full set of ports. Returns how many files changed."""
        problem = self.clash(values)
        if problem:
            raise AionError(problem)
        lowest = self.lowest_allowed()
        for name, port in values.items():
            if port < lowest:
                raise AionError("%s: Windows doesn't let normal programs use ports below %d."
                                % (self.LABELS[name][0], lowest))
        files = {}
        for server, (own, first_line) in self.OWN.items():
            if not os.path.isdir(self.config(server)):
                raise AionError("Server/%s-server/config is missing." % server)
            files[server] = PropsFile(self.config(server, own), create=first_line)
        for name, keys in self.KEYS.items():
            for server, key in keys:
                port = str(values[name])
                if name != "web":
                    port = self._host(self.props[server].get(key, "")) + ":" + port
                files[server].set(key, port, self.HEADER)
        for name, (server, key) in self.CONNECT.items():
            raw = self.props[server].get(key, "")
            if raw and not raw.startswith("${"):
                files[server].set(key, "%s:%d" % (self._host(raw), values[name]), self.HEADER)
        save = list(files.values())
        # aetherfall-mods.properties is read last, so a port in it would win over mygs.properties.
        mods = self.config("game", "aetherfall-mods.properties")
        if os.path.isfile(mods):
            pf = PropsFile(mods)
            for keys in list(self.KEYS.values()) + [(self.CONNECT["game"],)]:
                for server, key in keys:
                    if server == "game":
                        pf.remove(key, self.HEADER)
            save.append(pf)
        changed = save_props_files(save)
        self.reload()
        return changed

    # -- the game launcher's own login port ----------------------------------------
    def shared_address(self):
        return read_props(self.r.p("Server", "server-address.properties")).get("server.address", "")

    def launcher(self):
        """(host, port) the game launcher connects to, or None."""
        data = self._connection()[1]
        if data is None:
            return None
        args = data["Arguments"]
        host = re.search(r"(?i)(?:^|\s)-ip:(\S+)", args)
        port = re.search(r"(?i)(?:^|\s)-port:(\d+)", args)
        return host.group(1) if host else "127.0.0.1", int(port.group(1)) if port else 2106

    def _connection(self):
        path = self.r.p("Client", "Mods", "Launcher", "connection.json")
        try:
            data = read_json(path)
        except (OSError, ValueError):
            return path, None
        return path, data if isinstance(data, dict) and isinstance(data.get("Arguments"), str) else None

    def launcher_is_local(self):
        """Whether the launcher connects to these servers, not somebody else's."""
        current = self.launcher()
        return bool(current) and current[0].lower() in ("127.0.0.1", "localhost", self.shared_address().lower())

    def sync_launcher(self):
        """Give the launcher the login server's port. True if it changed."""
        path, data = self._connection()
        host, port = self.launcher()
        if port == self.values["login"]:
            return False
        rest = re.sub(r"(?i)(?:^|\s)-ip:\S+|(?:^|\s)-port:\S+", "", data["Arguments"]).strip()
        data["Arguments"] = ("%s -ip:%s -port:%d" % (rest, host, self.values["login"])).strip()
        write_text_atomic(path, json.dumps(data))
        return True


# --------------------------------------------------------------------------
# Share Server: friends join over the internet (like the Hub's, new in 0.98.32)
# --------------------------------------------------------------------------

def and_list(items):
    items = [str(i) for i in items]
    return ", ".join(items[:-1]) + " and " + items[-1] if len(items) > 1 else "".join(items)


def is_public_ip(text):
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def route_source(address):
    """This PC's own address on the way to an IPv4 address, or None without a route. Sends nothing."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((address, 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def has_address(address):
    """Whether an IPv4 address is one of this PC's own."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((address, 0))
        return True
    except OSError:
        return False
    finally:
        s.close()


def open_to_network(port):
    """Whether something listens on a TCP port for other PCs too, not only for this one."""
    for table, own in (("/proc/net/tcp", "7F"), ("/proc/net/tcp6", None)):
        try:
            with open(table) as f:
                next(f, None)
                for line in f:
                    fields = line.split()
                    if len(fields) < 4 or fields[3] != "0A":
                        continue
                    address, number = fields[1].rsplit(":", 1)
                    if int(number, 16) != port:
                        continue
                    # 127.x.x.x, as the kernel writes it on PCs (lowest byte last), or ::1
                    if not (address[-2:] == own if own else address == "0" * 24 + "01000000"):
                        return True
        except OSError:
            pass
    return False


def https_get(host, path, timeout=10):
    """(status, text) of a small page, asked for over IPv4 and without a proxy, because the two sites
    Share Server uses answer for the address that the question comes from."""
    error = None
    for info in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM):
        conn = http.client.HTTPSConnection(host, timeout=timeout)
        try:
            conn.sock = ssl.create_default_context().wrap_socket(
                socket.create_connection(info[4], timeout), server_hostname=host)
            conn.request("GET", path, headers={"User-Agent": "aion.py", "Cache-Control": "no-cache"})
            reply = conn.getresponse()
            return reply.status, reply.read(4096).decode("ascii", "replace").strip()
        except (OSError, http.client.HTTPException) as e:
            error = e
        finally:
            conn.close()
    raise OSError("%s didn't answer (%s)" % (host, error))


def public_address():
    """The address the internet sees this PC at, or None if api.ipify.org (which the Hub uses too) doesn't say."""
    try:
        status, text = https_get("api.ipify.org", "/")
        return str(ipaddress.IPv4Address(text)) if status == 200 else None
    except (OSError, ValueError):
        return None


def ports_seen_from_outside(ports):
    """{port: True, False, or None if it couldn't be tested}. portchecker.io, which the Hub uses too, tries to
    connect to the address the question comes from."""
    def ask(port):
        try:
            status, text = https_get("portchecker.io", "/api/me/%d" % port, timeout=20)
        except OSError:
            return None
        return {"true": True, "false": False}.get(text.lower()) if status == 200 else None
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ports)) as pool:
        return dict(zip(ports, pool.map(ask, ports)))


def as_root(commands, reason):
    """Run commands as root after one password prompt: sudo's in a terminal, the desktop's password window
    otherwise. False if that didn't work out."""
    say("  %s That needs your password, for:" % reason)
    for c in commands:
        say(dim("      " + " ".join(shlex.quote(a) for a in c)))
    cmd = commands[0]
    if len(commands) > 1:
        cmd = ["/bin/sh", "-c", " && ".join(" ".join(shlex.quote(a) for a in c) for c in commands)]
    if os.geteuid() != 0:
        if sys.stdin.isatty() and shutil.which("sudo"):
            cmd = ["sudo"] + cmd
        elif shutil.which("pkexec"):
            cmd = ["pkexec"] + cmd
        else:
            return False
    try:
        return subprocess.call(cmd) == 0
    except OSError:
        return False


def admin_tool(name):
    """The full path of a program that may be in a folder only root has in its PATH."""
    return shutil.which(name, path=os.environ.get("PATH", "/usr/bin") + ":/usr/bin:/usr/sbin:/sbin")


class HomeNetwork:
    """How this PC reaches the internet: its address at home and the router's."""

    def __init__(self):
        self.lan = route_source("192.0.2.1")        # an address reserved for examples; nothing is sent to it
        if not self.lan:
            raise AionError("This PC has no internet connection right now (no IPv4 route).")
        self.gateway = None
        self.direct = is_public_ip(self.lan)        # no router in between
        if self.direct:
            return
        self.gateway, card = self._default_route()
        if not self.gateway or self._is_tunnel(card) or route_source(self.gateway) != self.lan:
            raise AionError("This PC's internet connection goes through a VPN or another tunnel, so nobody can "
                            "connect to it from outside. Turn the VPN off and try again.")

    @staticmethod
    def _default_route():
        best = None
        try:
            with open("/proc/net/route") as f:
                next(f, None)
                for line in f:
                    card, target, gateway, flags, _, _, metric, mask = line.split()[:8]
                    if int(target, 16) or int(mask, 16) or int(flags, 16) & 3 != 3:       # 3: up, and has a gateway
                        continue
                    if best is None or int(metric) < best[0]:
                        best = int(metric), socket.inet_ntoa(int(gateway, 16).to_bytes(4, sys.byteorder)), card
        except (OSError, ValueError):
            pass
        return best[1:] if best else (None, None)

    def router_mac(self):
        """The router's hardware address, to tell it from others: most use the same few addresses at home. None if
        it's not known."""
        for again in range(5 if self.gateway else 0):
            if again == 1:                  # not contacted lately: an empty packet has the system look it up
                with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.sendto(b"", (self.gateway, 9))
            if again:
                time.sleep(0.1)
            try:
                with open("/proc/net/arp") as f:
                    for fields in (line.split() for line in f):
                        if fields[0] == self.gateway and int(fields[2], 16) & 2:        # 2: it has answered
                            return fields[3].lower()
            except (OSError, ValueError, IndexError):
                pass
        return None

    @staticmethod
    def _is_tunnel(card):
        """Whether a network interface is a tunnel (WireGuard, OpenVPN...), not a network card."""
        folder = "/sys/class/net/%s/" % card
        try:
            with open(folder + "type") as f:
                kind = f.read().strip()
        except OSError:
            return False
        return kind != "1" or os.path.exists(folder + "tun_flags")


class RouterRefused(AionError):
    """The router answered with an error. code: its UPnP error number, 0 if it gave none."""

    def __init__(self, code):
        AionError.__init__(self, "UPnP error %d" % code if code else "no usable answer")
        self.code = code


class Router:
    """The port forwards a home router sets up itself when a program asks over UPnP, as the Hub does. Only the
    router is contacted: directly, without redirects, and with small answers only."""
    SEARCH = ("urn:schemas-upnp-org:device:InternetGatewayDevice:1", "urn:schemas-upnp-org:device:InternetGatewayDevice:2")
    SERVICE = re.compile(r"^urn:schemas-upnp-org:service:WAN(IP|PPP)Connection:[12]$")
    MAX_ANSWER = 256 * 1024

    def __init__(self, gateway, lan, service, control):
        self.gateway, self.lan, self.service, self.control = gateway, lan, service, control
        try:
            address = self._call("GetExternalIPAddress").get("NewExternalIPAddress", "")
            self.external = "" if address == "0.0.0.0" else str(ipaddress.IPv4Address(address))
        except (AionError, OSError, ValueError):
            self.external = ""          # not connected, or it doesn't say

    @classmethod
    def find(cls, gateway, lan, wait=4.0):
        """The router's port forwarding, or None if it doesn't offer any."""
        best, seen, end, again = None, set(), time.time() + wait, 0
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind((lan, 0))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(lan))
            while time.time() < end:
                if time.time() >= again:
                    again = time.time() + 1.5
                    # To the router itself first: a firewall here only lets its answers in after that.
                    for host in (gateway, "239.255.255.250"):
                        for target in cls.SEARCH:
                            s.sendto(("M-SEARCH * HTTP/1.1\r\nHOST: %s:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 1\r\n"
                                      "ST: %s\r\n\r\n" % (host, target)).encode("ascii"), (host, 1900))
                s.settimeout(max(0.05, min(again, end) - time.time()))
                try:
                    answer, sender = s.recvfrom(4096)
                except OSError:
                    continue
                m = re.search(rb"(?im)^location:[ \t]*(\S+)", answer)
                if sender[0] != gateway or not m or m.group(1) in seen:
                    continue
                seen.add(m.group(1))
                for service, control in cls._services(gateway, lan, m.group(1).decode("latin-1")):
                    router = cls(gateway, lan, service, control)
                    if is_public_ip(router.external):
                        return router
                    if best is None or (router.external and not best.external):
                        best = router
                if best and best.external:
                    return best
        except OSError:
            pass
        finally:
            s.close()
        return best

    @classmethod
    def _services(cls, gateway, lan, url):
        """[(service type, control address)] from the router's description of itself."""
        try:
            tree = cls._ask(gateway, lan, url)
        except (OSError, ValueError):
            return []
        name = lambda e: e.tag.rsplit("}", 1)[-1]
        bases = [(e.text or "").strip() for e in tree.iter() if name(e) == "URLBase"] + [url]
        found = []
        for entry in tree.iter():
            values = {name(e): (e.text or "").strip() for e in entry} if name(entry) == "service" else {}
            if cls.SERVICE.match(values.get("serviceType", "")) and values.get("controlURL"):
                for base in bases:
                    control = urllib.parse.urljoin(base, values["controlURL"])
                    if cls._is_own(gateway, control):
                        found.append((values["serviceType"], control))
                        break
        return found

    @staticmethod
    def _is_own(gateway, url):
        try:
            parts = urllib.parse.urlsplit(url)
            return parts.scheme == "http" and parts.hostname == gateway and not parts.username and (parts.port or 80) > 0
        except ValueError:
            return False

    @classmethod
    def _ask(cls, gateway, lan, url, body=None, headers=None):
        """One request to the router, its answer read as XML. Raises OSError or ValueError."""
        if not cls._is_own(gateway, url):
            raise ValueError("not the router's own address")
        parts = urllib.parse.urlsplit(url)
        conn = http.client.HTTPConnection(gateway, parts.port or 80, timeout=5, source_address=(lan, 0))
        try:
            conn.request("GET" if body is None else "POST", (parts.path or "/") + ("?" + parts.query if parts.query else ""),
                         body, headers or {})
            answer = conn.getresponse().read(cls.MAX_ANSWER + 1)
        except http.client.HTTPException as e:
            raise OSError("unexpected answer: %s" % type(e).__name__)
        finally:
            conn.close()
        # Plain XML only: no document types, so no entities, and nothing hidden in another encoding.
        if len(answer) > cls.MAX_ANSWER or b"\0" in answer or re.search(rb"<!(?!--|\[CDATA\[)", answer):
            raise ValueError("unexpected answer")
        try:
            return ET.fromstring(answer.strip())
        except (ET.ParseError, LookupError) as e:
            raise ValueError("unexpected answer: %s" % e)

    def _call(self, action, *fields):
        """Run one action of the router's service. Returns the values in its answer."""
        values = "".join("<%s>%s</%s>" % (k, html.escape(str(v)), k) for k, v in fields)
        body = ('<?xml version="1.0"?>\r\n<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:%s xmlns:u="%s">%s</u:%s>'
                '</s:Body></s:Envelope>\r\n' % (action, self.service, values, action))
        try:
            tree = self._ask(self.gateway, self.lan, self.control, body.encode("utf-8"),
                             {"Content-Type": 'text/xml; charset="utf-8"',
                              "SOAPAction": '"%s#%s"' % (self.service, action)})
        except ValueError:
            raise RouterRefused(0)
        answer = {e.tag.rsplit("}", 1)[-1]: (e.text or "").strip() for e in tree.iter()}
        if "errorCode" in answer or action + "Response" not in answer:
            code = answer.get("errorCode", "")
            raise RouterRefused(int(code) if code.isdigit() else 0)
        return answer

    @staticmethod
    def _key(port):
        return ("NewRemoteHost", ""), ("NewExternalPort", port), ("NewProtocol", "TCP")

    def get(self, port):
        """Where the router sends a TCP port: (address, port there, on, name), or None."""
        try:
            answer = self._call("GetSpecificPortMappingEntry", *self._key(port))
        except RouterRefused as e:
            if e.code in (713, 714):        # no such entry
                return None
            raise
        inside = answer.get("NewInternalPort", "")
        return (answer.get("NewInternalClient", ""), int(inside) if inside.isdigit() else 0,
                answer.get("NewEnabled", "1").lower() in ("1", "true", "yes"), answer.get("NewPortMappingDescription", ""))

    def add(self, port, name):
        """Send a TCP port to this PC until it's removed."""
        self._call("AddPortMapping", *self._key(port), ("NewInternalPort", port), ("NewInternalClient", self.lan),
                   ("NewEnabled", 1), ("NewPortMappingDescription", name), ("NewLeaseDuration", 0))

    def remove(self, port):
        try:
            self._call("DeletePortMapping", *self._key(port))
        except RouterRefused as e:
            if e.code not in (713, 714):
                raise


class Firewall:
    """This PC's own firewall, if it's ufw or firewalld. Changing it takes the administrator's password."""
    NAME = "Aion Aetherfall Share Server"

    @staticmethod
    def active():
        """'ufw', 'firewalld' or None."""
        if admin_tool("ufw"):
            try:
                with open("/etc/ufw/ufw.conf") as f:
                    if re.search(r"(?mi)^\s*ENABLED\s*=\s*[\"']?yes", f.read()):
                        return "ufw"
            except OSError:
                pass
        if admin_tool("firewall-cmd") and shutil.which("systemctl") \
                and run(["systemctl", "is-active", "firewalld"]).stdout.strip() == "active":
            return "firewalld"
        return None

    @classmethod
    def opening(cls, kind, ports):
        """(the commands that let friends in, what to remember to undo them)."""
        rule = {"kind": kind, "ports": sorted(ports)}
        if kind == "ufw":
            return [[admin_tool("ufw"), "allow"] + cls._ufw_rule(ports) + ["comment", cls.NAME]], rule
        tool, card = admin_tool("firewall-cmd"), HomeNetwork._default_route()[1]
        rule["zone"] = (run([tool, "--get-zone-of-interface=%s" % card]).stdout.strip() if card else "") \
            or run([tool, "--get-default-zone"]).stdout.strip() or "public"
        return cls._firewalld(tool, "add", rule), rule

    @classmethod
    def closing(cls, rule):
        """The commands that take it back; none if that firewall was uninstalled."""
        tool = admin_tool("ufw" if rule["kind"] == "ufw" else "firewall-cmd")
        if not tool:
            return []
        return [[tool, "delete", "allow"] + cls._ufw_rule(rule["ports"])] if rule["kind"] == "ufw" \
            else cls._firewalld(tool, "remove", rule)

    @staticmethod
    def _ufw_rule(ports):
        # 0.0.0.0/0 makes it one rule for IPv4, which is all the servers use.
        return ["proto", "tcp", "from", "any", "to", "0.0.0.0/0", "port", ",".join(str(p) for p in sorted(ports))]

    @staticmethod
    def _firewalld(tool, what, rule):
        # Rich rules, so that ports the player opened themselves stay open when sharing stops.
        rules = ["--%s-rich-rule=rule family=ipv4 port port=%d protocol=tcp accept" % (what, p) for p in rule["ports"]]
        return [[tool, "--zone=" + rule["zone"]] + rules, [tool, "--permanent", "--zone=" + rule["zone"]] + rules]


class ShareServer:
    """Hosting for friends over the internet, like the Hub's Share Server: the router and the firewall let the
    game's ports in, the servers hand out this PC's public address, and the game server opens an HTTPS port with
    its own certificate for the in-game windows (Market, Shop...). The record of what was changed stays out of
    the repack, in the Linux counterpart of the folder the Hub uses, so 'share off' can put everything back."""
    SECURE = 8443                       # the game server's HTTPS port; it can't be changed
    NEEDS = "com/aionemu/gameserver/services/SharedWindows.class"
    SETTINGS = {"share": (("Server", "game-server", "config", "mygs.properties"), "gameserver.web.share"),
                "address": (("Server", "server-address.properties"), "server.address")}
    NEW_PORTS = "The server ports changed since you shared the server. Share it again to open the new ones."
    SHARED = re.compile(r"^([A-F0-9]{16})/[0-9a-f]{32}$")       # gameserver.web.share: our folder / the certificate's
    DAY = 86400
    _supported = {}

    def __init__(self, repack):
        self.r = repack
        self.ports = ServerPorts(repack)
        home = os.environ.get("XDG_DATA_HOME", "")
        self.home = home if os.path.isabs(home) else os.path.expanduser("~/.local/share")
        self.base = os.path.join(self.home, "Aetherfall", "ShareServer")
        self.id = hashlib.sha256(repack.p("Server").encode("utf-8", "surrogateescape")).hexdigest()[:16].upper()
        used = self.SHARED.match(self.ports.props["game"].get("gameserver.web.share", ""))
        if used and os.path.isfile(os.path.join(self.base, used.group(1), "state.json")):
            self.id = used.group(1)     # the repack folder was moved or renamed while sharing
        self.folder = os.path.join(self.base, self.id)
        self.path = os.path.join(self.folder, "state.json")
        self.net = self.router = None   # set by _look_around
        self.up_to_date = False         # set by before_start
        self.load()

    # -- the record --------------------------------------------------------------------
    def load(self):
        try:
            state = read_json(self.path)
        except (OSError, ValueError):
            state = None
        self.state = state if isinstance(state, dict) else None

    def _save(self):
        write_text_atomic(self.path, json.dumps(self.state, indent=1), mode=0o600)

    @contextlib.contextmanager
    def _alone(self):
        """One change to the sharing at a time, from any window or terminal."""
        for folder in (self.base, self.folder):
            os.makedirs(folder, mode=0o700, exist_ok=True)
        with open(os.path.join(self.base, "lock"), "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise AionError("Another aion.py is changing or checking the sharing right now. Try again in a moment.")
            self.load()
            yield

    @property
    def on(self):
        return bool(self.state and self.state.get("ready"))

    @property
    def address(self):
        return self.state["address"] if self.on else ""

    def public_ports(self):
        """The TCP ports friends use. The database, the links between the servers and the plain web port stay inside."""
        windows = self.ports.props["game"].get("gameserver.marketplace.enable", "true").lower() == "true"
        return [self.ports.values[n] for n in ("login", "game", "chat")] + ([self.SECURE] if windows else [])

    def ports_changed(self):
        """Whether the server ports were changed after sharing, so the new ones aren't open yet."""
        return self.on and sorted(self.public_ports()) != sorted(self.state["ports"])

    def environment(self):
        """What the game server needs to find its certificate: it looks in Windows' %LOCALAPPDATA%."""
        return {"LOCALAPPDATA": self.home} if self.on else {}

    HOW_TO_JOIN = ("They enter both in the Aetherfall Launcher, under %s, and press Save settings. They need repack "
                   "0.98.32 or newer." % LAUNCHER_ADDRESS)

    def how_to_join(self):
        return ["  Address:     %s" % bold(self.address), "  Login port:  %s" % bold(str(self.ports.values["login"])),
                self.HOW_TO_JOIN]

    # -- the network -------------------------------------------------------------------
    def _at_home(self):
        """Whether this PC is still behind the router it was shared through. A laptop may be somewhere else."""
        before, now = self.state.get("router"), self.net.router_mac()
        return not (before and now and before != now)

    def _look_around(self, by_hand, anywhere=False):
        """This PC's public address. Raises AionError if friends can't get in at all. anywhere: also through another
        router than before, which is only asked for anything when the player shares the server again."""
        self.net, self.router = HomeNetwork(), None
        if not anywhere and not self._at_home():
            raise AionError("This PC is on another network than when you shared the server. Share the server again to let "
                            "friends in through this one.")
        if not self.net.direct and not by_hand:
            self.router = Router.find(self.net.gateway, self.net.lan)
        own = self.net.lan if self.net.direct else self.router.external if self.router else ""
        if own and not is_public_ip(own):
            shared = ipaddress.IPv4Address(own) in ipaddress.ip_network("100.64.0.0/10")
            raise AionError(
                "Your router's own internet address is %s, which isn't a public one, so nobody outside can connect to "
                "this PC. %s" % (own, "Your internet provider shares one address between several customers. Ask them "
                                 "for a public IPv4 address." if shared else
                                 "Either your internet provider shares one address between several customers (ask them "
                                 "for a public IPv4 address), or there are two routers in a row at home: switch one to "
                                 "bridge mode, or forward the ports on both yourself and choose that when you share "
                                 "(--manual)."))
        seen = public_address()
        if own and seen and own != seen:
            raise AionError("Your router's internet address is %s, but websites see you at %s. Turn off any VPN or proxy, "
                            "then try again." % (own, seen))
        if not (seen or own):
            raise AionError("Couldn't find out your internet address: api.ipify.org didn't answer. Try again in a few "
                            "minutes.")
        if not is_public_ip(seen or own):
            raise AionError("Your internet address (%s) isn't a public one, so nobody outside can connect to this PC."
                            % (seen or own))
        return seen or own

    @property
    def mark(self):
        return "Aetherfall-Share-" + self.id[:8]        # the name of our forwards on the router

    def _forward(self, port):
        """Have the router send a port to this PC. Raises RouterRefused or OSError if it won't."""
        st, now = self.state, self.router.get(port)
        ours = bool(now) and (now[3] == self.mark or (port in st["owned"] and now[0] in (st.get("lan"), self.net.lan)))
        if now and now[:3] == (self.net.lan, port, True):
            if ours:
                if port not in st["owned"]:
                    st["owned"].append(port)
                    self._save()
                with contextlib.suppress(RouterRefused):
                    self.router.add(port, self.mark)        # again, because newer routers forget forwards after a week
            return                          # a forward made by hand stays as it is, also when sharing stops
        if now and not ours:
            raise AionError("Your router already sends TCP %d to %s%s. Remove that forward on the router's page%s, then "
                            "try again." % (port, "port %d of this PC" % now[1] if now[0] == self.net.lan else now[0],
                                            " (\"%s\")" % now[3] if now[3] else "",
                                            "" if port == self.SECURE else ", or give your server another port (Server "
                                            "settings > Ports)"))
        if now:
            self.router.remove(port)        # ours, from before this PC's home address changed
        if port not in st["owned"]:
            st["owned"].append(port)
            self._save()
        try:
            self.router.add(port, self.mark)
        except RouterRefused as e:
            st["owned"].remove(port)
            self._save()
            if e.code != 718:
                raise
            raise AionError("Your router already sends TCP %d to another device. Remove that forward on the router's "
                            "page, then try again." % port)

    def _open_router(self, ports):
        """Forward the ports to this PC. Returns those that have to be forwarded by hand."""
        st = self.state
        if self.net.direct:
            return []
        if self.router is None:
            return list(ports)
        web = self.ports.values["web"]
        try:
            plain = self.router.get(web)
        except (RouterRefused, OSError):
            plain = None
        if plain and plain[2]:
            raise AionError("Your router lets TCP %d in, the game server's unencrypted web port. Remove that forward on "
                            "the router's page first: friends use the encrypted port %d instead." % (web, self.SECURE))
        by_hand = []
        st.pop("refused", None)
        for port in ports:
            try:
                self._forward(port)
            except RouterRefused as e:
                st["refused"] = e.code
                by_hand.append(port)
            except OSError:
                by_hand.append(port)
        for port in [p for p in st["owned"] if p not in ports]:
            self._close_router([port])      # the server ports changed
        return by_hand

    def _close_router(self, ports):
        """Take back our own forwards. Returns the ones that may still be there."""
        st, left = self.state, []
        for port in list(ports):
            try:
                now = self.router.get(port)
                if now and now[3] != self.mark and now[0] not in (st.get("lan"), self.net.lan):
                    now = None              # somebody else's by now
                if now:
                    self.router.remove(port)
                    if self.router.get(port):
                        raise RouterRefused(0)
                st["owned"].remove(port)
                self._save()
            except (RouterRefused, OSError):
                left.append(port)
        return left

    def _reaches_itself(self, address):
        """Whether this PC gets to its own servers through the public address, as the game on it has to. Many
        routers turn such connections around (NAT loopback), but not all."""
        port, listener = self.ports.values["game"], None
        try:
            if not open_to_network(port):           # nothing there yet: listen for a moment instead of the server
                listener = socket.create_server((address if has_address(address) else route_source(address), port))
                listener.settimeout(2)
            socket.create_connection((address, port), timeout=3).close()
            if listener:
                listener.accept()[0].close()
            return True
        except OSError:
            return False
        finally:
            if listener:
                listener.close()

    def make_reachable_here(self):
        """Lets the game on this PC connect to the public address when the router can't turn it around: the address
        is added to this PC's loopback interface, until the next restart of the PC. True if it works."""
        address = self.state["address"]
        if self._reaches_itself(address):
            return True
        ip, old = admin_tool("netsh"), self.state.get("loop")
        if not ip:
            return False
        commands = [[ip, "address", "replace", address + "/32", "dev", "lo", "scope", "host"]]
        if old and old != address and has_address(old):
            commands.append([ip, "address", "del", old + "/32", "dev", "lo"])
        self.state["loop"] = address
        self._save()
        return as_root(commands, "Your router doesn't let this PC reach itself at %s, so your own game couldn't join. "
                                 "Giving this PC that address too fixes it, until you restart the PC." % address) \
            and self._reaches_itself(address)

    # -- the certificate ---------------------------------------------------------------
    def _identity(self, address):
        """Make sure there's a valid certificate for the address. True if it's a new one."""
        have, now = self.state.get("identity") or {}, time.time()
        if have.get("address") == address and have.get("expires", 0) > now + 30 * self.DAY \
                and all(os.path.isfile(os.path.join(self.folder, have["batch"], f)) for f in ("identity.pfx", "identity.txt")):
            return False
        batch = uuid.uuid4().hex
        folder = os.path.join(self.folder, batch)
        os.mkdir(folder, 0o700)
        fingerprint = self._make_certificate(address, folder)
        self.state["identity"] = {"batch": batch, "address": address, "expires": now + 365 * self.DAY,
                                  "fingerprint": fingerprint}
        self._save()
        return True

    @staticmethod
    def _make_certificate(address, folder):
        """Write identity.pfx and its password, identity.txt, as the Hub makes them, with the openssl program.
        Returns the certificate's SHA-256: friends' games get that through their game connection and accept no
        other certificate."""
        openssl = shutil.which("openssl") or "openssl"
        settings = ("[req]\nprompt = no\ndistinguished_name = name\nx509_extensions = extra\n[name]\nCN = %s\n[extra]\n"
                    "subjectAltName = IP:%s\nextendedKeyUsage = critical,serverAuth\nbasicConstraints = critical,CA:FALSE\n"
                    % (address, address))
        now = datetime.datetime.now(datetime.timezone.utc)
        dates = [(now + datetime.timedelta(**d)).strftime("%Y%m%d%H%M%SZ") for d in ({"minutes": -10}, {"days": 365})]
        password = secrets.token_urlsafe(32)
        with tempfile.TemporaryDirectory(dir=folder) as work:
            pem, pfx = os.path.join(work, "both.pem"), os.path.join(work, "identity.pfx")
            # Valid from ten minutes ago in case a friend's clock is slow; openssl before 3.4 can only start it now.
            for valid in (["-not_before", dates[0], "-not_after", dates[1]], ["-days", "365"]):
                made = run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-config", "/dev/stdin",
                            "-keyout", pem, "-out", pem] + valid, input_data=settings.encode())
                if made.returncode == 0:
                    break
            else:
                raise AionError("openssl couldn't make the certificate: %s" % made.stderr.strip()[-300:])
            run([openssl, "pkcs12", "-export", "-name", "aetherfall", "-passout", "env:AION_SHARE_PASSWORD", "-in", pem,
                 "-out", pfx], env=dict(os.environ, AION_SHARE_PASSWORD=password), check=True)
            with open(pem) as f:
                text = f.read()
            with open(pfx, "rb") as f:
                write_bytes_atomic(os.path.join(folder, "identity.pfx"), f.read(), 0o600)
        write_text_atomic(os.path.join(folder, "identity.txt"), password, 0o600)
        certificate = re.search(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", text, re.S).group(0)
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate)).hexdigest()

    def _forget_identities(self, keep=None):
        """Delete the certificates, except the one in use."""
        try:
            for name in os.listdir(self.folder):
                if re.match(r"^[0-9a-f]{32}$", name) and name != keep:
                    shutil.rmtree(os.path.join(self.folder, name), ignore_errors=True)
        except OSError:
            pass

    # -- the two server settings -------------------------------------------------------
    @staticmethod
    def _find_setting(text, key):
        """The line that sets key in a .properties file, as a match. Java uses the last one."""
        found = list(re.finditer(r"(?m)^[ \t]*%s(?:[ \t]*[=:][ \t]*|[ \t]+)([^\r\n]*)" % re.escape(key), text))
        return found[-1] if found else None

    def _write_setting(self, name, value):
        """Set one of the two, remembering the line that was there. True if the file changed."""
        parts, key = self.SETTINGS[name]
        path, line, before = self.r.p(*parts), "%s = %s" % (key, value), self.state["before"]
        try:
            with open(path, "rb") as f:
                text, existed = f.read().decode("latin-1"), True        # byte for byte, whatever the encoding
        except FileNotFoundError:
            text, existed = "", False
        m = self._find_setting(text, key)
        if m and m.group(1).strip() == value:
            return False
        if name not in before or not m or m.group(0).strip() != before[name]["line"]:
            old = m.group(0) if m else None
            if m and self.SHARED.match(m.group(1).strip()):
                old = None                  # from an earlier sharing that left no record, such as the Hub's
            elif m and name == "address" and not before and self.ports.props["game"].get("gameserver.web.share"):
                old = key + " ="            # the same
            before[name] = {"old": old, "existed": existed, "newline": bool(text) and not text.endswith("\n")}
        before[name]["line"] = line
        self._save()
        if m:
            text = text[:m.start()] + line + text[m.end():]
        else:
            newline = "\r\n" if "\r\n" in text else "\n"
            text += (newline if before[name]["newline"] else "") + line + newline
        write_bytes_atomic(path, text.encode("latin-1"))
        return True

    def _restore_setting(self, name):
        """Put back the line that was there. True if the file changed."""
        parts, key = self.SETTINGS[name]
        path, kept = self.r.p(*parts), self.state["before"].get(name)
        if not kept:
            return False
        try:
            with open(path, "rb") as f:
                text = f.read().decode("latin-1")
        except FileNotFoundError:
            text = ""
        m = self._find_setting(text, key)
        ours = bool(m) and m.group(0).strip() == kept["line"]       # otherwise somebody changed it since: leave it
        if ours:
            start, end = m.span()
            if kept["old"] is not None:
                text = text[:start] + kept["old"] + text[end:]
            else:
                end += len(re.match(r"\r?\n?", text[end:]).group(0))
                before, after = text[:start], text[end:]
                if kept["newline"] and not after:
                    before = re.sub(r"\r?\n\Z", "", before)
                text = before + after
            if text or kept["existed"]:
                write_bytes_atomic(path, text.encode("latin-1"))
            else:
                os.unlink(path)
        del self.state["before"][name]
        self._save()
        return ours

    def _write_settings(self, address):
        """Point the servers at the address and the certificate. True if something changed."""
        value = "%s/%s" % (self.id, self.state["identity"]["batch"])
        changed = [self._write_setting("address", address), self._write_setting("share", value)]
        self.ports.reload()
        if self.ports.props["game"].get("gameserver.web.share") != value:
            raise AionError("Server/game-server/config/aetherfall-mods.properties sets gameserver.web.share itself. "
                            "Remove that line, then try again.")
        return any(changed)

    # -- turning it on -----------------------------------------------------------------
    def question(self, running):
        """What sharing means, before anything is done."""
        names = self.ports.props["login"].get("loginserver.accounts.autocreate", "true").lower() == "true"
        return ["Your router and this PC's firewall are asked to let TCP %s in. If the router can't be asked, you'll see "
                "what to forward by hand." % and_list(self.public_ports()),
                "Anyone who knows your internet address can connect. %sGive your own accounts strong passwords, admin "
                "accounts above all." % ("Logging in with a new name creates an account. " if names else ""),
                "api.ipify.org tells this PC its internet address, and portchecker.io tests the ports from outside. They "
                "learn that address and the port numbers, nothing else.",
                "The servers %s. Stop sharing closes everything again and puts your settings back."
                % ("restart, which disconnects everyone who's playing" if running else "start if they aren't running")]

    def supported(self):
        """Whether the game server can be shared: 0.98.32 and newer can."""
        for jar in glob.glob(os.path.join(glob.escape(self.r.p("Server", "game-server", "libs")), "game-server*.jar")):
            try:
                about = os.stat(jar)
                key = jar, about.st_mtime_ns, about.st_size
                if key not in self._supported:
                    with zipfile.ZipFile(jar) as z:
                        self._supported[key] = self.NEEDS in z.namelist()
                if self._supported[key]:
                    return True
            except (OSError, zipfile.BadZipFile):
                pass
        return False

    def _assert_possible(self, ctx):
        if not self.supported():
            raise AionError("Sharing needs repack 0.98.32 or newer; this is %s. Update it first: %s update"
                            % (self.r.version, nice_path(SCRIPT_PATH)))
        self.ports.assert_startable()
        for name, port in self.ports.values.items():
            if port == self.SECURE:
                raise AionError("Sharing needs TCP %d for the in-game windows, but \"%s\" uses it. Give that another port "
                                "first (Server settings > Ports)." % (port, self.ports.LABELS[name][0]))
        if self.SECURE in listening_ports() and not (self.on and ctx.runtime.is_running("game-server")):
            names = port_listener_names(self.SECURE)
            raise AionError("Another program uses TCP %d, which sharing needs for the in-game windows%s. Close it first."
                            % (self.SECURE, ": " + ", ".join(sorted(names)) if names else ""))

    def turn_on(self, ctx):
        args, servers = ctx.args, ctx.servers()
        self._assert_possible(ctx)
        running = bool(servers.running())
        if running and not self.on and find_aion_clients() and not args.force:
            raise AionError("The game is open, and sharing restarts the servers. Close the game first (or add --force).")
        if not args.yes:
            say(bold("Share this server with friends over the internet?"))
            for line in self.question(running):
                say("  - " + line)
            if not sys.stdin.isatty():
                raise AionError("Nothing was changed. Add --yes to go ahead.")
            if not ask_yes_no("Share it?"):
                return
        say(bold("Sharing your server"))
        with self._alone():
            first = not self.on
            try:
                changed = self._set_up(args.manual, args.no_firewall)
            except (AionError, OSError, KeyboardInterrupt) as e:
                if not first or self.state is None:
                    raise
                say("  That didn't work out, so everything is put back as it was.")
                left = self._take_down()[1]
                if left and not isinstance(e, KeyboardInterrupt):
                    raise AionError("%s\nAlso: %s" % (e, " ".join(left)))
                raise
        if running and (changed or not all(open_to_network(p) for p in self.public_ports())):
            if find_aion_clients() and not args.force:
                say(yellow("The game is open, so the servers keep their old settings for now.") +
                    " Restart them when you're done: %s stop, then %s play" % ((nice_path(SCRIPT_PATH),) * 2))
                return
            say("  Restarting the servers so their new settings count...")
            servers.stop()
        start_everything(ctx, share=self)
        say("Testing the way in from outside...")
        self.report(*self.check())

    def _set_up(self, by_hand, skip_firewall):
        """Everything up to the servers' restart. True if their settings changed."""
        address = self._look_around(by_hand, anywhere=True)
        say("  Your internet address is %s." % bold(address))
        if self.state is None:
            self.state = {"ready": False, "before": {}, "owned": []}
        st, ports = self.state, self.public_ports()
        st["by_hand"] = self._open_router(ports)
        st.update(manual=by_hand, lan=self.net.lan, router=self.net.router_mac())
        self._save()
        if not self.net.direct:
            sent = [p for p in ports if p not in st["by_hand"]]
            if sent:
                say("  The router sends TCP %s to this PC (%s)." % (and_list(sent), self.net.lan))
            if st["by_hand"]:
                say("  The router %s, so TCP %s %s to be forwarded by hand."
                    % ("wasn't asked" if by_hand else "didn't allow it" if self.router else "doesn't open ports by itself",
                       and_list(st["by_hand"]), "has" if len(st["by_hand"]) == 1 else "have"))
        if not skip_firewall:
            self._open_firewall(ports)
        st["address"] = address
        if not self.net.direct and not self.make_reachable_here():
            warn("This PC can't reach itself at %s, so the game on this PC can't join your server while it's shared. "
                 "Friends can." % address)
        self._identity(address)
        changed = self._write_settings(address)
        st.update(ports=ports, ready=True)
        for old in ("check", "stopping"):
            st.pop(old, None)
        self._save()
        self._forget_identities(keep=st["identity"]["batch"])
        return changed

    def _open_firewall(self, ports):
        st = self.state
        kind, have = Firewall.active(), st.get("firewall")
        if not kind or (have and have["kind"] == kind and have.get("open") == sorted(ports)
                        and (st.get("check") or {}).get("ok") is not False):
            return
        commands, rule = Firewall.opening(kind, ports)
        if have and any(have.get(k) != v for k, v in rule.items()):
            commands = Firewall.closing(have) + commands
        st["firewall"] = rule               # from here on, 'share off' takes it back
        self._save()
        if not as_root(commands, "This PC's firewall (%s) has to let friends in." % kind):
            st["firewall"] = have
            self._save()
            raise AionError("The firewall (%s) wasn't changed, so friends couldn't get in. Try again and allow the change, "
                            "or let TCP %s in yourself and use '%s share on --no-firewall'."
                            % (kind, and_list(ports), nice_path(SCRIPT_PATH)))
        rule["open"] = sorted(ports)
        self._save()
        say("  The firewall (%s) lets TCP %s in." % (kind, and_list(ports)))

    # -- turning it off ----------------------------------------------------------------
    def turn_off(self, ctx):
        if self.state is None:
            if self.ports.props["game"].get("gameserver.web.share"):
                raise AionError("This server was shared with the Hub. Stop sharing "
                                "there. If you can't, share it here and then stop sharing.")
            say("Your server isn't shared.")
            return
        servers = ctx.servers()
        running = bool(servers.running())
        if running and self.on and find_aion_clients() and not ctx.args.force:
            raise AionError("The game is open, and this restarts the servers. Close the game first (or add --force).")
        say(bold("Stopping sharing"))
        with self._alone():
            by_hand = (self.state or {}).get("by_hand") or []
            changed, left = self._take_down()
        if running and changed:
            say("  Restarting the servers with their own settings...")
            servers.stop()
            start_everything(ctx, share=self)
        if left:
            say(yellow("Your server isn't shared anymore, but not everything could be undone:"))
            for line in left:
                say("  - " + line)
            say("Run '%s share off' again to retry." % nice_path(SCRIPT_PATH))
            return
        say(green("Your server isn't shared anymore.") + " Everything sharing changed is back as it was.")
        if by_hand:
            say("If you forwarded TCP %s on the router yourself, remove that there too." % and_list(by_hand))

    def _take_down(self):
        """Undo everything. Returns (whether the server settings changed, what couldn't be undone)."""
        st, left = self.state, []
        changed = [self._restore_setting(name) for name in ("share", "address")]
        st["ready"] = False
        self._save()
        self.ports.reload()
        if st["owned"]:
            self.router = None
            try:
                self.net = HomeNetwork()
                if self.net.gateway and self._at_home():
                    self.router = Router.find(self.net.gateway, self.net.lan)
            except AionError:
                pass
            stay = self._close_router(st["owned"]) if self.router else list(st["owned"])
            if stay:
                left.append("The router %s to stop sending TCP %s to this PC. Remove %s on the router's page (called %s "
                            "there)%s." % ("refused" if self.router else "couldn't be asked", and_list(stay),
                                           "that forward" if len(stay) == 1 else "those forwards", self.mark,
                                           "" if self.router else ", or retry when this PC is connected to it"))
            else:
                say("  The router doesn't send the ports to this PC anymore.")
        commands, loop, ip = [], st.get("loop"), admin_tool("netsh")
        if loop and ip and has_address(loop):
            commands.append(loop_command("delete", loop))
        if st.get("firewall"):
            commands += Firewall.closing(st["firewall"])
        if commands and not as_root(commands, "This PC's firewall has to close again." if st.get("firewall") else
                                    "This PC gives up its extra address again."):
            left.append("This needs to be run as administrator: %s" % " && ".join(" ".join(shlex.quote(a) for a in c)
                                                                         for c in commands))
        else:
            if st.get("firewall") and commands:
                say("  The firewall is closed again.")
            st.pop("firewall", None)
            st.pop("loop", None)
        self._forget_identities()
        if left:
            st["stopping"] = left
            self._save()
        else:
            self.state = None
            try:
                os.unlink(self.path)
                os.rmdir(self.folder)
            except OSError:
                pass
        return any(changed), left

    # -- keeping it up to date ---------------------------------------------------------
    def before_start(self):
        """Called before the servers start: follow what changed in the network since the last time, such as a new
        internet address. Problems are only reported, so your own game starts all the same."""
        if not self.on or self.net:
            return
        try:
            with self._alone():
                self._refresh()
            self.up_to_date = True
        except (AionError, OSError) as e:
            warn("Sharing with friends: %s" % e)
        if self.SECURE in listening_ports() and self.SECURE in self.public_ports():
            warn("Another program uses TCP %d, so friends won't see the in-game windows (Market, Shop...)." % self.SECURE)

    def _refresh(self):
        st, ports = self.state, self.public_ports()
        if self.ports_changed():
            raise AionError(self.NEW_PORTS)
        # A router that didn't open any port isn't asked again at every start: waiting for its answer takes seconds.
        silent = bool(st["by_hand"]) and not st["owned"]
        address, before, home = self._look_around(st.get("manual") or silent), st["address"], st.get("lan")
        self._follow_router(ports)
        self._identity(address)
        st["address"] = address
        self._write_settings(address)
        if address != before:
            st.pop("check", None)
            say(yellow("Your internet address changed.") + " Friends now need %s instead of %s." % (bold(address), before))
        if st["by_hand"] and home != self.net.lan:
            warn("This PC's address at home changed from %s to %s. If your router still sends TCP %s to the old one, change "
                 "that on its page." % (home, self.net.lan, and_list(st["by_hand"])))
        self._save()
        self._forget_identities(keep=st["identity"]["batch"])

    def _follow_router(self, ports):
        """Put back forwards the router lost, for example in a restart, and point them at this PC's current address."""
        st = self.state
        if self.router or self.net.direct:
            st["by_hand"] = self._open_router(ports)
        st.update(lan=self.net.lan, router=self.net.router_mac() or st.get("router"))
        self._save()

    def after_start(self):
        if self.up_to_date:
            say("Shared with friends: they join at %s, login port %d." % (bold(self.address), self.ports.values["login"]))

    # -- testing it --------------------------------------------------------------------
    def check(self):
        """Test the whole way in. Returns (True, False, or None if it couldn't be tested; what's wrong)."""
        with self._alone():
            if not self.on:
                raise AionError("Your server isn't shared.")
            self._assert_up()
            ok, problems = self._check()
            self.state["check"] = {"time": time.time(), "ok": ok, "problems": problems}
            self._save()
        return ok, problems

    def _assert_up(self):
        """Raises AionError if this PC itself keeps friends out."""
        if self.ports_changed():
            raise AionError(self.NEW_PORTS)
        ports, listening = [self.ports.values[n] for n in ("login", "game", "chat")], listening_ports()
        if not any(p in listening for p in ports):
            raise AionError("The servers aren't running, so nobody can join right now. Start them, then test again.")
        if not all(open_to_network(p) for p in ports):
            raise AionError("The servers are still starting, or still use their old settings. Wait until they're up, or "
                            "restart them, then test again.")

    def _check(self):
        st, ports, problems = self.state, self.public_ports(), []
        if self.SECURE in ports and not open_to_network(self.SECURE):
            problems.append("The game server didn't open TCP %d, so friends won't see the in-game windows (Market, "
                            "Shop...). Restart the servers, then test again." % self.SECURE)
            ports = [p for p in ports if p != self.SECURE]
        elif self.SECURE in ports and not self._windows_answer():
            problems.append("The in-game windows (Market, Shop...) don't answer on TCP %d. Restart the servers, then "
                            "test again." % self.SECURE)
        try:
            address = self._look_around(st.get("manual"))
            if address != st["address"]:
                return False, ["Your internet address changed from %s to %s. Share the server again to switch to it, then "
                               "give friends the new one." % (st["address"], address)] + problems
            self._follow_router(ports)
        except AionError as e:
            return False, [str(e)] + problems
        seen = ports_seen_from_outside(ports)
        for _ in range(2):
            again = [p for p in ports if seen[p] is False and p not in st["by_hand"]]
            if not again:                   # otherwise the router may just need a moment for new forwards
                break
            time.sleep(3)
            seen.update(ports_seen_from_outside(again))
        shut = [p for p in ports if seen[p] is False]
        by_hand = [p for p in shut if p in st["by_hand"]]
        if shut and self.router and not self.router.external:
            problems.append("Your router doesn't report a public internet address of its own. That usually means nobody "
                            "outside can connect, whatever it forwards: either your internet provider shares one address "
                            "between several customers (ask them for a public IPv4 address), or there's a second router "
                            "in front of it.")
        if by_hand:
            problems.append("On your router's page (usually http://%s), forward TCP %s to this PC, %s, then test again.%s"
                            % (self.net.gateway, and_list(by_hand), self.net.lan,
                               "" if st.get("manual") else
                               " Or switch on UPnP there, which lets programs open ports, and share the server again."
                               if not self.router else
                               " Remove the old forwards called %s there first." % self.mark
                               if [p for p in by_hand if p in st["owned"]] else
                               " (It was asked to do that by itself, but refused: UPnP error %d.)" % st["refused"]
                               if st.get("refused") else ""))
        shut = [p for p in shut if p not in by_hand]
        if shut:
            problems.append("TCP %s can't be reached from outside, although %s. A firewall on this PC or your internet "
                            "provider may be blocking %s." % (
                                and_list(shut), "this PC is connected directly" if self.net.direct
                                else "the router sends %s to this PC" % ("it" if len(shut) == 1 else "them"),
                                "it" if len(shut) == 1 else "them"))
        if not problems and any(seen[p] is None for p in ports):
            return None, ["portchecker.io didn't answer, so the way in from outside couldn't be tested. Test again in a "
                          "few minutes."]
        return not problems, problems

    def _windows_answer(self):
        """Whether the game server shows its in-game windows over HTTPS, with our certificate."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE      # its SHA-256 is compared instead
        conn = http.client.HTTPSConnection("127.0.0.1", self.SECURE, timeout=10)
        try:
            conn.sock = context.wrap_socket(socket.create_connection(("127.0.0.1", self.SECURE), 10))
            if hashlib.sha256(conn.sock.getpeercert(True)).hexdigest() != self.state["identity"]["fingerprint"]:
                return False
            conn.request("GET", "/market", headers={"Host": "%s:%d" % (self.state["address"], self.SECURE)})
            answer = conn.getresponse()
            return answer.status == 200 and b"Central Market" in answer.read(1 << 18)
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    # -- telling about it --------------------------------------------------------------
    def report(self, ok, problems):
        me = nice_path(SCRIPT_PATH)
        if ok is False:
            say(yellow("Your server is shared, but friends can't join yet:"))
            for line in problems:
                say("  - " + line)
            say(dim("  Share again: %s share on    Test again: %s share check    Stop sharing: %s share off" % (me, me, me)))
            return
        say(green("Friends can join now:") if ok else yellow("Your server is shared. ") + " ".join(problems))
        for line in self.how_to_join():
            say(line)
        say(dim("Keep this PC and the servers running while they play. Your internet address can change, for example when "
                "the router restarts; starting the servers again takes care of that."))

    def show(self):
        st, me = self.state, nice_path(SCRIPT_PATH)
        if not st:
            say("Your server isn't shared. To let friends join over the internet: %s share on" % me)
        elif st.get("stopping"):
            say(yellow("Your server isn't shared anymore, but not everything could be undone:"))
            for line in st["stopping"]:
                say("  - " + line)
            say("Retry with: %s share off" % me)
        elif not self.on:
            say(yellow("Sharing was interrupted while it was set up.") +
                " Finish it with '%s share on', or undo it with '%s share off'." % (me, me))
        else:
            try:
                self._assert_up()
            except AionError as e:
                self.report(False, [str(e)])
                return
            check = st.get("check")
            tested = ("Tested %s." % datetime.datetime.fromtimestamp(check["time"]).strftime("%d %b %H:%M") if check
                      else "Not tested from outside yet.")
            if check and check["ok"] is False:
                self.report(False, check["problems"])
                say(dim("  " + tested))
                return
            say(green("Your server is shared. Friends join like this:"))
            for line in self.how_to_join():
                say(line)
            say(dim("  %s Test it: %s share check    Stop sharing: %s share off" % (tested, me, me)))


# --------------------------------------------------------------------------
# Server settings (the Hub's Mods Config)
# --------------------------------------------------------------------------

class Setting:
    """One server setting. Kinds: rate (regular and premium values), int, decimal, bool, choice (one of
    `choices`), hours (hours of the day, such as 12,19), and gate: an access level where 0 means everybody has it and `off` means regular players
    don't. An int with `zero` also takes 0, which means what `zero` says, and goes in whole steps."""

    def __init__(self, name, group, label, kind, default, low=0, high=0, unit="", step=1, off="10",
                 vanilla=None, hardcore=None, hint="", key=None, choices=(), zero=None, keep=False,
                 until=None):
        self.name, self.key = name, key or "gameserver." + name
        self.group, self.label, self.kind, self.hint = group, label, kind, hint
        self.default, self.low, self.high, self.unit = default, low, high, unit
        self.step, self.off = step, off
        self.choices, self.zero = choices, zero
        self.keep = keep            # the Vanilla+ and Hardcore presets leave it as it is
        self.until = until          # replaced by this setting in repacks that have it
        self.presets = {"vanilla+": vanilla, "hardcore": hardcore}

    @property
    def switch(self):
        return self.kind in ("bool", "gate")

    def is_on(self, text):
        text = text.strip()
        if self.kind == "gate":
            return text.isdigit() and int(text) == 0
        return text.lower() == "true"

    def switched(self, on):
        if self.kind == "gate":
            return "0" if on else self.off
        return "true" if on else "false"

    def parse(self, text):
        """A checked, tidied value. Raises AionError."""
        text = text.strip()
        if self.switch:
            if self.kind == "gate" and text.isdigit():
                return str(int(text))
            on = {"true": True, "on": True, "yes": True, "false": False, "off": False, "no": False}.get(text.lower())
            if on is None:
                raise AionError("%s is on or off, not '%s'." % (self.label, text))
            return self.switched(on)
        if self.kind == "choice":
            if text.upper() not in self.choices:
                raise AionError("%s is %s, not '%s'." % (self.label, " or ".join(c.lower() for c in self.choices), text))
            return text.upper()
        if self.kind == "hours":
            hours = [h.strip() for h in text.split(",") if h.strip()]
            if not hours or not all(re.match(r"^[0-9]{1,2}$", h) and int(h) < 24 for h in hours):
                raise AionError("%s: '%s' isn't a list of hours from 0 to 23, such as 19 or 12,19." % (self.label, text))
            return ",".join(str(h) for h in sorted({int(h) for h in hours}))
        if self.zero is not None:
            if not text.isdigit() or (int(text) and (not self.low <= int(text) <= self.high or int(text) % self.step)):
                raise AionError("%s: '%s' isn't 0 (%s) or a multiple of %d between %d and %d." % (
                    self.label, text, self.zero, self.step, self.low, self.high))
            return str(int(text))
        parts = [p.strip() for p in text.split(",") if p.strip()]
        out = []
        for part in parts:
            if not re.match(r"^[0-9]*\.?[0-9]+$|^[0-9]+\.$", part) or not self.low <= float(part) <= self.high \
                    or (self.kind == "int" and not part.isdigit()):
                raise AionError("%s: '%s' isn't a %s between %g and %g." % (
                    self.label, part, "whole number" if self.kind == "int" else "number", self.low, self.high))
            out.append(str(int(part)) if self.kind == "int" else self.number(float(part)))
        if not out or (self.kind != "rate" and len(out) != 1):
            raise AionError("%s needs %s." % (self.label, "one number, or regular,premium" if self.kind == "rate"
                                              else "one number"))
        if self.kind == "rate" and len(out) == 1:
            out *= 2
        return ", ".join(out)

    @staticmethod
    def number(value):
        text = "%.2f" % value
        return text[:-1] if text.endswith("0") else text

    @staticmethod
    def choice_label(value):
        """STAR1_OFFICER as Star 1 Officer, like the Hub."""
        return re.sub(r"([A-Za-z])([0-9])", r"\1 \2", value.replace("_", " ").title())

    def tidy(self, text):
        """text in the usual form if it's valid, otherwise as it is (hand-edited files)."""
        try:
            return self.parse(text)
        except AionError:
            return text.strip()

    def show(self, text):
        if self.switch:
            return "on" if self.is_on(text) else "off"
        if self.kind == "choice":
            return text.strip().lower()
        if self.kind == "hours":
            return ", ".join("%s:00" % h.strip() for h in text.split(","))
        if self.zero is not None and text.strip() == "0":
            return self.zero
        parts = ["+" + p.strip() if self.unit == "+" else p.strip() + self.unit for p in text.split(",")]
        return parts[0] if len(set(parts)) == 1 else " / ".join(parts)


# Every setting on the Hub's Mods Config pages, with its limits, defaults and presets (0.98.30).
_S = Setting
RATE_SETTINGS = (
    _S("xp.off", "Experience and quests", "No XP at all", "bool", "false", keep=True,
       hint="Nobody gains XP: not from monsters, quests, events, PvP, gathering or crafting.\n"
            "The XP rates below are kept for when you turn this off again.", key="gameserver.rates.xp.*"),
    _S("xp.solo", "Experience and quests", "Solo XP", "rate", "1.0, 2.0", 0.1, 100, unit="x", step=0.1,
       vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="XP from monsters you fight alone.",
       key="gameserver.rates.xp.solo"),
    _S("xp.group", "Experience and quests", "Group XP", "rate", "1.0, 2.0", 0.1, 100, unit="x", step=0.1,
       vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="XP from monsters in a group or alliance.",
       key="gameserver.rates.xp.group"),
    _S("xp.quest", "Experience and quests", "Quest XP", "rate", "1.0, 2.0", 0.1, 100, unit="x", step=0.1,
       vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="XP for finishing quests.", key="gameserver.rates.xp.quest"),
    _S("kinah.quest", "Experience and quests", "Quest kinah", "rate", "5.0, 5.0", 0.1, 100, unit="x", step=0.1,
       vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="Kinah for finishing quests (1 = retail).",
       key="gameserver.rates.kinah.quest"),
    _S("drop", "Loot", "Monster drops", "rate", "1.0, 2.0", 0.1, 100, unit="x", step=0.1, vanilla="1.0, 1.0",
       hardcore="1.0, 1.0", hint="How often monsters drop items.", key="gameserver.rates.drop"),
    _S("drop.quest-items", "Loot", "Quest items per drop", "int", "2", 1, 20, vanilla="1", hardcore="1",
       hint="Quest items per drop (1 = retail).", key="gameserver.drop.quest_item_count"),
    _S("drop.level-penalty", "Loot", "Fewer drops from low-level monsters", "bool", "true", vanilla="true",
       hardcore="true", hint="Reduce drops on low-level mobs (off = full drops at 65).",
       key="gameserver.drop.level_diff_reduction.enable"),
    _S("gathering", "Gathering and crafting", "Gathering yield", "rate", "3.0, 3.0", 0.1, 50, unit="x", step=0.5,
       vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="Items per node (1.0 = retail).",
       key="gameserver.rates.gathering.count"),
    _S("skill.gathering", "Gathering and crafting", "Gathering skill XP", "rate", "3.0, 3.0", 0.1, 100, unit="x",
       step=0.1, vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="Essence/Aethertapping skill-up speed.",
       key="gameserver.rates.skill_xp.gathering"),
    _S("skill.crafting", "Gathering and crafting", "Crafting skill XP", "rate", "1.0, 2.0", 0.1, 100, unit="x",
       step=0.1, vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="How fast crafting skills go up.",
       key="gameserver.rates.skill_xp.crafting"),
    _S("ap.pvp", "Abyss Points and Divine Power", "Abyss Points from PvP", "rate", "1.0, 2.0", 0.1, 100, unit="x",
       step=0.1, vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="Abyss Points from PvP.",
       key="gameserver.rates.ap.pvp.gain"),
    _S("dp.pve", "Abyss Points and Divine Power", "Divine Power from monsters", "rate", "30.0, 30.0", 0.1, 100,
       unit="x", step=0.5, vanilla="1.0, 1.0", hardcore="1.0, 1.0", hint="DP from monsters (1.0 = retail).",
       key="gameserver.rates.dp.pve"),
    _S("dp.in-combat", "Abyss Points and Divine Power", "Divine Power on every hit in combat", "bool", "false",
       vanilla="false", hardcore="false",
       hint="Grant DP on each damaging hit during combat (off = retail kill-only DP).",
       key="gameserver.dp.pve.in_combat"),
    _S("dp.in-combat.rate", "Abyss Points and Divine Power", "In-combat Divine Power", "decimal", "1.0", 0.1, 20,
       unit="x", step=0.1, hint="All mobs (1.0 = kill DP per HP bar).",
       key="gameserver.dp.pve.in_combat.multiplier"),
    _S("dp.in-combat.boss", "Abyss Points and Divine Power", "In-combat Divine Power, elites and bosses",
       "decimal", "1.0", 0.1, 20, unit="x", step=0.1, hint="Extra for Elite/Hero/Legendary mobs.",
       key="gameserver.dp.pve.in_combat.boss_multiplier"),
    _S("enchant", "Enchanting", "Enchanting base chance", "rate", "80.0, 80.0", 1, 100, unit="%",
       vanilla="65.0, 65.0", hardcore="65.0, 65.0", hint="Base success % (65 = retail).",
       key="gameserver.rates.enchantment_stone.base_chances"),
    _S("manastone", "Enchanting", "Manastone base chance", "rate", "75.0, 75.0", 1, 100, unit="%",
       vanilla="75.0, 75.0", hardcore="75.0, 75.0", hint="Base socketing % (75 = retail).",
       key="gameserver.rates.manastone_chances"),
)
STORE_SETTINGS = (
    _S("marketplace.shop.enable", "Black Cloud Shop", "Black Cloud Shop", "bool", "true", vanilla="true",
       hardcore="false", hint="Enable in-game Black Cloud shop (/shop)."),
    _S("marketplace.price_scale_percent", "Black Cloud Shop", "Black Cloud Price %", "int", "100", 10, 10000,
       unit="%", step=10, vanilla="300", hint="Price multiplier (100 = default; max 10000)."),
    _S("central.market.enable", "Central Market", "Central Market", "bool", "true", vanilla="true",
       hardcore="true", hint="Enable account-wide Central Market window."),
    _S("central.market.price_scale_percent", "Central Market", "Central Market Price %", "int", "100", 10,
       10000, unit="%", step=10, vanilla="200", hardcore="300",
       hint="Price multiplier on restart (max 10000)."),
    _S("central.market.simulation.enabled", "Central Market", "Market Virtual Stock", "bool", "true",
       vanilla="false", hardcore="false", hint="Simulate market supply and bids."),
    _S("central.market.simulation.enhanced_max_enchant", "Central Market", "Market Max +Enchant", "int", "10",
       0, 20, unit="+", vanilla="0", hardcore="0", hint="Max pre-enchanted stock (0 = none)."),
    _S("central.market.online.enabled", "Central Market", "Cross-Repack Online Market", "bool", "false",
       hint="Buy and sell with players on other repack servers, through the repack's website."),
    _S("playerbots.merchants.enable", "Road Merchant Bots", "Road Merchant Bots", "bool", "true",
       vanilla="true", hardcore="false", hint="Travelling bot merchants open shops."),
    _S("playerbots.merchants.price.scale_percent", "Road Merchant Bots", "Road Merchant Price %", "int", "100",
       10, 10000, unit="%", step=10, vanilla="300", hardcore="500", hint="Shop price multiplier (max 10000)."),
    _S("playerbots.merchants.allow_crafted_gear", "Road Merchant Bots", "Merchant Crafted Gear", "bool",
       "true", vanilla="false", hardcore="false", hint="Allow craftable weapons & armor in stalls."),
    _S("playerbots.merchants.max_item_level", "Road Merchant Bots", "Merchant Max Item Level", "int", "65", 1,
       65, vanilla="55", hardcore="50", hint="Highest item level stocked (1-65)."),
    _S("prices.vendor.buymod", "NPC Vendors & Broker", "NPC Vendor Buy %", "int", "100", 10, 1000, unit="%",
       step=5, vanilla="100", hardcore="125", hint="NPC shop prices (100 = retail; max 1000)."),
    _S("prices.vendor.sellmod", "NPC Vendors & Broker", "NPC Vendor Sell %", "int", "20", 1, 200, unit="%",
       vanilla="20", hardcore="15", hint="Loot sell payout % (20 = retail)."),
    _S("broker.enabled", "NPC Vendors & Broker", "Classic NPC Broker", "bool", "false",
       hint="Use native Broker instead of Central Market."),
    _S("limits.enable", "NPC Vendors & Broker", "Daily Vendor Sell Cap", "bool", "false", vanilla="true",
       hardcore="true", hint="Enforce retail daily Kinah sell limit."),
)
MOD_SETTINGS = (
    _S("playerbots.enable", "World Bot Population", "Playerbots Master", "bool", "true",
       hint="Enable companions and world bots."),
    _S("playerbots.world.enable", "World Bot Population", "Independent World Bots", "bool", "true",
       hint="Autonomous questing and fighting bots."),
    _S("playerbots.population.min", "World Bot Population", "World Bot Target Min", "int", "500", 0, 3000,
       unit=" bots", step=10, hint="Minimum active bots (max 3000)."),
    _S("playerbots.population.max", "World Bot Population", "World Bot Target Max", "int", "500", 0, 3000,
       unit=" bots", step=10, hint="Maximum active bots (max 3000)."),
    _S("playerbots.wardens.enable", "Bot Careers & PvP", "Road Wardens", "bool", "true",
       hint="Road aid, escorts, and bounties."),
    _S("playerbots.economy.enable", "Bot Careers & PvP", "Bot Autonomous Economy", "bool", "true",
       hint="Market trading, crafting, and goals."),
    _S("playerbots.enhance.enabled", "Bot Careers & PvP", "Bot Auto-Enhance", "bool", "true",
       hint="Bots enchant & socket own gear."),
    _S("playerbots.pvp.enable", "Bot Careers & PvP", "Bot PvP & Faction Fights", "bool", "true",
       hint="Bots fight hostile players & bots."),
    _S("playerbots.pvp.count_like_players", "Bot Careers & PvP", "Bots Count as Players in PvP", "bool", "true",
       hint="Bots grant AP, DP, XP, bounties & quests."),
    _S("playerbots.pvp.kill_quests", "Bot Careers & PvP", "Bot Kills Count for Kill Quests", "bool", "true",
       hint="Count bot PvP kills toward kill quests."),
    _S("playerbots.pvp.rifts.enable", "Bot Careers & PvP", "Bot Rift Invasions", "bool", "true",
       hint="Bots cross rifts into enemy zones."),
    _S("playerbots.pvp.duels.enable", "Bot Careers & PvP", "Bot Duels", "bool", "true",
       hint="Bots answer and offer duels."),
    _S("playerbots.pvp.level_ranks.enable", "Bot Careers & PvP", "Varied Bot Abyss Ranks", "bool", "true",
       hint="Seed world bots across the human Abyss ladder."),
    _S("playerbots.pvp.level_ranks.max_rank", "Bot Careers & PvP", "Max Seeded Bot Rank", "choice",
       "SUPREME_COMMANDER", hint="Highest Abyss rank seeded onto new world bots.",
       choices=("GRADE1_SOLDIER", "STAR1_OFFICER", "STAR2_OFFICER", "STAR3_OFFICER", "STAR4_OFFICER",
                "STAR5_OFFICER", "GENERAL", "GREAT_GENERAL", "COMMANDER", "SUPREME_COMMANDER")),
    _S("dynamicevents.enable", "World Events & Season Pass", "Dynamic World Events", "bool", "true",
       hint="Road Warden event chains across Atreia."),
    _S("dynamicevents.meta.enable", "World Events & Season Pass", "Zone World Boss Metas", "bool", "true",
       hint="Zone assaults ending in World Bosses."),
    _S("seasonpass.enable", "World Events & Season Pass", "Season Pass (Daeva Pass)", "bool", "true",
       hardcore="false", hint="Enable Season Pass missions, tracks and rewards."),
    _S("seasonpass.price_scale_percent", "World Events & Season Pass", "Season Pass Price %", "int", "100", 10,
       10000, unit="%", step=10, vanilla="300", hint="Upgrade Kinah cost % (max 10000)."),
    _S("seasonpass.xp_rate", "World Events & Season Pass", "Season Pass XP Rate", "decimal", "1.0", 0.1, 10,
       unit="x", step=0.1, vanilla="0.75", hint="Mission XP multiplier (1.0 = default)."),
    _S("wardrobe.enable", "Account & Content Features", "Account Wardrobe", "bool", "true",
       hint="Account-wide skin & dye collection."),
    _S("boons.enable", "Account & Content Features", "Aetherfall Boons & Fame", "bool", "true",
       hardcore="false", hint="Account Fame passives & stipends."),
    _S("html.codex.enabled", "Account & Content Features", "Loot & Drop Codex", "bool", "true",
       hint="In-game drop encyclopedia (/codex)."),
    _S("poeta.journey.enable", "Account & Content Features", "Poeta Journey Intro", "bool", "true",
       hint="Optional level-10 Sanctum intro."),
    _S("custom.aion2_skills.enable", "Account & Content Features", "Aion 2 Custom Skills", "bool", "false",
       hint="Enable custom Aion 2 skills (5000..6655). Requires restart."),
)
WORLD_SETTINGS = (
    _S("mob.scaling.enable", "Open-World Mob Scaling", "Open-World Mob Scaling", "bool", "true",
       vanilla="false", hardcore="true", hint="Scale open-world mob HP and damage."),
    _S("mob.scaling.group.enable", "Open-World Mob Scaling", "World Group Scaling", "bool", "true",
       hardcore="true", hint="Scale mobs up for nearby parties."),
    _S("mob.scaling.hp_multiplier", "Open-World Mob Scaling", "World Mob HP Mult", "decimal", "2.0", 0.1, 30,
       unit="x", step=0.1, hardcore="2.0", hint="Baseline mob HP (max 30).",
       until="mob.scaling.normal.hp_multiplier"),
    _S("mob.scaling.damage_multiplier", "Open-World Mob Scaling", "World Mob DMG Mult", "decimal", "1.25", 0.1,
       10, unit="x", step=0.1, hardcore="1.25", hint="Baseline mob damage (1.0 = native).",
       until="mob.scaling.normal.damage_multiplier"),
    _S("mob.scaling.normal.enable", "Open-World: Normal & Junk Mobs", "Normal & Junk Scaling", "bool", "true", hardcore="true",
       hint="Enable scaling for JUNK and NORMAL mobs."),
    _S("mob.scaling.normal.group.enable", "Open-World: Normal & Junk Mobs", "Normal Group Scaling", "bool", "true", hardcore="true",
       hint="Scale JUNK/NORMAL mobs for nearby parties."),
    _S("mob.scaling.normal.hp_multiplier", "Open-World: Normal & Junk Mobs", "Normal HP Mult", "decimal", "2.0", 0.1, 30, unit="x",
       step=0.1, hardcore="2.0", hint="Baseline HP multiplier (max 30)."),
    _S("mob.scaling.normal.damage_multiplier", "Open-World: Normal & Junk Mobs", "Normal DMG Mult", "decimal", "1.25", 0.1, 4, unit="x",
       step=0.1, hardcore="1.25", hint="Baseline damage multiplier (max 4)."),
    _S("mob.scaling.elite.enable", "Open-World: Elite Mobs", "Elite Scaling", "bool", "true", hardcore="true",
       hint="Enable scaling for ELITE mobs."),
    _S("mob.scaling.elite.group.enable", "Open-World: Elite Mobs", "Elite Group Scaling", "bool", "true", hardcore="true",
       hint="Scale ELITE mobs for nearby parties."),
    _S("mob.scaling.elite.hp_multiplier", "Open-World: Elite Mobs", "Elite HP Mult", "decimal", "2.0", 0.1, 30, unit="x",
       step=0.1, hardcore="2.0", hint="Baseline HP multiplier (max 30)."),
    _S("mob.scaling.elite.damage_multiplier", "Open-World: Elite Mobs", "Elite DMG Mult", "decimal", "1.25", 0.1, 4, unit="x",
       step=0.1, hardcore="1.25", hint="Baseline damage multiplier (max 4)."),
    _S("mob.scaling.hero.enable", "Open-World: Hero Bosses", "Hero Scaling", "bool", "false", hardcore="false",
       hint="Enable scaling for open-world HERO bosses."),
    _S("mob.scaling.hero.group.enable", "Open-World: Hero Bosses", "Hero Group Scaling", "bool", "false", hardcore="false",
       hint="Scale open-world HERO bosses for parties."),
    _S("mob.scaling.hero.hp_multiplier", "Open-World: Hero Bosses", "Hero HP Mult", "decimal", "1.0", 0.1, 30, unit="x",
       step=0.1, hardcore="1.0", hint="Baseline HP multiplier (max 30)."),
    _S("mob.scaling.hero.damage_multiplier", "Open-World: Hero Bosses", "Hero DMG Mult", "decimal", "1.0", 0.1, 4, unit="x",
       step=0.1, hardcore="1.0", hint="Baseline damage multiplier (max 4)."),
    _S("mob.scaling.legendary.enable", "Open-World: Legendary Bosses", "Legendary Scaling", "bool", "false", hardcore="false",
       hint="Enable scaling for open-world LEGENDARY bosses."),
    _S("mob.scaling.legendary.group.enable", "Open-World: Legendary Bosses", "Legendary Group Scaling", "bool", "false", hardcore="false",
       hint="Scale open-world LEGENDARY bosses for parties."),
    _S("mob.scaling.legendary.hp_multiplier", "Open-World: Legendary Bosses", "Legendary HP Mult", "decimal", "1.0", 0.1, 30, unit="x",
       step=0.1, hardcore="1.0", hint="Baseline HP multiplier (max 30)."),
    _S("mob.scaling.legendary.damage_multiplier", "Open-World: Legendary Bosses", "Legendary DMG Mult", "decimal", "1.0", 0.1, 4, unit="x",
       step=0.1, hardcore="1.0", hint="Baseline damage multiplier (max 4)."),
    _S("dynamicevents.boss.scaling.enable", "Event & World Boss Scaling", "Event Boss Scaling", "bool", "true",
       hint="Standalone scaling for Road Warden chain bosses (exempt from World Mob Scaling)."),
    _S("dynamicevents.boss.hp_multiplier", "Event & World Boss Scaling", "Event Boss HP Mult", "decimal", "1.0", 0.1, 30,
       unit="x", step=0.1, hint="Base HP multiplier for chain bosses (max 30)."),
    _S("dynamicevents.boss.damage_multiplier", "Event & World Boss Scaling", "Event Boss DMG Mult", "decimal", "1.0", 0.1,
       6, unit="x", step=0.1, hint="Base damage multiplier for chain bosses (max 6)."),
    _S("dynamicevents.boss_hp_per_participant_percent", "Event & World Boss Scaling", "Event Boss HP % / Player", "int",
       "35", 0, 500, unit="%", step=5, hint="Extra HP % per participant beyond 1."),
    _S("dynamicevents.boss_hp_max_percent", "Event & World Boss Scaling", "Event Boss Max HP %", "int", "500", 100, 3000,
       unit="%", step=25, hint="Cap on participant HP scaling (100 = 1x)."),
    _S("dynamicevents.meta.boss.scaling.enable", "Event & World Boss Scaling", "World Boss Scaling", "bool", "true",
       hint="Standalone scaling for Zone Meta World Bosses (exempt from World Mob Scaling)."),
    _S("dynamicevents.meta.boss.hp_multiplier", "Event & World Boss Scaling", "World Boss HP Mult", "decimal", "1.0", 0.1, 30,
       unit="x", step=0.1, hint="Base HP multiplier for Zone Meta bosses (max 30)."),
    _S("dynamicevents.meta.boss.damage_multiplier", "Event & World Boss Scaling", "World Boss DMG Mult", "decimal", "1.0", 0.1,
       6, unit="x", step=0.1, hint="Base damage multiplier for Zone Meta bosses (max 6)."),
    _S("dynamicevents.meta.boss.hp_per_participant_percent", "Event & World Boss Scaling", "World Boss HP % / Player", "int",
       "35", 0, 500, unit="%", step=5, hint="Rate for Zone Meta participant scaling."),
    _S("dynamicevents.meta.boss.hp_max_percent", "Event & World Boss Scaling", "World Boss Max HP %", "int", "500", 100, 3000,
       unit="%", step=25, hint="Cap on Zone Meta participant scaling (100 = 1x)."),
    _S("instance.difficulty.hp_multiplier", "Dungeons & Instances", "Dungeon HP Multiplier", "decimal", "3.0",
       0.1, 10, unit="x", step=0.1, vanilla="1.0", hardcore="2.0", hint="Elite/boss HP (1.0 = native)."),
    _S("instance.difficulty.damage_multiplier", "Dungeons & Instances", "Dungeon DMG Multiplier", "decimal",
       "1.5", 0.1, 10, unit="x", step=0.1, vanilla="1.0", hardcore="1.25",
       hint="Elite/boss attack (1.0 = native)."),
    _S("instance.scaling.enable", "Dungeons & Instances", "Dungeon Party Downscaling", "bool", "false",
       hardcore="false", hint="Lower stats for smaller groups."),
    _S("instance.entry_limits.enable", "Dungeons & Instances", "Dungeon Entry Lockouts", "bool", "false",
       vanilla="true", hardcore="true", hint="Enforce retail entry counts."),
    _S("instance.cooldown_rate", "Dungeons & Instances", "Dungeon Cooldown Divisor", "int", "0", 0, 100,
       vanilla="1", hardcore="1", hint="0 = no cooldown, 1 = retail, 2 = half (type up to 100)."),
    _S("instance.xp_multiplier", "Dungeons & Instances", "Dungeon XP Multiplier", "decimal", "1.0", 0, 100,
       unit="x", step=0.1, hint="XP inside instances (0 = disable, 1.0 = normal; max 100)."),
    _S("dynamicevents.trigger_chance_percent", "Dynamic Events & Rifts", "Event Trigger Chance %", "int", "60",
       0, 100, unit="%", hint="Road Warden start chance (0-100)."),
    _S("dynamicevents.ambient_interval_minutes", "Dynamic Events & Rifts", "Ambient Event Minutes", "int", "6",
       0, 1440, unit=" min", hint="Minutes per map (0 = off; max 1440)."),
    _S("pvp.arenas.open_24_7", "Dynamic Events & Rifts", "PvP Arenas 24/7", "bool", "true",
       hint="Keep Solo/Chaos/Harmony/Glory arenas open 24/7 (Dredgion/BGs unchanged)."),
    _S("rift.enable", "Dynamic Events & Rifts", "Faction Rifts", "bool", "true",
       hint="Enable cross-faction invasion rifts."),
    _S("rift.always_open", "Dynamic Events & Rifts", "Rifts Always Open (24/7)", "bool", "true",
       hint="Open rifts on boot & keep non-guard rifts open."),
    _S("rift.unlimited_entries", "Dynamic Events & Rifts", "Unlimited Rift Entries", "bool", "false",
       hint="Remove per-rift player capacity cap."),
    _S("rift.duration", "Dynamic Events & Rifts", "Rift Duration", "int", "1", 1, 24, unit=" h",
       hint="Scheduled rift duration multiplier (hours)."),
    _S("rift.max_open_per_map", "Dynamic Events & Rifts", "Max Open Rifts / Map", "int", "0", 0, 10,
       hint="0 = open all rifts; 1-10 caps per map."),
    _S("rift.reopen_minutes", "Dynamic Events & Rifts", "Rift Reopen Check", "int", "5", 1, 120, unit=" min",
       hint="Interval to replace depleted 24/7 rifts."),
    _S("siege.enable", "Sieges & Fortresses", "Fortress & Artifact Sieges", "bool", "true",
       hint="Master toggle for fortress and artifact sieges."),
    _S("siege.daily.enable", "Sieges & Fortresses", "Daily Fortress Schedule", "bool", "false",
       hint="Override non-Panesterra fortress crons daily."),
    _S("siege.daily.hours", "Sieges & Fortresses", "Daily Fortress Hours", "hours", "19",
       hint="Comma-separated hours 0-23 (e.g. 19 or 12,19)."),
    _S("siege.dynamic.enable", "Sieges & Fortresses", "Dynamic GW2-Style Fortresses", "bool", "false",
       hint="Unlock fortresses by holding linked camps/artifacts."),
    _S("siege.dynamic.hold_minutes", "Sieges & Fortresses", "Dynamic Hold Time", "int", "30", 1, 240, unit=" min",
       hint="Minutes linked camps must be held to unlock."),
    _S("siege.dynamic.cooldown_minutes", "Sieges & Fortresses", "Dynamic Unlock Cooldown", "int", "120", 1, 720,
       unit=" min", step=5, hint="Cooldown between dynamic fortress unlocks."),
    _S("siege.dynamic.min_camp_ratio_percent", "Sieges & Fortresses", "Dynamic Required Camps %", "int", "100",
       1, 100, unit="%", hint="Linked artifacts/bases needed to start hold timer."),
    _S("cp.bounty.enable", "Rift-Slayer Bounty", "Rift-Slayer Bounty Marks", "bool", "true",
       hint="Mark active Conquerors on maps with AP bounties."),
    _S("cp.bounty.min_rank", "Rift-Slayer Bounty", "Min Bounty Conqueror Rank", "int", "1", 1, 3,
       hint="Minimum Conqueror rank (1-3) for marks & bonus."),
    _S("cp.bounty.map_refresh_seconds", "Rift-Slayer Bounty", "Bounty Map Refresh", "int", "8", 5, 300, unit=" s",
       hint="Map mark period; 8 s or less keeps the 10 s icons lit."),
    _S("cp.bounty.bot_alert_radius", "Rift-Slayer Bounty", "Bounty Bot Alert Radius", "int", "1500", 100, 5000,
       unit=" m", step=100, hint="Distance homeland bots seek marked Conquerors."),
    _S("cp.bounty.bot_max_hunters", "Rift-Slayer Bounty", "Max Bounty Bot Hunters", "int", "4", 0, 24,
       hint="Max bots hunting a marked Conqueror at once."),
    _S("cp.bounty.ap_bonus_percent", "Rift-Slayer Bounty", "Bounty AP Bonus %", "int", "100", 0, 500, unit="%",
       step=10, hint="Extra AP % for killing a marked Conqueror."),
)
QOL_SETTINGS = (
    _S("scrolls.buff", "Scrolls", "Buff scrolls last", "int", "5", 1, 720, unit=" min", step=5,
       hint="Running, courage, awakening, raging wind, crit strike/spell and strike/spell resist scrolls.\n"
            "Event and shop versions that already last longer are never shortened."),
    _S("scrolls.resist", "Scrolls", "Elemental and defence scrolls last", "int", "10", 1, 720, unit=" min", step=5,
       hint="Fireproof, waterproof, earthproof, windproof, defence, accuracy and evasion scrolls."),
    _S("inventory.unified", "Cube & Inventory", "Unified Inventory", "bool", "true", keep=True,
       hint="Single scrolling cube (on: 288 max, off: Legacy 126 max)."),
    _S("cube.starting_slots", "Cube & Inventory", "Starting Cube Slots", "int", "0", 27, 288, unit=" slots", step=9,
       zero="default", keep=True, hint="Unlocked at creation/login (steps of 9; default = 189, or 72 in Legacy)."),
    _S("cube.max_slots", "Cube & Inventory", "Maximum Allowed Slots", "int", "0", 27, 288, unit=" slots", step=9,
       zero="default", keep=True, hint="Cap for expansions (steps of 9; default = 288, or 126 in Legacy)."),
    _S("administration.flight.free_fly", "Flight", "Free Flight Everywhere", "gate", "0", off="1", vanilla="1",
       hardcore="1", hint="Fly anywhere (off = retail zones)."),
    _S("administration.flight.unlimited_time", "Flight", "Unlimited Flight Time", "gate", "0", off="1",
       vanilla="1", hardcore="1", hint="Timer never drains (off = retail)."),
    _S("base.flytime", "Flight", "Base Flight Time", "int", "300", 10, 3600, unit="s", step=10, vanilla="60",
       hardcore="60", hint="Default flight duration in seconds (60 = retail; type up to 3600)."),
    _S("instances.group.requirement", "Dungeon Entry Shortcuts", "Solo-Enter Group Dungeons", "gate", "0",
       vanilla="10", hardcore="10", hint="Enter group dungeons without party."),
    _S("instances.quest.requirement", "Dungeon Entry Shortcuts", "Skip Dungeon Entry Quests", "gate", "0",
       vanilla="10", hardcore="10", hint="No attunement quest required."),
    _S("instances.cooldown", "Dungeon Entry Shortcuts", "Reduced Dungeon Cooldowns", "gate", "0", vanilla="10",
       hardcore="10", hint="Membership cooldown cut for all."),
    _S("quest.stigma.slot", "Dungeon Entry Shortcuts", "Free Stigma Slot Unlocks", "gate", "0", vanilla="10",
       hardcore="10", hint="No stigma slot quests required."),
    _S("soulsickness.disable", "Gameplay, Crafting & Interface", "Disable Soul Sickness", "gate", "0",
       vanilla="10", hardcore="10", hint="No death debuff (off = retail)."),
    _S("skill.chain.disable_triggerrate", "Gameplay, Crafting & Interface", "100% Chain Skill Trigger", "bool",
       "true", vanilla="false", hardcore="false", hint="Guarantee chain triggers (off = retail)."),
    _S("items.ignore_potions_at_full_health", "Gameplay, Crafting & Interface", "Protect Potions at Full HP",
       "bool", "false", hint="Skip HP/MP potions when already full."),
    _S("items.cancel_use_on_target_change", "Gameplay, Crafting & Interface", "Cancel Item Use on Retarget",
       "bool", "true", hint="Retargeting cancels item/mount cast."),
    _S("craft.max.expert.skills", "Gameplay, Crafting & Interface", "Max Expert Crafts", "int", "2", 1, 7,
       hint="Per character (2 = retail)."),
    _S("craft.max.master.skills", "Gameplay, Crafting & Interface", "Max Master Crafts", "int", "1", 1, 7,
       hint="Per character (1 = retail)."),
    _S("hotspot.teleport.cast_time_millis", "Gameplay, Crafting & Interface", "Statue Teleport Cast", "int",
       "1000", 1, 10000, unit=" ms", step=100, hint="Cast duration (type 1-10000)."),
    _S("html.window.text.scale", "Gameplay, Crafting & Interface", "Web Window Font Scale %", "int", "100", 0,
       200, unit="%", step=5, hint="In-game web UI text (100 = default)."),
    _S("weapon.plus_fx.enable", "Weapon Enhancement Visual FX", "Weapon +X Enhancement Auras", "bool", "true",
       hint="Glow on +3 to +20 weapons and shields, and the tier in their tooltip."),
    _S("housing.pay.enable", "Housing & Rent", "House Rent", "bool", "true",
       hint="Charge recurring house rent (off = free)."),
    _S("housing.pay.period", "Housing & Rent", "House Rent Schedule", "choice", "WEEKLY",
       choices=("WEEKLY", "MONTHLY"), hint="Weekly (Monday 00:00) or monthly (the 1st, 00:00)."),
    _S("housing.pay.grace_days", "Housing & Rent", "Overdue Grace Period", "int", "14", 1, 180, unit=" days",
       hint="Days past due before an unpaid house is auctioned (14 = retail)."),
)


class ScrollTimes:
    """How long buff scrolls last. The game server has no setting for it: the time is in each scroll's
    skill, in data/static_data/skills/skill_templates.xml. When the server reads a skill twice, the last
    copy counts. So the changed skills go in a file of their own, which static_data.xml's list of skill
    files names last. (Not in skills/custom_skills: the server skips that while Aion 2 skills are off.)
    Updates don't touch that file, but they do bring back their own static_data.xml. So before each
    start the file is made again from the repack's skills, and the list names it again."""
    FILE = "aion-py-scroll-times.xml"
    IMPORT = b'"skills/skill_templates.xml,skills/custom_skills"'
    # setting -> (the skill its normal time is read from, {skill ID: its stack})
    SKILLS = {
        "scrolls.buff": (9960, {
            9957: "ITEM_SCROLL_CRITICAL_PHY", 9958: "ITEM_SCROLL_CRITICAL_MAG", 9959: "ITEM_SPEED_ATK",
            9960: "ITEM_SPEED_RUN", 9961: "ITEM_SPEED_FLY", 9965: "ITEM_SPEED_BOOSTCASTINGTIME",
            9966: "ITEM_SCROLL_CRITICAL_PHYRESIST", 9967: "ITEM_SCROLL_CRITICAL_MAGRESIST",
            10766: "ITEM_SCROLL_CRITICAL_PHY_70A", 10767: "ITEM_SCROLL_CRITICAL_MAG_70A",
            10768: "ITEM_SCROLL_CRITICAL_PHYRESIST_70A", 10769: "ITEM_SCROLL_CRITICAL_MAGRESIST_70A",
            # These last 10 minutes to an hour already.
            9943: "ITEM_SCROLL_SPEED", 10362: "ITEM_ARENA_SPEED_ATK", 10363: "ITEM_ARENA_SPEED_RUN",
            10364: "ITEM_ARENA_SPEED_BOOSTCASTINGTIME", 10460: "CASH_ITEM_SPEED_RUN", 10461: "CASH_ITEM_SPEED_ATK",
            10462: "CASH_ITEM_SPEED_BOOSTCASTINGTIME", 10463: "CASH_ITEM_SCROLL_CRITICAL_PHY",
            10464: "CASH_ITEM_SCROLL_CRITICAL_MAG", 10465: "EVENT_ITEM_SPEED_RUN", 10466: "EVENT_ITEM_SPEED_ATK",
            10467: "EVENT_ITEM_SPEED_BOOSTCASTINGTIME", 10468: "EVENT_ITEM_SCROLL_CRITICAL_PHY",
            10469: "EVENT_ITEM_SCROLL_CRITICAL_MAG", 10858: "CASH_ITEM_SPEED_RUN_01", 10859: "CASH_ITEM_SPEED_ATK_01",
            10860: "CASH_ITEM_SPEED_BOOSTCASTINGTIME_01", 10883: "CASH_ITEM_SPEED_FLY", 10884: "EVENT_ITEM_SPEED_FLY"}),
        "scrolls.resist": (9918, {
            9918: "ITEM_SCROLL_REGIST_FIRE", 9919: "ITEM_SCROLL_REGIST_WATER", 9920: "ITEM_SCROLL_REGIST_EARTH",
            9921: "ITEM_SCROLL_REGIST_AIR", 9924: "ITEM_SCROLL_DEFEND_PHYSICAL", 9925: "ITEM_SCROLL_DEFEND_MAGICAL",
            9926: "ITEM_SCROLL_ACCURACY", 9927: "ITEM_SCROLL_DODGE", 9950: "ITEM_SCROLL_REGIST_ALL",
            10365: "ITEM_IDARENA_SCROLL_REGIST_LIGHT"}),
    }

    def __init__(self, repack):
        self.data = repack.p("Server", "game-server", "data", "static_data")
        self.skills = os.path.join(self.data, "skills", "skill_templates.xml")
        self.path = os.path.join(self.data, "skills", self.FILE)
        self.list = os.path.join(self.data, "static_data.xml")
        self.linked = self.IMPORT[:-1] + b",skills/" + self.FILE.encode() + b'"'

    def _list(self):
        try:
            with open(self.list, "rb") as f:
                return f.read()
        except OSError:
            return b""

    def supported(self):
        """Whether this repack's server can read more than one skill file, as it has to here."""
        text = self._list()
        return (self.IMPORT in text or self.linked in text) and os.path.isfile(self.skills)

    def link(self, on):
        """Name the file in static_data.xml, or put that back as the repack has it."""
        text = self._list()
        new = text.replace(self.IMPORT, self.linked) if on else text.replace(self.linked, self.IMPORT)
        if new != text:
            write_bytes_atomic(self.list, new, mode=os.stat(self.list).st_mode & 0o7777)

    def _templates(self):
        """{skill ID: its XML} of the scrolls the repack has."""
        with open(self.skills, encoding="utf-8-sig", newline="") as f:
            text = f.read()
        found = {}
        for _, stacks in self.SKILLS.values():
            for skill, stack in stacks.items():
                m = re.search(r'<skill_template skill_id="%d"[^>]*>.*?</skill_template>' % skill, text, re.S)
                if m and 'stack="%s"' % stack in m.group(0).split(">", 1)[0]:
                    found[skill] = m.group(0)
        return found

    @staticmethod
    def _time(template):
        m = re.search(r'\bduration2="(\d+)"', template)
        return int(m.group(1)) if m else 0

    def normal(self):
        """{setting: minutes} as the repack has them."""
        templates = self._templates()
        return {name: str(max(1, self._time(templates[skill]) // 60000))
                for name, (skill, _) in self.SKILLS.items() if skill in templates}

    def chosen(self):
        """{setting: minutes} for the ones you changed."""
        try:
            with open(self.path, encoding="utf-8") as f:
                m = re.search(r"<!-- minutes: ([^>]*?) -->", f.read(2000))
        except (OSError, UnicodeDecodeError):
            return {}
        pairs = [p.partition("=") for p in m.group(1).split()] if m else []
        return {name: value for name, _, value in pairs if name in self.SKILLS and value.isdigit() and int(value)}

    def write(self, chosen):
        """Make the file for {setting: minutes}, or remove it if nothing differs from the repack."""
        if not chosen:
            self.link(False)            # first: the server doesn't start if a listed file is missing
            if os.path.exists(self.path):
                os.unlink(self.path)
            return
        templates, out = self._templates(), []
        for name, minutes in chosen.items():
            normal, wanted = self._time(templates.get(self.SKILLS[name][0], "")), int(minutes) * 60000
            for skill in self.SKILLS[name][1]:
                template = templates.get(skill)
                own = self._time(template) if template else 0
                if own and (wanted > own or own == normal):     # never shorten the longer versions
                    out.append(re.sub(r'\bduration2="\d+"', 'duration2="%d"' % wanted, template))
        text = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                "<!-- minutes: %s -->\n"
                "<!-- Made by aion.py (Server settings, Quality of life). Change it there, not here. -->\n"
                '<skill_data xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
                'xsi:noNamespaceSchemaLocation="../skills.xsd">\n\t%s\n</skill_data>\n'
                % (" ".join("%s=%s" % kv for kv in sorted(chosen.items())), "\n\t".join(out)))
        try:
            with open(self.path, encoding="utf-8", newline="") as f:
                same = f.read() == text
        except (OSError, UnicodeDecodeError):
            same = False
        if not same:
            write_text_atomic(self.path, text)
        self.link(True)

    def refresh(self):
        """Before the game server starts: bring the file up to date with the repack's skills."""
        chosen = self.chosen()
        if not chosen:
            self.link(False)
        elif self.supported():
            self.write(chosen)
        else:
            warn("This repack version can't change how long scrolls last, so they have their normal time.")


class ServerSettings:
    """The Hub's Mods Config. The repack's own values are in the config folders; changes go to
    config/aetherfall-mods.properties, which the game server reads last. Only the lines for these
    settings are touched, and one set back to the repack's value is switched off again with a #,
    as in the file the repack ships."""
    PAGES = (("rates", "Rates and drops", RATE_SETTINGS), ("stores", "Stores", STORE_SETTINGS),
             ("mods", "Mods and bots", MOD_SETTINGS), ("world", "World and dungeons", WORLD_SETTINGS),
             ("qol", "Quality of life", QOL_SETTINGS))
    FIELDS = tuple(f for _, _, fields in PAGES for f in fields)
    BY_NAME = {f.name: f for f in FIELDS}
    PRESETS = (("default", "The repack's own settings"), ("vanilla+", "Vanilla+"), ("hardcore", "Hardcore"))
    HEADER = "# Settings (aion.py)"
    # "No XP at all" sets all of these to 0 together. Solo alone would be wrong: the server divides the XP
    # of group dungeons by it. What they were is kept in the file as a comment.
    NO_XP, XP_KEYS = "xp.off", tuple("gameserver.rates.xp." + n for n in
                                     ("solo", "group", "quest", "gathering", "crafting", "pvp"))
    XP_RATES = ("xp.solo", "xp.group", "xp.quest")
    KEPT = "aion.py.kept."
    JAR_KEYS = {}                   # a server jar -> the keys it reads, so it's read once
    BOTS_MIN, BOTS_MAX = "playerbots.population.min", "playerbots.population.max"
    BOTS_LIMIT = "gameserver.playerbots.world.max_active"
    # Read in this order after config/administration, main and network, like the game server does.
    CUBE_MODE, CUBE_START, CUBE_MAX = "inventory.unified", "cube.starting_slots", "cube.max_slots"
    MORE_FILES = ("playerbots/playerbots", "playerbots/features", "playerbots/navigation", "playerbots/pvp",
                  "dynamic-events/dynamic-events", "playerbots/population-management", "playerbots/road-merchants",
                  "playerbots/road-wardens", "playerbots/economy", "mygs")

    def __init__(self, repack):
        self.config = repack.p("Server", "game-server", "config")
        self.path = os.path.join(self.config, "aetherfall-mods.properties")
        self.scrolls = ScrollTimes(repack)
        self.reload()

    def available(self):
        return os.path.isfile(self.path)

    def reload(self):
        base = {}
        for folder in ("administration", "main", "network"):
            for path in sorted(glob.glob(os.path.join(glob.escape(self.config), folder, "*.properties"))):
                read_props(path, base)
        for name in self.MORE_FILES:
            read_props(os.path.join(self.config, *(name + ".properties").split("/")), base)
        mods = read_props(self.path)
        self.bot_limit = base.get(self.BOTS_LIMIT, "500")
        kept, listed = {}, set()    # listed: also the ones aetherfall-mods.properties has switched off with a #
        if self.available():
            for line in PropsFile(self.path).lines:
                m = re.match(r"^\s*#?\s*([\w.\-]+)\s*=", line)
                if m:
                    listed.add(m.group(1))
                    if m.group(1).startswith(self.KEPT):
                        kept[m.group(1)[len(self.KEPT):]] = line[m.end():].strip()
        self.base = {f.name: f.tidy(base.get(f.key) or f.default) for f in self.FIELDS}
        self.values = {f.name: f.tidy(mods.get(f.key) or self.base[f.name]) for f in self.FIELDS}
        self.xp_base = {k: base.get(k, "").strip() for k in self.XP_KEYS if k in base or k in listed}
        self.xp_now = {k: (mods.get(k) or own).strip() for k, own in self.xp_base.items()}
        if self.xp_now and all(self.is_zero(v) for v in self.xp_now.values()):
            self.xp_now = {k: kept.get(k) or own for k, own in self.xp_base.items()}
            self.values[self.NO_XP] = "true"
            for name in self.XP_RATES:
                f = self.BY_NAME[name]
                self.values[name] = f.tidy(self.xp_now.get(f.key) or self.base[name])
        normal = self.scrolls.normal() if self.scrolls.supported() else {}
        self.base.update(normal)
        self.values.update(normal)
        self.values.update({name: v for name, v in self.scrolls.chosen().items() if name in normal})
        # The settings this repack version has. An update keeps the player's own config files and doesn't
        # add new keys that are switched off with a #, so ask the game server itself as well.
        listed |= self.server_keys()
        here = {f.name for f in self.FIELDS if f.key in base or f.key in listed} | set(normal)
        if self.xp_base:
            here.add(self.NO_XP)
        self.known = {f.name for f in self.FIELDS if f.name in here and f.until not in here}

    def server_keys(self):
        """The keys of these settings that the installed game server reads: they're in its config classes,
        each as a string constant (a 1, its length in two bytes, the text)."""
        found = set()
        for path in glob.glob(os.path.join(glob.escape(os.path.dirname(self.config)), "libs", "game-server*.jar")):
            try:
                st = os.stat(path)
                stamp = (path, st.st_mtime_ns, st.st_size)
                if stamp not in self.JAR_KEYS:
                    with zipfile.ZipFile(path) as jar:
                        code = b"".join(jar.read(n) for n in jar.namelist()
                                        if "/configs/" in n and n.endswith(".class"))
                    self.JAR_KEYS[stamp] = {f.key for f in self.FIELDS if b"\x01" + len(f.key).to_bytes(2, "big")
                                            + f.key.encode() in code}
                found |= self.JAR_KEYS[stamp]
            except (OSError, zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError):
                pass                        # the config files still name most of them
        return found

    @staticmethod
    def is_zero(text):
        return bool(re.match(r"^\s*0*\.?0+\s*(,\s*0*\.?0+\s*)*$", text))

    def no_xp(self, values=None):
        """Whether XP is switched off altogether."""
        return (values or self.values)[self.NO_XP] == "true"

    def preset(self, name):
        if name == "default":
            return {n: v for n, v in self.base.items() if n in self.known}
        return {f.name: self.base[f.name] if f.presets[name] is None else f.presets[name]
                for f in self.FIELDS if f.name in self.known and not f.keep}

    def cube_problem(self, values):
        """Why these cube sizes can't be used, or None."""
        unified = self.BY_NAME[self.CUBE_MODE].is_on(values[self.CUBE_MODE])
        ceiling, start = (288, 189) if unified else (126, 72)
        try:
            first, most = int(values[self.CUBE_START]) or start, int(values[self.CUBE_MAX]) or ceiling
        except ValueError:
            return None
        for name, slots in ((self.CUBE_START, first), (self.CUBE_MAX, most)):
            if slots > ceiling:
                return "%s (%d) can't be more than %d%s." % (
                    self.BY_NAME[name].label, slots, ceiling, "" if unified else " without the unified inventory")
        if first > most:
            return "%s (%d) can't be more than %s (%d)." % (
                self.BY_NAME[self.CUBE_START].label, first, self.BY_NAME[self.CUBE_MAX].label, most)
        return None

    def save(self, wanted):
        """Set some settings ({name: value}). Returns the names that changed."""
        if not self.available():
            raise AionError("This repack version has no Server/game-server/config/aetherfall-mods.properties. "
                            "Update the repack first.")
        checked = {}
        for name, value in wanted.items():
            if name not in self.known:
                raise AionError("This repack version doesn't have the setting '%s'." % name)
            # The repack's own value is always fine, even outside the Hub's limits.
            checked[name] = value if value == self.base[name] else self.BY_NAME[name].parse(value)
        after = dict(self.values, **checked)
        try:
            fewest, most = int(after[self.BOTS_MIN]), int(after[self.BOTS_MAX])
        except ValueError:
            fewest = most = 0
        if fewest > most and (self.BOTS_MIN in checked or self.BOTS_MAX in checked):
            raise AionError("%s (%d) can't be more than %s (%d)." % (
                self.BY_NAME[self.BOTS_MIN].label, fewest, self.BY_NAME[self.BOTS_MAX].label, most))
        problem = self.cube_problem(after)
        if problem and {self.CUBE_MODE, self.CUBE_START, self.CUBE_MAX} & set(checked):
            raise AionError(problem)
        before = dict(self.values)
        pf = PropsFile(self.path)
        no_xp = self.no_xp(before) or self.no_xp(after)
        if no_xp:
            self._write_xp(pf, after)
        for name, value in checked.items():
            if name == self.NO_XP or (no_xp and name in self.XP_RATES):
                continue
            if value != before[name] and name not in ScrollTimes.SKILLS:
                self._write(pf, self.BY_NAME[name].key, value, value != self.base[name])
        if after[self.BOTS_MAX] != before[self.BOTS_MAX]:
            # The world's own limit has to allow that many bots, as in the Hub.
            raised = self.bot_limit.isdigit() and most > int(self.bot_limit)
            self._write(pf, self.BOTS_LIMIT, str(most) if raised else self.bot_limit, raised)
        save_props_files([pf])
        if any(after[name] != before[name] for name in ScrollTimes.SKILLS):
            try:
                self.scrolls.write({name: after[name] for name in ScrollTimes.SKILLS
                                    if name in self.known and after[name] != self.base[name]})
            except OSError as e:
                raise AionError("Couldn't save how long scrolls last (%s)." % e)
        self.reload()
        return [f.name for f in self.FIELDS if self.values[f.name] != before[f.name]]

    def _write_xp(self, pf, after):
        """Every XP rate: 0 with the real one kept in a comment, or the real one again."""
        shown = {self.BY_NAME[name].key: name for name in self.XP_RATES}
        pf.lines = [l for l in pf.lines if not re.match(r"^\s*#\s*" + re.escape(self.KEPT), l)]
        for key, own in self.xp_base.items():
            name = shown.get(key)
            rate = after[name] if name else self.xp_now[key]
            if name and rate == self.base[name] or not rate or self.is_zero(rate):
                rate = own
            if self.no_xp(after):
                self._write(pf, key, "0, 0", True)
                if rate != own:
                    at = next(i for i, l in enumerate(pf.lines) if pf._key_re(key).match(l))
                    pf.lines.insert(at, "#%s%s = %s" % (self.KEPT, key, rate))
            else:
                self._write(pf, key, rate, rate != own)

    def _write(self, pf, key, value, active):
        """Set the key's own line, switched on or off, and drop any repeats of it."""
        line = "%s%s = %s" % ("" if active else "#", key, value)
        live = re.compile(r"^\s*" + re.escape(key) + r"\s*[=:\s]")
        off = re.compile(r"^\s*#\s*" + re.escape(key) + r"\s*=")
        at = next((i for i, l in enumerate(pf.lines) if live.match(l)), None)
        if at is None:
            at = next((i for i, l in enumerate(pf.lines) if off.match(l)), None)
        if at is not None:
            pf.lines = [line if i == at else l for i, l in enumerate(pf.lines) if i == at or not live.match(l)]
        elif active:
            pf.set(key, value, self.HEADER)



class ServerProfile:
    """Port of the Windows "Server Performance" profiles: Full (the repack's own values),
    Light and Minimal. Uses the same record, Control/server-profile.state, so the Windows
    tool and aion.py see each other's changes on a shared repack folder. On Linux the game
    server memory limit is aion.conf's game_max_heap (Windows keeps its own in an
    environment variable, which this leaves alone)."""
    STATE = "Control/server-profile.state"
    LINUX_STATE = "performance.json"        # in Server/.linux: aion.conf's heap before a profile
    HEADER = "# Server performance profile (Server Performance.cmd)"
    _B = r"Server\game-server\config\playerbots\playerbots.properties"
    _F = r"Server\game-server\config\playerbots\features.properties"
    _N = r"Server\game-server\config\playerbots\navigation.properties"
    _E = r"Server\game-server\config\playerbots\economy.properties"
    _M = r"Server\game-server\config\main\central-market-simulation.properties"
    _T = r"Server\game-server\config\main\thread.properties"
    # (file, key, label, repack default, light, minimal) - identical to the Windows tool
    SETTINGS = (
        (_B, "gameserver.playerbots.population.min", "World bots online (fewest)", "400", "80", "20"),
        (_B, "gameserver.playerbots.population.max", "World bots online (most)", "600", "150", "40"),
        (_B, "gameserver.playerbots.world.max_active", "World bots, hard limit", "1500", "250", "80"),
        (_B, "gameserver.playerbots.population.per_interval", "Bots logged in per pass", "120", "30", "10"),
        (_B, "gameserver.playerbots.population.player_presence.per_area", "Bots around each player", "120", "50", "20"),
        (_F, "gameserver.playerbots.world.detail.visible_per_human", "Fully animated bots near you", "120", "50", "25"),
        (_N, "gameserver.playerbots.navigation.max_workers", "Bot pathfinding threads", "2", "1", "1"),
        (_N, "gameserver.playerbots.navigation.budget_ms_per_second", "Bot pathfinding time (ms/s)", "500", "300", "200"),
        (_N, "gameserver.playerbots.navigation.mesh.heap_percent", "Pathfinding cache (% of memory)", "25", "20", "15"),
        (_N, "gameserver.playerbots.navigation.mesh.diagnostics", "Pathfinding diagnostics", "true", "false", "false"),
        (_E, "gameserver.playerbots.market.interval_seconds", "Bot market visits (seconds)", "900", "1800", "3600"),
        (_E, "gameserver.playerbots.worldgoals.interval_seconds", "Bot goal planning (seconds)", "900", "1800", "3600"),
        (_E, "gameserver.playerbots.professions.background_interval_seconds", "Bot crafting/gathering (seconds)", "600", "1200", "2400"),
        (_M, "gameserver.central.market.simulation.population", "Market simulation size", "3000", "1000", "500"),
        (_M, "gameserver.central.market.simulation.tick_seconds", "Market simulation step (seconds)", "5", "15", "30"),
        (_M, "gameserver.central.market.simulation.catalog_batch", "Market items per step", "2000", "500", "250"),
        (_T, "gameserver.thread.base_pool_size", "Server worker threads (0 = all cores)", "0", "6", "4"),
        (_T, "gameserver.thread.scheduled_pool_size", "Server timer threads (0 = all cores)", "0", "6", "4"),
    )
    HEAP = {"light": "3g", "minimal": "2560m"}
    NAMES = {"full": "Full (the repack's own settings)", "light": "Light", "minimal": "Minimal",
             "custom": "Custom (your own values)"}

    def __init__(self, repack, cfg):
        self.r, self.cfg = repack, cfg
        self.state_path = repack.p(*self.STATE.split("/"))
        self.linux_path = os.path.join(repack.state_dir, self.LINUX_STATE)
        self.profile = "full"
        self.originals = {}          # lower "file|key" -> (file, key, present, value)
        self.heap_line = None        # the Windows tool's own heap record, kept as it is
        self._load()

    def path(self, rel):
        return self.r.p(*rel.split("\\"))

    def _load(self):
        try:
            with open(self.state_path, encoding="utf-8-sig") as f:
                lines = f.read().splitlines()
        except OSError:
            return
        for raw in lines:
            f = raw.split("\t")
            if len(f) >= 2 and f[0] == "profile":
                self.profile = f[1]
            elif len(f) >= 5 and f[0] == "orig":
                self.originals[(f[1] + "|" + f[2]).lower()] = (f[1], f[2], f[3] == "1", f[4])
            elif len(f) >= 4 and f[0] == "heap":
                self.heap_line = raw

    def _save(self):
        if self.profile == "full" and not self.originals and self.heap_line is None:
            if os.path.exists(self.state_path):
                os.unlink(self.state_path)
            return
        out = ["# Written by Server Performance.cmd: the values your files had before a profile.",
               "# Choosing Full puts them back. Delete this file only if you restored them yourself.",
               "profile\t" + self.profile]
        for file, key, present, value in self.originals.values():
            out.append("orig\t%s\t%s\t%s\t%s" % (file, key, "1" if present else "0", value or ""))
        if self.heap_line is not None:
            out.append(self.heap_line)
        write_bytes_atomic(self.state_path, ("\r\n".join(out) + "\r\n").encode("utf-8"))

    # -- the game server memory limit (aion.conf) ---------------------------------
    def heap(self):
        return (self.cfg.get("servers.game_max_heap") or "").strip()

    def _heap_record(self):
        try:
            data = read_json(self.linux_path)
        except (OSError, ValueError):
            return None
        return data.get("heap_before") if isinstance(data, dict) and "heap_before" in data else None

    def _set_heap(self, value):
        set_or_add_config_value("game_max_heap", value, "servers")
        self.cfg["servers.game_max_heap"] = value

    # -- reading -----------------------------------------------------------------
    def current(self, setting):
        path = self.path(setting[0])
        return PropsFile(path).get(setting[1]) if os.path.exists(path) else None

    def settings_profile(self):
        """Which profile the .properties files match, ignoring the memory limit."""
        light = minimal = full = True
        for s in self.SETTINGS:
            if not os.path.exists(self.path(s[0])):
                continue
            v = self.current(s)
            light &= v == s[4]
            minimal &= v == s[5]
            o = self.originals.get((s[0] + "|" + s[1]).lower())
            full &= (v == (o[3] if o[2] else None)) if o else (v is None or v == s[3])
        return "light" if light else "minimal" if minimal else "full" if full else "custom"

    MODS_FILE = r"Server\game-server\config\aetherfall-mods.properties"

    def overrides(self):
        """Profile settings that aetherfall-mods.properties (0.98.19+, loaded last by the game
        server, edited by the Hub's Mods Config) sets itself: those win over the profile."""
        path = self.path(self.MODS_FILE)
        if not os.path.exists(path):
            return []
        mods = PropsFile(path)
        found = []
        for s in self.SETTINGS:
            v = mods.get(s[1])
            if v is not None:
                found.append((s[2], v))
        return found

    def detect(self):
        props = self.settings_profile()
        heap, before = self.heap(), self._heap_record()
        if props in self.HEAP:
            return props if heap.lower() == self.HEAP[props] else "custom"
        if props == "full":
            return "full" if before is None or heap == before else "custom"
        return "custom"

    def describe_heap(self):
        heap = self.heap()
        if not heap:
            return "the repack's default (25%% of RAM, %.1f GB here)" % (total_memory_bytes() / 4.0 / (1 << 30))
        m = re.match(r"^(\d+)([mMgG])$", heap)
        if not m:
            return heap
        gb = float(m.group(1)) if m.group(2).lower() == "g" else float(m.group(1)) / 1024.0
        return ("%.1f" % gb).rstrip("0").rstrip(".") + " GB"

    # -- applying ----------------------------------------------------------------
    def apply(self, target):
        if target == "full":
            if not self.originals and self._heap_record() is None:
                self.profile = "full"
                self._save()
                return 0
            changed = self._restore()
            self.profile = "full"
            self._save()
            return changed
        files, changed = {}, 0
        for s in self.SETTINGS:
            path = self.path(s[0])
            if not os.path.exists(path):
                say(dim("  (skipped %s: not in this version of the repack)" % s[0].replace("\\", "/")))
                continue
            pf = files.get(path) or files.setdefault(path, PropsFile(path))
            cur = pf.get(s[1])
            ident = (s[0] + "|" + s[1]).lower()
            if ident not in self.originals:
                self.originals[ident] = (s[0], s[1], cur is not None, cur)
            want = s[4] if target == "light" else s[5]
            if cur != want:
                pf.set(s[1], want, self.HEADER)
                changed += 1
        self.profile = target
        self._save()                      # remember the originals before touching any file
        for pf in files.values():
            pf.save_if_changed()
        if self._heap_record() is None:
            self.r.ensure_state_dirs()
            write_text_atomic(self.linux_path, json.dumps({"heap_before": self.heap()}) + "\n")
        self._set_heap(self.HEAP[target])
        return changed

    def _restore(self):
        files, changed = {}, 0
        for file, key, present, value in self.originals.values():
            path = self.path(file)
            if not os.path.exists(path):
                continue
            pf = files.get(path) or files.setdefault(path, PropsFile(path))
            if present:
                pf.set(key, value, self.HEADER)
            else:
                pf.remove(key, self.HEADER)
        for pf in files.values():
            changed += pf.save_if_changed()
        self.originals.clear()
        before = self._heap_record()
        if before is not None:
            self._set_heap(before)
            os.unlink(self.linux_path)
        return changed


class DiskWrites:
    """Port of the Windows tool's "Fewer disk writes" switch, with the same files: a guard in
    Control/Start-Database.ps1 that adds Control/database-extra.ini to the database settings,
    and the game server's four busiest optional logs switched off (their old values are kept
    in Control/disk-writes-logs.txt). aion.py adds database-extra.ini to its own MariaDB
    settings whenever that guard is there, so the switch works the same on both systems."""
    MARKER = "# Aetherfall Settings (Server Performance tool): extra database settings."
    END = "# End of Aetherfall Settings database change."
    ANCHOR = "Write-DatabaseFile $iniPath $ini"
    QUIET = ("gameserver.log.audit", "gameserver.log.chats.general", "gameserver.log.item", "gameserver.log.auction")
    EXTRA = ("# Written by Aetherfall Settings (\"Fewer disk writes\"). Untick it there to go back.\r\n"
             "# Write the database log to disk once a second instead of after every save.\r\n"
             "innodb_flush_log_at_trx_commit=2\r\n"
             "# A bigger cache, so busy rows are written out less often (the repack uses 128M).\r\n"
             "innodb_buffer_pool_size=256M\r\n"
             "# SSDs don't benefit from writing neighbouring pages together.\r\n"
             "innodb_flush_neighbors=0\r\n")

    def __init__(self, repack):
        self.r = repack
        self.script = repack.p("Control", "Start-Database.ps1")
        self.extra = repack.p("Control", "database-extra.ini")
        self.logs = repack.p("Server", "game-server", "config", "main", "logging.properties")
        self.saved = repack.p("Control", "disk-writes-logs.txt")

    def _script_text(self):
        with open(self.script, "rb") as f:
            raw = f.read()
        skip = 3 if raw.startswith(b"\xef\xbb\xbf") else 0
        return raw[:skip], raw[skip:].decode("utf-8")

    def guarded(self):
        try:
            text = self._script_text()[1]
        except (OSError, UnicodeDecodeError):
            return False
        return self.MARKER in text and self.END in text

    def extra_settings(self):
        """The database-extra.ini lines the Windows start script would add, or []."""
        if not self.guarded() or not os.path.exists(self.extra):
            return []
        with open(self.extra, encoding="utf-8-sig", errors="replace") as f:
            return [l.strip() for l in f if l.strip() and not l.strip().startswith(("#", ";"))]

    @staticmethod
    def _prop(text, key):
        m = re.search(r"(?m)^[ \t]*%s[ \t]*[=:][ \t]*([^\r\n]*)" % re.escape(key), text)
        return m.group(1) if m else None

    @staticmethod
    def _set_prop(text, key, value):
        rx = re.compile(r"(?m)^([ \t]*%s[ \t]*[=:][ \t]*)[^\r\n]*" % re.escape(key))
        if rx.search(text):
            return rx.sub(lambda m: m.group(1) + value, text, count=1)
        nl = "\r\n" if "\r\n" in text else "\n"
        return text + ("" if text.endswith("\n") else nl) + "%s = %s%s" % (key, value, nl)

    def _read_logs(self):
        with open(self.logs, encoding="utf-8-sig") as f:
            return f.read()

    def state(self):
        if not os.path.exists(self.script) or not os.path.exists(self.logs):
            return "n/a"
        try:
            text = self._script_text()[1]
        except (OSError, UnicodeDecodeError):
            return "n/a"
        guarded = self.MARKER in text and self.END in text
        if not guarded and self.ANCHOR not in text:
            return "n/a"
        logs = self._read_logs()
        quiet = all((self._prop(logs, k) or "").strip().lower() == "false" for k in self.QUIET)
        return "on" if guarded and os.path.exists(self.extra) and quiet else "off"

    def _write_script(self, bom, text):
        write_bytes_atomic(self.script, bom + text.encode("utf-8"))

    def on(self):
        if self.state() == "n/a":
            raise AionError("This repack version's database start script isn't one aion.py knows "
                            "(Control/Start-Database.ps1).")
        bom, text = self._script_text()
        if self.MARKER not in text:
            nl = "\r\n" if "\r\n" in text else "\n"
            at = text.index(self.ANCHOR)
            at = text.rfind("\n", 0, max(0, at)) + 1          # start of that line
            block = (self.MARKER + nl +
                     "$aetherfallExtra = Join-Path $PSScriptRoot 'database-extra.ini'" + nl +
                     "if (Test-Path -LiteralPath $aetherfallExtra) { $ini += [IO.File]::ReadAllText($aetherfallExtra) }"
                     + nl + self.END + nl)
            self._write_script(bom, text[:at] + block + text[at:])
        write_bytes_atomic(self.extra, self.EXTRA.encode("utf-8"))
        logs = self._read_logs()
        if not os.path.exists(self.saved):
            saved = "".join("%s=%s\r\n" % (k, self._prop(logs, k) or "") for k in self.QUIET)
            write_bytes_atomic(self.saved, saved.encode("utf-8"))
        for k in self.QUIET:
            logs = self._set_prop(logs, k, "false")
        write_bytes_atomic(self.logs, logs.encode("utf-8"))
        set_mod_switch_choice(self.r, "disk-writes", "on")

    def off(self):
        if self.state() == "n/a":
            raise AionError("This repack version's database start script isn't one aion.py knows "
                            "(Control/Start-Database.ps1).")
        bom, text = self._script_text()
        start = text.find(self.MARKER)
        if start >= 0:
            end = text.find(self.END, start)
            if end < 0:
                raise AionError("Control/Start-Database.ps1 has an incomplete change in it. "
                                "Run 'aion-py verify --repair' to restore it.")
            end += len(self.END)
            if text[end:end + 1] == "\r":
                end += 1
            if text[end:end + 1] == "\n":
                end += 1
            self._write_script(bom, text[:start] + text[end:])
        if os.path.exists(self.extra):
            os.unlink(self.extra)
        original = {}
        if os.path.exists(self.saved):
            with open(self.saved, encoding="utf-8-sig") as f:
                for line in f.read().splitlines():
                    if "=" in line and line.index("=") > 0:
                        k, v = line.split("=", 1)
                        original[k] = v
        logs = self._read_logs()
        for k in self.QUIET:
            v = (original.get(k) or "").strip() or "true"     # the repack ships all four switched on
            logs = self._set_prop(logs, k, v)
        write_bytes_atomic(self.logs, logs.encode("utf-8"))
        if os.path.exists(self.saved):
            os.unlink(self.saved)
        set_mod_switch_choice(self.r, "disk-writes", "off")


def mod_switch_choice(repack, key):
    """What you last chose for a switch (Control/mod-switches.state), or None."""
    path = repack.p("Control", "mod-switches.state")
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for line in f.read().splitlines():
                if "=" in line and line.index("=") > 0:
                    k, v = line.split("=", 1)
                    if k.strip() == key:
                        return v.strip()
    except OSError:
        pass
    return None


def set_mod_switch_choice(repack, key, value):
    """Record a switch in Control/mod-switches.state, like the Windows tool, so its
    'an update undid this' reminder knows what you chose."""
    path = repack.p("Control", "mod-switches.state")
    chosen = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for line in f.read().splitlines():
                if "=" in line and line.index("=") > 0:
                    k, v = line.split("=", 1)
                    chosen[k.strip()] = v.strip()
    chosen[key] = value
    text = "# Mod switches chosen in Server Performance.cmd\r\n" + "".join("%s=%s\r\n" % kv for kv in chosen.items())
    write_bytes_atomic(path, text.encode("utf-8"))


class ItemMail:
    """Writes a letter with one attached item straight into the game database, the same way the
    Windows "Item Mail" window does. Only while the game server is stopped: it hands out object
    IDs from a list it builds when it starts, so an ID written while it runs could be reused."""

    KINAH = 182400001
    MAILBOX_LIMIT = 100
    SENDER, TITLE, TEXT = "Aetherfall", "Item delivery", "Sent with Aetherfall Item Mail."
    # The game server builds its list of used object IDs from these tables when it starts.
    ID_COLUMNS = (("players", "id"), ("playerbot_roster", "player_id"), ("inventory", "item_unique_id"),
                  ("player_registered_items", "item_unique_id"), ("legions", "id"), ("mail", "mail_unique_id"),
                  ("guides", "guide_id"), ("houses", "id"), ("player_pets", "id"))

    def __init__(self, repack, db):
        self.r, self.db = repack, db

    @staticmethod
    def utf8(text):
        return "CONVERT(0x%s USING utf8mb4)" % text.encode("utf-8").hex()

    def item_files(self):
        """The files the game server reads item definitions from, as listed in static_data.xml
        (0.98.16 added items/custom_skill_items next to items/item_templates.xml)."""
        base = self.r.p("Server", "game-server", "data", "static_data")
        files = []
        try:
            for imp in ET.parse(os.path.join(base, "static_data.xml")).iter("import"):
                spec = imp.get("file") or ""
                if "item_templates.xml" not in spec:
                    continue
                for part in spec.split(","):
                    path = os.path.join(base, *[x for x in part.strip().split("/") if x])
                    if os.path.isdir(path):
                        for d, dirs, names in os.walk(path):
                            dirs.sort()
                            files += [os.path.join(d, n) for n in sorted(names) if n.lower().endswith(".xml")]
                    elif os.path.isfile(path):
                        files.append(path)
                break
        except (OSError, ET.ParseError):
            pass
        fallback = os.path.join(base, "items", "item_templates.xml")
        return files or ([fallback] if os.path.isfile(fallback) else [])

    @staticmethod
    def _item(el, item_id):
        def num(name, fallback):
            try:
                return int(el.get(name, fallback))
            except ValueError:
                return fallback
        rnd_count = num("rnd_count", -1)
        bonuses = any(num(a, 0) for a in ("max_enchant_bonus", "option_slot_bonus", "rnd_bonus"))
        return {
            "id": item_id, "name": el.get("name") or "item %s" % item_id,
            "max_stack": max(1, num("max_stack_count", 1)), "expire_minutes": num("expire_time", 0),
            "activation_count": num("activate_count", 0), "amplified": num("enchant_type", 0) == 1,
            # The game server marks equipment with random bonuses as "not identified yet".
            "can_tune": bonuses if rnd_count == -1 else rnd_count != 0,
            "level": num("level", 0), "quality": (el.get("quality") or "").lower(),
        }

    def _templates(self):
        files = self.item_files()
        if not files:
            raise AionError("The game server's item list is missing (Server/game-server/data/static_data/items).")
        for path in files:
            for _, el in ET.iterparse(path, events=("end",)):
                if el.tag == "item_template":
                    yield el
                    el.clear()

    def find_item(self, item_id):
        """The item's definition from the game server's own item lists."""
        want = str(item_id)
        for el in self._templates():
            if el.get("id") == want:
                return self._item(el, item_id)
        raise AionError("There's no item with ID %s in this repack's item list." % want)

    def all_items(self):
        """Every item, by ID (the first definition wins, as with find_item). About 2 seconds."""
        items = {}
        for el in self._templates():
            try:
                item_id = int(el.get("id"))
            except (TypeError, ValueError):
                continue
            if item_id not in items:
                items[item_id] = self._item(el, item_id)
        return items

    def characters(self):
        """Characters that aren't world bots, with how many letters each mailbox holds."""
        tables = set(t.strip().lower() for t in self.db.query(
            "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA='aetherfall_gs'").splitlines())
        if not {"players", "mail"} <= tables:
            return []
        bots = (" AND p.id NOT IN (SELECT player_id FROM aetherfall_gs.playerbot_roster)"
                if "playerbot_roster" in tables else "")
        rows = self.db.query(
            "SELECT HEX(CONVERT(p.name USING utf8mb4)), (SELECT COUNT(*) FROM aetherfall_gs.mail m "
            "WHERE m.mail_recipient_id = p.id) FROM aetherfall_gs.players p WHERE p.deletion_date IS NULL%s "
            "ORDER BY p.name LIMIT 500" % bots)
        out = []
        for line in rows.splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[1].strip().isdigit():
                try:
                    out.append((bytes.fromhex(parts[0]).decode("utf-8"), int(parts[1])))
                except ValueError:
                    continue
        return out

    def find_character(self, name):
        name = (name or "").strip()
        if not name or len(name) > 50:
            raise AionError("Type the character's name.")
        collation = self.db.query("SELECT COLLATION_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA='aetherfall_gs' "
                                  "AND TABLE_NAME='players' AND COLUMN_NAME='name'").strip()
        if not re.match(r"^[A-Za-z0-9_]+$", collation):
            raise AionError("The game database doesn't have the tables this command expects. Nothing was sent.")
        rows = self.db.query(
            "SELECT p.id, HEX(CONVERT(p.name USING utf8mb4)), (SELECT COUNT(*) FROM aetherfall_gs.mail m WHERE m.mail_recipient_id = p.id) "
            "FROM aetherfall_gs.players p WHERE p.name = %s COLLATE %s AND p.deletion_date IS NULL" % (self.utf8(name), collation))
        lines = [l for l in rows.splitlines() if l.strip()]
        if not lines:
            raise AionError("There's no character called \"%s\". Check the spelling." % name)
        if len(lines) > 1:
            raise AionError("More than one character matches \"%s\". Nothing was sent." % name)
        pid, hexname, letters = lines[0].split("\t")
        return int(pid), bytes.fromhex(hexname).decode("utf-8"), int(letters)

    def next_free_id(self):
        tables = set(t.strip().lower() for t in self.db.query(
            "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA='aetherfall_gs'").splitlines())
        if not {"mail", "inventory", "players"} <= tables:
            raise AionError("The game database doesn't have the mail tables this command expects. Nothing was sent.")
        parts = ["(SELECT COALESCE(MAX(`%s`), 0) FROM aetherfall_gs.`%s`)" % (col, table)
                 for table, col in self.ID_COLUMNS if table in tables]
        top = self.db.query_int("SELECT GREATEST(%s)" % ", ".join(parts))
        if top + 2 >= 2 ** 31 - 1:
            raise AionError("No free object IDs left. Nothing was sent.")
        return top + 1

    def send(self, character, item, count):
        pid, name, letters = self.find_character(character)
        if letters >= self.MAILBOX_LIMIT:
            raise AionError("%s's mailbox is full (%d letters). Empty it in game first." % (name, self.MAILBOX_LIMIT))
        kinah = item["id"] == self.KINAH
        note = ""
        if not kinah and count > item["max_stack"]:
            note = " (capped at the item's stack size of %d)" % item["max_stack"]
            count = item["max_stack"]
        item_obj = self.next_free_id()
        mail_obj = item_obj + 1
        sql = ["START TRANSACTION;"]
        if not kinah:
            expire = ("UNIX_TIMESTAMP() + %d - 1" % (item["expire_minutes"] * 60)) if item["expire_minutes"] else "0"
            sql.append("INSERT INTO aetherfall_gs.inventory (item_unique_id, item_id, item_count, item_owner, item_location, slot, "
                       "is_equipped, expire_time, activation_count, tune_count, is_amplified) VALUES "
                       "(%d, %d, %d, %d, 127, 0, 0, %s, %d, %d, %d);" % (
                           item_obj, item["id"], count, pid, expire, item["activation_count"],
                           -1 if item["can_tune"] else 0, 1 if item["amplified"] else 0))
        sql.append("INSERT INTO aetherfall_gs.mail (mail_unique_id, mail_recipient_id, sender_name, mail_title, mail_message, unread, "
                   "attached_item_id, attached_kinah_count, express, recieved_time) VALUES "
                   "(%d, %d, %s, %s, %s, 1, %d, %d, 0, NOW());" % (
                       mail_obj, pid, self.utf8(self.SENDER), self.utf8(self.TITLE), self.utf8(self.TEXT),
                       0 if kinah else item_obj, count if kinah else 0))
        sql.append("UPDATE aetherfall_gs.players SET mailbox_letters = (SELECT COUNT(*) FROM aetherfall_gs.mail "
                   "WHERE mail_recipient_id = %d) WHERE id = %d;" % (pid, pid))
        sql.append("COMMIT;")
        self.db.query("\n".join(sql))
        check = "SELECT COUNT(*) FROM aetherfall_gs.mail WHERE mail_unique_id = %d" % mail_obj
        if not kinah:
            check += " AND attached_item_id = %d" % item_obj
        if self.db.query_int(check) != 1:
            raise AionError("The database didn't confirm the letter.")
        return "Sent %s x %s to %s%s." % ("{:,}".format(count), item["name"], name, note)


def cmd_mail_item(ctx):
    servers, db = ctx.servers(), ctx.db()
    if "game-server" in servers.running() or ServerPorts(ctx.repack).values["game"] in listening_ports():
        raise AionError("The game server is running. Quit the game, then run: %s stop --keep-db" % nice_path(SCRIPT_PATH))
    if ctx.args.count < 1:
        raise AionError("The amount must be at least 1.")
    mail = ItemMail(ctx.repack, db)
    item = mail.find_item(ctx.args.item_id)
    stack = " (sent as kinah)" if item["id"] == ItemMail.KINAH else (
        " (stacks up to %d)" % item["max_stack"] if item["max_stack"] > 1 else "")
    say("Item %d: %s%s" % (item["id"], bold(item["name"]), stack))
    started = db.ensure_running()
    db.assert_own()
    if not ctx.args.yes and not ask_yes_no("Send %s x %s to %s?" % ("{:,}".format(ctx.args.count), item["name"], ctx.args.character)):
        say("Nothing was sent.")
        return
    say(green(mail.send(ctx.args.character, item, ctx.args.count)))
    say("Start the servers (%s play), then open the mailbox in any town." % nice_path(SCRIPT_PATH)
        + (dim("  The database was started for this and is still running.") if started else ""))


def cmd_db(ctx):
    db = ctx.db()
    db.assert_own()
    ctx.runtime.db_client(["--defaults-extra-file=" + db.client_cnf, "--default-character-set=utf8mb4"],
                          interactive=True)


def cmd_prepare_client(ctx):
    say(ctx.client().prepare())


def cmd_hd_textures(ctx):
    try:
        win_client = ctx.client().windows_client_path()
    except Exception:
        win_client = None
    hd = HDTextures(ctx.repack, win_client)
    if not hd.available():
        raise AionError("This repack version has no HD texture component (Client/Mods/HDTextures/component.json).")
    latest = hd.latest()
    state = hd.state() or {}
    action = ctx.args.action
    if action == "status":
        if state.get("enabled"):
            say("HD world textures are on (pack %s)." % state.get("assetVersion"))
            hd.run("verify")
        else:
            say("Standard world textures are active.")
            found = hd.find_zip(latest)
            say("HD pack: %s (%s)" % (latest.get("archiveFile"), human_bytes(int(latest.get("archiveBytes") or 0))))
            if found:
                say("Found it at %s. Install it with: %s hd-textures on" % (found, nice_path(SCRIPT_PATH)))
            else:
                say("Download it in your browser from:\n  %s" % latest.get("downloadUrl"))
                say("Then run: %s hd-textures on ~/Downloads/%s" % (nice_path(SCRIPT_PATH), latest.get("archiveFile")))
        return
    if action == "off":
        hd.run("disable")
        return
    archive = ctx.args.zip or hd.find_zip(latest)
    if not archive:
        raise AionError("Couldn't find %s. Download it in your browser from:\n  %s\nthen run: %s hd-textures on <path to the ZIP>"
                        % (latest.get("archiveFile"), latest.get("downloadUrl"), nice_path(SCRIPT_PATH)))
    hd.run("enable", archive)
    say("Keep the ZIP if you want to switch HD on again later without downloading it.")


def cmd_glamour_skin(ctx):
    glamour = GlamourSkin(ctx.repack)
    action = ctx.args.action
    if action == "off":
        glamour.off()
    elif action == "on":
        glamour.on()
    else:
        result = glamour.status()
        if result is None:
            raise AionError("This repack has no Glamour skin record (Client/Mods/InstalledMods.json).")
        counts, total = result
        if counts["glamour"] == total:
            say("Glamour skin is on (%d character texture files)." % total)
        elif counts["glamour"] == 0:
            say("Glamour skin is off: the %d character texture files are the originals." % total)
        else:
            say("Glamour skin is partly on: %d of %d files. Run '%s glamour-skin off' or 'on' to make it consistent."
                % (counts["glamour"], total, nice_path(SCRIPT_PATH)))


def cmd_reshade(ctx):
    client = ctx.client()
    effects = PostEffects(ctx.repack)
    action = ctx.args.action
    if action != "status":
        mode = RESHADE_MODES.get(action, "off")
        if not effects.available(mode):
            raise AionError("This repack version has no ReShade shaders (Client/Mods/GraphicsOverhaul/PostFX/Shaders).")
        set_or_add_config_value("reshade", mode, "client")
        ctx.cfg["client.reshade"] = mode
        if ctx.args.strength is not None:
            if not 0.0 <= ctx.args.strength <= 1.0:
                raise AionError("The strength goes from 0 (gentlest) to 1 (sharpest).")
            value = ("%.2f" % ctx.args.strength).rstrip("0").rstrip(".") or "0"
            set_or_add_config_value("reshade_sharpness", value, "client")
            ctx.cfg["client.reshade_sharpness"] = value
    mode = client.reshade_mode()
    if mode != "off":
        effects.config_for(mode, client.reshade_strength())
    say("ReShade effects: %s" % (green(RESHADE_NAMES[mode]) if mode != "off" else "off"))
    if mode == "on":
        say("  SMAA anti-aliasing, then the repack's light/colour and fine detail shaders, through vkBasalt.")
    elif mode == "sharpen":
        say("  AMD FSR 1's sharpening (RCAS) and nothing else, at strength %s (0 = gentlest, 1 = sharpest)."
            % client.reshade_strength())
        say(dim("  Change it with: %s reshade sharpen 0.6" % nice_path(SCRIPT_PATH)))
    elif mode == "custom":
        say("  Your own vkBasalt settings: %s" % nice_path(effects.custom_conf))
        say(dim("  aion.py never changes that file. It starts with FSR sharpening; edit it to add or swap effects."))
    if mode != "off":
        say("  Scroll Lock switches them off and on in game.")
        if not vkbasalt_installed():
            warn("vkBasalt isn't installed yet. Install it from the AUR: paru -S vkbasalt")
        if action != "status":
            say("They apply the next time the game starts.")


def cmd_renderer(ctx):
    choice = ctx.args.choice
    if choice != "status":
        set_or_add_config_value("renderer", choice, "client")
        ctx.cfg["client.renderer"] = choice
    client = ctx.client()
    if client.renderer() == "wined3d":
        say("Direct3D 9: " + green("wined3d") + ", Wine's own translation through OpenGL.")
        say(dim("  A fallback for graphics glitches; slower than DXVK, and ReShade effects don't work with it."))
    else:
        say("Direct3D 9: " + green("DXVK") + ", through Vulkan.")
        if client.amd_fix():
            say("  The AMD graphics chip is reported to the game as NVIDIA ('amd_fix = off' in aion.conf turns that off).")
    if choice != "status":
        say("It applies the next time the game starts.")


def ensure_legacy_d3dx9(client):
    """Install Microsoft's d3dx9_31.dll into the prefix when it isn't there (see LEGACY_D3DX9).
    Returns True when it's in place afterwards."""
    if client.shader_compiler() != "microsoft":
        return False
    state = prefix_has_microsoft_dll(client.prefix, LEGACY_D3DX9)
    if state is None:
        return False            # Proton creates the prefix on the first start; done on the next one
    if state:
        return True
    if prefix_processes(client.prefix):
        warn(LEGACY_D3DX9_ADVICE % nice_path(SCRIPT_PATH))
        return False
    say("Installing Microsoft's %s.dll into the Wine prefix, which some ground and shadow shaders need "
        "(once; downloads Microsoft's DirectX package, about 100 MB)..." % LEGACY_D3DX9)
    try:
        code = client.winetricks([LEGACY_D3DX9])
    except OSError as e:
        code = str(e)
    if code == 0 and prefix_has_microsoft_dll(client.prefix, LEGACY_D3DX9):
        say(green("Installed %s.dll." % LEGACY_D3DX9))
        return True
    warn("Couldn't install it (winetricks: %s). " % code + LEGACY_D3DX9_ADVICE % nice_path(SCRIPT_PATH))
    return False


def describe_shader_setup(client):
    who = "Microsoft's compiler" if client.shader_compiler() == "microsoft" else "Wine's compiler"
    gpu = client.reported_gpu()
    return who + {"nvidia": " for an NVIDIA card", "amd": " for an AMD chip"}.get(gpu, "")


def cmd_shaders(ctx):
    choice = ctx.args.choice
    if choice in ("microsoft", "wine"):
        set_or_add_config_value("shader_compiler", choice, "client")
        ctx.cfg["client.shader_compiler"] = choice
    client = ctx.client()
    cache = ShaderCache(client)
    if choice == "rebuild":
        if find_aion_clients():
            raise AionError("Close the game first; it keeps the shader cache open.")
        moved = cache.reset()
        say(green("Cleared the shader cache") + " (%d shader%s, backed up to %s)."
            % (moved, "" if moved == 1 else "s", nice_path(cache.backup)) if moved else "The shader cache is already empty.")
        say("The game rebuilds it as you play; the first visit to each area can stutter briefly.")
    if client.shader_compiler() == "microsoft":
        say("Shader compiler: " + green("Microsoft's") + " (the game's own Client/bin64/%s.dll, as on Windows)."
            % GAME_D3DX9)
        legacy = prefix_has_microsoft_dll(client.prefix, LEGACY_D3DX9) if client.prefix else None
        if legacy:
            say("  Pixel Shader 1.x shaders: " + green("Microsoft's") + " %s.dll in the Wine prefix." % LEGACY_D3DX9)
        elif legacy is False:
            warn(LEGACY_D3DX9_ADVICE % nice_path(SCRIPT_PATH) + " ('play' installs it by itself.)")
    else:
        say("Shader compiler: " + green("Wine's") + " built-in %s." % GAME_D3DX9)
        if client.shader_compiler_wanted() == "microsoft":
            warn("Client/bin64/%s.dll is missing, so Wine's is used. Check the install with: %s verify"
                 % (GAME_D3DX9, nice_path(SCRIPT_PATH)))
    model = game_setting(client.r.p("Client"), "r_ShaderModel")
    if model:
        say("Shader model the game uses: %s (r_ShaderModel in Client/system.cfg or system.ovr)." % model)
    say("Shader cache: %d compiled shaders in Client/Shaders/Cache." % cache.count())
    if choice != "rebuild" and cache.pending():
        say("  It's cleared when the game next starts, so it's rebuilt with %s." % describe_shader_setup(client))


def warn_if_servers_running(ctx):
    try:
        if ctx.servers().running():
            warn("The servers are running. This applies after you restart them: %s stop, then %s play"
                 % (nice_path(SCRIPT_PATH), nice_path(SCRIPT_PATH)))
    except AionError:
        pass


def name_value_pairs(values, known, example):
    """['drop=2', ...] as {'drop': '2'}, for names in known."""
    out = {}
    for text in values:
        name, eq, value = text.partition("=")
        name = name.strip().lower()
        if not eq or not value.strip():
            raise AionError("Write it as name=value, e.g. %s (not '%s')." % (example, text))
        if name not in known:
            raise AionError("Unknown name '%s'. Choose from: %s." % (name, ", ".join(known)))
        out[name] = value.strip()
    return out


def cmd_settings(ctx, command="settings", only=None):
    """'settings' has every page; 'rates' is the rates page on its own."""
    data, action, given = ServerSettings(ctx.repack), ctx.args.action, ctx.args.values
    me, example = "%s %s" % (nice_path(SCRIPT_PATH), command), "xp.solo=3 drop=2,4"
    pages = [p for p in ServerSettings.PAGES if only in (None, p[0])]
    known = {f.name: f for _, _, fields in pages for f in fields if f.name in data.known}
    if action == "show":
        names = [p[0] for p in pages]
        if any("=" in g for g in given):
            raise AionError("To change something, use '%s set %s'." % (me, " ".join(given)))
        bad = [g for g in given if g.lower() not in names]
        if bad:
            raise AionError("There's no page '%s'. Pages: %s." % (bad[0], ", ".join(names)))
        for page, title, fields in pages:
            if given and page not in [g.lower() for g in given]:
                continue
            if only is None:
                say(bold("== %s (%s)" % (title, page)))
            group = None
            for f in fields:
                if f.name not in data.known:
                    continue
                if f.group != group:
                    group = f.group
                    say(bold(group))
                now, own = f.show(data.values[f.name]), f.show(data.base[f.name])
                text = "  %-*s %-42s %s" % (20 if page == "rates" else 47, f.name, f.label, now)
                note = "  (repack: %s)" % own if data.values[f.name] != data.base[f.name] else ""
                if f.name in data.XP_RATES and data.no_xp():
                    note += "  (not used: XP is off)"
                say((yellow(text) if data.values[f.name] != data.base[f.name] else text) + (dim(note) if note else ""))
        say(dim("Two values are for regular and premium accounts. Change them with e.g. '%s set %s'." % (me, example)))
        return
    if action == "preset":
        choices = {"default": "default", "retail": "vanilla+"} if only else {k: k for k, _ in ServerSettings.PRESETS}
        if len(given) != 1 or given[0].lower() not in choices:
            raise AionError("Choose a preset: %s." % ", ".join(choices))
        wanted = {n: v for n, v in data.preset(choices[given[0].lower()]).items() if n in known}
    else:
        wanted = name_value_pairs(given, known, "xp.solo=3")
        if not wanted:
            raise AionError("What should change? E.g. '%s set %s'." % (me, example))
        for name, value in wanted.items():
            if value.lower() == "default":
                wanted[name] = data.base[name]
    before = dict(data.values)
    changed = data.save(wanted)
    if not changed:
        say(green("That's already set; nothing to change."))
        return
    for name in changed:
        f = known[name]
        say("  %s: %s -> %s" % (f.label, f.show(before[name]), bold(f.show(data.values[name]))))
    say(green("Saved %d setting%s." % (len(changed), "" if len(changed) == 1 else "s")))
    if data.no_xp() and set(changed) & set(data.XP_RATES):
        say("! XP is still off. The XP rates count again once you turn off \"%s\"." % known[data.NO_XP].label)
    warn_if_servers_running(ctx)


def cmd_rates(ctx):
    cmd_settings(ctx, "rates", "rates")


def cmd_ports(ctx):
    ports, action, given = ServerPorts(ctx.repack), ctx.args.action, ctx.args.values
    if action == "show":
        if given:
            raise AionError("To change ports, use '%s ports set %s'." % (nice_path(SCRIPT_PATH), " ".join(given)))
        open_ports = listening_ports()
        for name, (label, hint) in ServerPorts.LABELS.items():
            port, own = ports.values[name], ServerPorts.DEFAULTS[name]
            say("  %-13s %-6d %-7s %-26s %s" % (name, port, "open" if port in open_ports else "", label,
                                               dim(hint if port == own else "standard: %d" % own)))
        launcher = ports.launcher()
        if launcher:
            say("  The game launcher connects to %s:%d." % launcher)
            if ports.launcher_is_local() and launcher[1] != ports.values["login"]:
                warn("That isn't the login server's port. '%s ports set' fixes it." % nice_path(SCRIPT_PATH))
        problem = "; ".join(ports.problems) or ports.clash(ports.values)
        if problem:
            warn(problem)
        return
    if action == "default":
        if given:
            raise AionError("'ports default' resets every port. For one, use 'ports set %s=%d'."
                            % (given[0].split("=")[0], ServerPorts.DEFAULTS.get(given[0].split("=")[0], 2106)))
        values = dict(ServerPorts.DEFAULTS)
    else:
        values = dict(ports.values)
        for name, value in name_value_pairs(given, ServerPorts.DEFAULTS, "login-bridge=9015").items():
            if not re.match(r"^[0-9]{1,5}$", value):
                raise AionError("%s: '%s' isn't a port number." % (ServerPorts.LABELS[name][0], value))
            values[name] = int(value)
    # Running servers keep their old ports, and aion.py would look for them on the new ones.
    if ctx.servers().running():
        raise AionError("Stop the servers before changing their ports: %s stop" % nice_path(SCRIPT_PATH))
    if windows_programs(*GAME_PROGRAMS):
        raise AionError("Close the game and its launcher before changing the ports.")
    before = dict(ports.values)
    changed = ports.save(values)
    for name, port in values.items():
        if port != before[name]:
            say("  %s: %d -> %s" % (ServerPorts.LABELS[name][0], before[name], bold(str(port))))
    launcher = ports.launcher()
    if not ctx.args.no_launcher and launcher:
        if ports.launcher_is_local():
            if ports.sync_launcher():
                changed += 1
                say("  Game launcher: now connects to %s:%d" % ports.launcher())
        elif launcher[1] != ports.values["login"]:
            say(dim("  The game launcher connects to another server (%s), so its port was left alone." % launcher[0]))
    say(green("Saved the server ports." if changed else "Those ports are already set; nothing to change."))
    busy = [str(p) for p in sorted(set(values.values()) & listening_ports())]
    if busy:
        warn("Another program is using port %s right now. The servers can't start until it's closed." % ", ".join(busy))
    if ShareServer(ctx.repack).on:
        if changed:
            warn("Friends can't join until you share the server again, which opens the new ports.")
    elif ports.shared_address() and changed:
        say("Other PCs join through %s: allow TCP %d, %d, %d and %d through the firewall, and give them the login port."
            % (ports.shared_address(), values["login"], values["game"], values["chat"], values["web"]))


def cmd_share(ctx):
    share, action = ShareServer(ctx.repack), ctx.args.action
    if action == "on":
        share.turn_on(ctx)
    elif action == "off":
        share.turn_off(ctx)
    elif action == "check":
        if not share.on:
            raise AionError("Your server isn't shared. Share it with: %s share on" % nice_path(SCRIPT_PATH))
        say("Testing the way in from outside...")
        ok, problems = share.check()
        share.report(ok, problems)
        if ok is False:
            sys.exit(1)
    else:
        share.show()


def cmd_performance(ctx):
    prof = ServerProfile(ctx.repack, ctx.cfg)
    target = ctx.args.profile
    if target in ServerProfile.HEAP or target == "full":
        nothing = target == "full" and not prof.originals and prof._heap_record() is None
        changed = prof.apply(target)
        if nothing:
            say(green("Already using the repack's own settings; nothing to change."))
        elif target == "full":
            say(green("Restored the repack's own settings") + " (memory limit: %s)." % prof.describe_heap())
        else:
            say(green("%s profile saved" % ServerProfile.NAMES[target]) + " (%d setting%s changed, game server "
                "memory limit %s)." % (changed, "" if changed == 1 else "s", prof.describe_heap()))
        over = prof.overrides()
        if over and target != "full":
            warn("aetherfall-mods.properties sets %s itself, so those keep its values. "
                 "'%s performance' shows them." % (", ".join(l for l, _ in over), nice_path(SCRIPT_PATH)))
        warn_if_servers_running(ctx)
        return
    current = prof.detect()
    say("Server profile: %s" % bold(ServerProfile.NAMES[current]))
    say("Game server memory limit: %s" % prof.describe_heap())
    props = prof.settings_profile()
    if current == "custom" and props in ServerProfile.HEAP:
        say(yellow("The bot and simulation settings are %s (perhaps set on Windows), but the memory limit "
                   "isn't." % ServerProfile.NAMES[props]) + " Run '%s performance %s' to finish it."
            % (nice_path(SCRIPT_PATH), props))
    over = prof.overrides()
    if over:
        warn("Server/game-server/config/aetherfall-mods.properties sets these itself, and the game server uses "
             "its values instead of the profile's:")
        for label, value in over:
            say("    %s = %s" % (label, value))
        say(dim("  Put a # in front of those lines in that file to let the profile decide."))
    if target == "show":
        say("")
        say("  %-38s %-9s %-9s %-9s %s" % ("Setting", "Now", "Full", "Light", "Minimal"))
        for s in ServerProfile.SETTINGS:
            v = prof.current(s)
            if v is None and not os.path.exists(prof.path(s[0])):
                v = "(no file)"
            say("  %-38s %-9s %-9s %-9s %s" % (s[2], v or "(unset)", s[3], s[4], s[5]))
        say("  %-38s %-9s %-9s %-9s %s" % ("Game server memory limit", prof.heap() or "default", "25% RAM",
                                          ServerProfile.HEAP["light"], ServerProfile.HEAP["minimal"]))
        return
    say("")
    say("  full     the repack's own settings: 400-600 world bots, memory limit 25% of RAM")
    say("  light    80-150 world bots, 3 GB, calmer background work (recommended for laptops)")
    say("  minimal  20-40 world bots, 2.5 GB, slowest background work")
    say(dim("Choose with '%s performance light' (or full, minimal). 'performance show' lists every setting."
            % nice_path(SCRIPT_PATH)))


def cmd_disk_writes(ctx):
    dw = DiskWrites(ctx.repack)
    action = ctx.args.action
    if action == "on":
        dw.on()
        say(green("Fewer disk writes is on."))
    elif action == "off":
        dw.off()
        say(green("Fewer disk writes is off."))
    state = dw.state()
    if action == "status":
        if state == "n/a":
            say("Fewer disk writes isn't available: this repack's Control/Start-Database.ps1 isn't one aion.py knows.")
            return
        say("Fewer disk writes: %s" % (green("on") if state == "on" else "off"))
    if state == "on":
        say("  The database writes its log once a second instead of after every save and keeps a bigger cache,")
        say("  and the game server's four busiest optional logs (audit, general chat, items, auction) are off.")
        say(dim("  If the computer loses power or the drive is pulled out, up to the last second of play can be lost."))
    elif action == "status":
        if mod_switch_choice(ctx.repack, "disk-writes") == "on":
            say(yellow("  You had it on; a repack update replaced the database start script and undid it.")
                + " Run '%s disk-writes on' again." % nice_path(SCRIPT_PATH))
        else:
            say(dim("  Switch it on with '%s disk-writes on'." % nice_path(SCRIPT_PATH)))
    if action != "status":
        warn_if_servers_running(ctx)


def lutris_entry_text(repack, play=False):
    def q(text):
        return "'" + text.replace("'", "''") + "'"
    if play:
        about = ["# Lutris starts aion.py, which starts the servers and opens the game through Proton;",
                 "# the servers save and stop when you close the launcher and the game."]
        args = '"%s" play --stop-after' % SCRIPT_PATH
    else:
        about = ["# Lutris opens aion.py's control window: the servers, Play, the settings and item mail."]
        args = '"%s" gui' % SCRIPT_PATH
    return "\n".join([
        "# Lutris entry for Aion Aetherfall, written by aion.py. Add it with: lutris -i <this file>",
    ] + about + [
        "name: Aion Aetherfall",
        "game_slug: aion",
        "version: aion.py",
        "slug: aion-aetherfall-aion-py",
        "runner: linux",
        "script:",
        "  game:",
        "    exe: " + q(sys.executable),
        "    args: " + q(args),
        "    working_dir: " + q(repack.root),
        "  system:",
        "    disable_runtime: true",
        "",
    ])


def cmd_lutris(ctx):
    r = ctx.repack
    r.ensure_state_dirs()
    path = os.path.join(r.state_dir, "lutris-aion-aetherfall.yml")
    write_text_atomic(path, lutris_entry_text(r, play=ctx.args.play))
    exe = shutil.which("lutris")
    if not exe:
        flatpak = shutil.which("flatpak")
        if flatpak and run([flatpak, "info", "net.lutris.Lutris"]).returncode == 0:
            raise AionError("Only the Flatpak version of Lutris is installed. Its sandbox can't start Docker or "
                            "reach the repack's drive, so install the normal one: sudo pacman -S lutris. "
                            "Then run this again.")
        raise AionError("Lutris isn't installed. Install it with 'sudo pacman -S lutris', then run this again.")
    say("Opening Lutris to add \"Aion Aetherfall\". Click Install; nothing is downloaded or copied.")
    subprocess.Popen([exe, "-i", path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    say(dim("Entry file: %s" % nice_path(path)))
    if ctx.args.play:
        say("Play from Lutris: it starts the servers, opens the launcher when they're up, and saves and stops")
        say("the servers when you close the launcher and the game.")
    else:
        say("Lutris opens the control window; press Play there. Lutris counts your playtime until the game")
        say("and the servers have stopped, even if you close the window first.")
    say("Lutris's options such as MangoHud and GameMode apply. If you added an earlier Aion Aetherfall entry,")
    say("remove it in Lutris (right-click, Remove); it only removes the entry, no files.")
    say(dim("If the repack folder or aion.py moves, run '%s lutris' again." % nice_path(SCRIPT_PATH)))


MENU_ENTRIES = ("aion-aetherfall.desktop", "aion-aetherfall-control.desktop")


def cmd_remove_shortcuts(ctx):
    apps = os.path.expanduser("~/.local/share/applications")
    removed = []
    for name in MENU_ENTRIES:
        path = os.path.join(apps, name)
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        if "aion.py" not in text:          # not one aion.py made; leave it alone
            continue
        title = re.search(r"(?m)^Name=(.*)$", text)
        os.unlink(path)
        removed.append(title.group(1).strip() if title else name)
    for tool in ("kbuildsycoca6", "kbuildsycoca5"):
        exe = shutil.which(tool)
        if exe:
            subprocess.call([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            break
    exe = shutil.which("update-desktop-database")
    if exe and os.path.isdir(apps):
        subprocess.call([exe, apps], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if removed:
        say(green("Removed from the Start menu: ") + ", ".join(removed))
    else:
        say("aion.py hasn't added anything to the Start menu.")
    say(dim("'%s gui --shortcut' or 'setup --shortcut' adds them back." % nice_path(SCRIPT_PATH)))


def cmd_winetricks(ctx):
    client = ctx.client()
    if find_aion_clients():
        raise AionError("Close Aion and the launcher first.")
    others = prefix_processes(client.prefix) if client.prefix else []
    if others:
        raise AionError("Other programs are still running in the Wine prefix. Run '%s stop-wine' first."
                        % nice_path(SCRIPT_PATH))
    verbs = ctx.args.verbs
    say("Installing %s into %s with %s." % (", ".join(verbs), client.prefix, client.proton))
    if any(v.lower().startswith("dotnet") for v in verbs):
        say(dim("  .NET takes 10-20 minutes and may show installer windows. Let it finish."))
    code = client.winetricks(verbs)
    if code != 0:
        raise AionError("winetricks stopped with exit code %d. Its output above shows why." % code)
    say(green("Done.") + " Open the game with: %s play" % nice_path(SCRIPT_PATH))


def cmd_stop_wine(ctx):
    client = ctx.client()
    try:
        db = ctx.db()
    except AionError:
        db = None
    if db and db.is_listening():
        db.write_client_cnf(db.root_password)
        try:
            actual = db.datadir_of_running()
        except AionError:
            actual = ""
        if WINDOWS_PATH_RE.match(actual):
            say("Shutting down the Windows copy of the database cleanly...")
            ctx.runtime.db_admin(["--defaults-extra-file=" + db.client_cnf, "shutdown"])
            deadline = time.time() + 60
            while db.is_listening() and time.time() < deadline:
                time.sleep(0.5)
    procs = prefix_processes(client.prefix)
    stray = [(pid, proc_cmdline(pid)) for pid in windows_programs("java.exe", "javaw.exe", "mysqld.exe", "mariadbd.exe")
             if pid not in {p for p, _ in procs}]
    procs += stray
    if not procs:
        say("No Proton programs are running in %s." % client.prefix)
        return
    say("Closing %d Proton process%s in %s:" % (len(procs), "" if len(procs) == 1 else "es", client.prefix))
    for pid, cmd in procs:
        say(dim("    %d  %s" % (pid, cmd[:100])))
    for pid, _ in procs:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 8
    while time.time() < deadline and any(pid_alive(p) for p, _ in procs):
        time.sleep(0.5)
    for pid, _ in procs:
        if pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    say(green("Done."))


def cmd_setup(ctx):
    r = ctx.repack
    say(bold("Aion Aetherfall %s" % r.version) + dim("  %s" % r.root))
    say("Settings file: %s" % CONFIG_PATH)
    problems = []
    try:
        rt = ctx.runtime
        say("Servers:  %s" % rt.describe())
        if isinstance(rt, DockerRuntime):
            rt.ensure_image(rt.db_image)
            rt.ensure_image(rt.java_image)
            if not rt.image_has_compiler(rt.java_image):
                say(red("Servers:  %s has no Java compiler; set java_image = %s in aion.conf"
                        % (rt.java_image, DEFAULT_JAVA_IMAGE)))
                problems.append("the Java image")
    except AionError as e:
        say(red("Servers:  " + str(e)))
        problems.append("servers")
    client = ctx.client()
    if client.ensure_prefix_dir():
        say("Created the Wine prefix folder %s (Proton fills it on the first start)." % nice_path(client.prefix))
    prefix_ok = bool(client.prefix) and os.path.isdir(client.prefix)
    say("Client:   prefix %s" % (client.prefix if prefix_ok else red(client.prefix or "(not set)")))
    say("          proton %s" % client.proton)
    say("          umu-run %s" % (client.umu or red("(not found)")))
    say("          graphics card: %s" % ("NVIDIA (PRIME offload)" if client.gpu_mode() == "nvidia"
                                          else "system default"))
    if client.renderer() == "wined3d":
        say("          Direct3D 9: wined3d (Wine's own, OpenGL)")
    elif client.amd_fix():
        say("          Direct3D 9: DXVK, AMD reported to the game as NVIDIA")
    say("          shader compiler: %s" % ("Microsoft's (the game's own %s.dll)" % GAME_D3DX9
                                           if client.shader_compiler() == "microsoft" else "Wine's built-in"))
    if client.shader_compiler() == "microsoft" and client.prefix:
        legacy = prefix_has_microsoft_dll(client.prefix, LEGACY_D3DX9)
        if legacy is not None:
            say("          %s.dll (old shaders): %s" % (LEGACY_D3DX9, "Microsoft's" if legacy
                                                         else yellow("missing; 'play' installs it")))
    if client.reshade_on():
        say("          ReShade effects: %s" % RESHADE_NAMES[client.reshade_mode()]
            + ("" if vkbasalt_installed() else " - " + yellow("vkBasalt isn't installed (paru -S vkbasalt)")))
    if prefix_ok:
        say("          the game sees its folder as %s" % client.windows_client_path())
        dotnet = prefix_has_dotnet(client.prefix)
        if dotnet is not None:
            say("          Microsoft .NET 4.8: %s" % ("installed" if dotnet else yellow(
                "missing - the launcher needs it: %s winetricks dotnet48" % nice_path(SCRIPT_PATH))))
            if not dotnet:
                problems.append("Microsoft .NET 4.8 in the Wine prefix (%s winetricks dotnet48)" % nice_path(SCRIPT_PATH))
    if not client.umu:
        problems.append("umu-run (install umu-launcher, Lutris or Faugus Launcher, or set umu_run in aion.conf)")
    if not prefix_ok:
        problems.append("the Wine prefix (set wine_prefix in aion.conf to a folder on a Linux drive, "
                        "e.g. ~/Games/aion-aetherfall/prefix)")
    cleanup_old_attempts(r)
    if ctx.args.shortcut:
        install_shortcut(r)
    if problems:
        say(yellow("Needs attention: ") + "; ".join(problems) + ".")
    else:
        say(green("Setup looks good.") + " Start playing with: %s play" % nice_path(SCRIPT_PATH))


def install_shortcut(repack):
    apps = os.path.expanduser("~/.local/share/applications")
    os.makedirs(apps, exist_ok=True)
    icon = "applications-games"
    for candidate in glob.glob(repack.p("Client", "Mods", "Launcher", "Assets", "*logo*.png")) + \
            glob.glob(repack.p("Client", "Mods", "Launcher", "Assets", "*icon*.png")):
        icon = candidate
        break
    exe = '"%s" "%s"' % (sys.executable, SCRIPT_PATH)
    text = "\n".join([
        "[Desktop Entry]", "Type=Application", "Name=Aion Aetherfall",
        "Comment=Start the servers and play", "Exec=%s play --pause" % exe, "Icon=%s" % icon,
        "Terminal=true", "Categories=Game;", "Actions=stop;status;", "",
        "[Desktop Action stop]", "Name=Stop the servers", "Exec=%s stop --pause" % exe, "",
        "[Desktop Action status]", "Name=Server status", "Exec=%s status --pause" % exe, "",
    ])
    path = os.path.join(apps, "aion-aetherfall.desktop")
    write_text_atomic(path, text, mode=0o755)
    say("Added 'Aion Aetherfall' to the Start menu (%s)." % path)


# --------------------------------------------------------------------------
# A window for everyday use (Qt 6, so it follows your Plasma theme). Every button runs
# the same aion.py command you could type, with its output shown at the bottom.
# --------------------------------------------------------------------------

SERVER_LABELS = {"db": "Database", "login-server": "Login server", "chat-server": "Chat server",
                 "game-server": "Game server"}
PROFILE_CHOICES = (("full", "Full: the repack's own settings"),
                   ("light", "Light: fewer bots, 3 GB (for laptops)"),
                   ("minimal", "Minimal: fewest bots, 2.5 GB"))


def install_gui_shortcut(repack):
    apps = os.path.expanduser("~/.local/share/applications")
    os.makedirs(apps, exist_ok=True)
    icon = "applications-games"
    for candidate in glob.glob(repack.p("Client", "Mods", "Launcher", "Assets", "*logo*.png")):
        icon = candidate
        break
    text = "\n".join([
        "[Desktop Entry]", "Type=Application", "Name=Aion Aetherfall Control",
        "Comment=Servers, Play and settings for the Aion Aetherfall repack",
        'Exec="%s" "%s" gui' % (sys.executable, SCRIPT_PATH), "Icon=%s" % icon,
        "Terminal=false", "Categories=Game;", "StartupNotify=true", ""])
    path = os.path.join(apps, "aion-aetherfall-control.desktop")
    write_text_atomic(path, text, mode=0o755)
    say("Added 'Aion Aetherfall Control' to the Start menu (%s)." % path)


def load_qt():
    """Qt 6 for Python from the system (pacman), so the window uses your Plasma style,
    colour scheme, fonts, icons and file dialogs. PyQt6 or PySide6, whichever is installed."""
    names = ["PyQt6", "PySide6"]
    wanted = os.environ.get("AIONPY_QT")
    if wanted in names:
        names.remove(wanted)
        names.insert(0, wanted)
    for name in names:
        try:
            mod = __import__(name, fromlist=["QtCore", "QtGui", "QtWidgets"])
            return mod.QtCore, mod.QtGui, mod.QtWidgets
        except ImportError:
            continue
    return None


def kde_colors(fallback_inactive):
    """The colour scheme's positive, neutral, negative and inactive text colours from
    kdeglobals (Breeze's values if they aren't set), for the status dots and notes."""
    colours = {"positive": "#27ae60", "neutral": "#f67400", "negative": "#da4453", "inactive": fallback_inactive}
    path = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "kdeglobals")
    try:
        import configparser
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.optionxform = str
        cp.read(path, encoding="utf-8")
        if cp.has_section("Colors:Window"):
            sec = cp["Colors:Window"]
            for key, name in (("ForegroundPositive", "positive"), ("ForegroundNeutral", "neutral"),
                              ("ForegroundNegative", "negative"), ("ForegroundInactive", "inactive")):
                parts = [int(x) for x in (sec.get(key) or "").split(",")[:3] if x.strip().isdigit()]
                if len(parts) == 3:
                    colours[name] = "#%02x%02x%02x" % tuple(parts)
    except Exception:
        pass
    return colours


class ControlPanel:
    """The window. It only shows things and runs aion.py commands; the work is done by the
    same commands you could type, with their output shown at the bottom."""
    POLL_MS = 250
    STATUS_MS = 5000

    def __init__(self, ctx, QtCore, QtGui, QtWidgets):
        self.ctx, self.QtCore, self.QtGui, self.Qt = ctx, QtCore, QtGui, QtWidgets
        self.r = ctx.repack
        self.proc = None            # the running aion.py command
        self.proc_args = None
        self.op_title = ""
        self.after = None           # what to do when it finishes
        self.log_path = os.path.join(self.r.logs_dir, "window.log")
        self.log_pos = 0
        self.updating = False       # True while the window sets controls itself
        self.status = {}
        self.settings = {}
        self.status_busy = False
        self.settings_busy = False
        self.results = queue.Queue()
        self._build()

    # -- layout --------------------------------------------------------------------
    def _dim(self, widget, small=False):
        QtGui = self.QtGui
        pal = widget.palette()
        pal.setColor(QtGui.QPalette.ColorRole.WindowText, QtGui.QColor(self.colours["inactive"]))
        widget.setPalette(pal)
        if small:
            widget.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.SmallestReadableFont))
        return widget

    def _label(self, text="", wrap=False):
        lab = self.Qt.QLabel(text)
        lab.setWordWrap(wrap)
        lab.setTextFormat(self.QtCore.Qt.TextFormat.PlainText)
        return lab

    def _build(self):
        Qt, QtGui, QtCore = self.Qt, self.QtGui, self.QtCore
        panel = self

        class Window(Qt.QWidget):
            def closeEvent(self, event):
                if panel.may_close():
                    event.accept()
                else:
                    event.ignore()

        win = self.win = Window()
        win.setWindowTitle("Aion Aetherfall")
        win.setWindowIcon(QtGui.QIcon.fromTheme("applications-games"))
        win.resize(900, 710)
        pal = win.palette()
        text, back = pal.color(QtGui.QPalette.ColorRole.WindowText), pal.color(QtGui.QPalette.ColorRole.Window)
        mix = lambda a, b: int(a * 0.55 + b * 0.45)
        inactive = QtGui.QColor(mix(text.red(), back.red()), mix(text.green(), back.green()),
                                mix(text.blue(), back.blue()))
        self.colours = kde_colors(inactive.name())

        outer = Qt.QVBoxLayout(win)
        outer.setSpacing(12)
        self.title = self._label()
        f = QtGui.QFont(win.font())
        f.setPointSizeF(f.pointSizeF() * 1.45)
        f.setBold(True)
        self.title.setFont(f)
        outer.addWidget(self.title)
        where = self._dim(self._label(self.r.root))
        where.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        outer.addWidget(where)

        top = Qt.QHBoxLayout()
        top.setSpacing(12)
        # Servers: status, then actions
        box = Qt.QGroupBox("Servers")
        col = Qt.QVBoxLayout(box)
        grid = Qt.QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        self.state_labels = {}
        for i, key in enumerate(["db", "login-server", "chat-server", "game-server", "client"]):
            grid.addWidget(self._label(SERVER_LABELS.get(key, "Game client")), i, 0)
            state = Qt.QLabel()
            state.setTextFormat(QtCore.Qt.TextFormat.RichText)
            grid.addWidget(state, i, 1)
            self.state_labels[key] = state
        grid.addWidget(self._label("Share Server"), len(self.state_labels), 0)
        self.share_state = Qt.QLabel()
        self.share_state.setTextFormat(QtCore.Qt.TextFormat.RichText)
        grid.addWidget(self.share_state, len(self.state_labels), 1)
        grid.setColumnStretch(2, 1)
        col.addLayout(grid)
        self.status_note = self._dim(self._label(wrap=True))
        self.status_note.setMaximumWidth(300)
        col.addWidget(self.status_note)
        col.addStretch(1)
        self.play_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("media-playback-start"), "Play")
        self.play_btn.setDefault(True)
        self.play_btn.setMinimumHeight(int(win.fontMetrics().height() * 2.4))
        self.play_btn.clicked.connect(self._on_play)
        self.stop_after = Qt.QCheckBox("Stop the servers when I close the game")
        self.stop_after.setChecked(True)
        self.launcher_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("network-connect"), "Launcher only (no servers)")
        self.launcher_btn.setToolTip("Opens the launcher without starting your servers, to play on someone else's.\n"
                                     "Enter their address in the launcher: %s." % LAUNCHER_ADDRESS)
        self.launcher_btn.clicked.connect(self._on_launcher)
        self.stop_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("media-playback-stop"), "Stop servers")
        self.stop_btn.clicked.connect(self._on_stop)
        self.share_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("network-server"), "Share server...")
        self.share_btn.setToolTip("Let friends join your server over the internet.")
        self.share_btn.clicked.connect(self._on_share)
        self.share = None
        self.update_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("system-software-update"), "Check for updates")
        self.update_btn.clicked.connect(self._on_update)
        for w in (self.play_btn, self.stop_after, self.launcher_btn, self.stop_btn, self.share_btn, self.update_btn):
            col.addWidget(w)
        top.addWidget(box, 0)

        # Settings
        box = Qt.QGroupBox("Settings")
        col = Qt.QVBoxLayout(box)
        col.setSpacing(8)
        row = Qt.QHBoxLayout()
        row.addWidget(self._label("Server profile"))
        row.addStretch(1)
        self.profile = Qt.QComboBox()
        for key, text in PROFILE_CHOICES:
            self.profile.addItem(text, key)
        self.profile.addItem("Custom (your own values)", "custom")
        self.profile.currentIndexChanged.connect(self._on_profile)
        row.addWidget(self.profile)
        col.addLayout(row)
        row = Qt.QHBoxLayout()
        row.addWidget(self._label("Rates, stores, bots, world and ports", wrap=True), 1)
        self.server_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("configure"), "Server settings...")
        self.server_btn.clicked.connect(self._on_server_settings)
        self.server_settings = None
        row.addWidget(self.server_btn)
        col.addLayout(row)
        self.switches = {}
        for key, title, desc in (
                ("disk", "Fewer disk writes", "The database saves once a second and busy logs are off. "
                                              "Good for the SSD."),
                ("glamour", "Glamour skin", "The repack's glossy character textures."),
                ("web", "Web windows on shared servers", "Lets the journey, companion and market windows open on "
                                                         "someone else's server."),
                ("hd", "HD world textures", "The separate 3.7 GB pack. Needs the downloaded ZIP.")):
            check = Qt.QCheckBox(title)
            check.toggled.connect(lambda on, k=key: self._on_switch(k, on))
            note = self._dim(self._label(desc, wrap=True), small=True)
            note.setContentsMargins(int(win.fontMetrics().height() * 1.6), 0, 0, 4)
            col.addWidget(check)
            col.addWidget(note)
            self.switches[key] = (check, note, desc)
        # ReShade-style effects through vkBasalt
        row = Qt.QHBoxLayout()
        row.addWidget(self._label("ReShade effects"))
        row.addStretch(1)
        self.strength = Qt.QDoubleSpinBox()
        self.strength.setRange(0.0, 1.0)
        self.strength.setSingleStep(0.05)
        self.strength.setDecimals(2)
        self.strength.setPrefix("Strength ")
        self.strength.setToolTip("0 is the gentlest, 1 the sharpest")
        self.strength.setKeyboardTracking(False)
        self.strength.valueChanged.connect(self._on_strength)
        row.addWidget(self.strength)
        self.fx_edit = Qt.QPushButton(QtGui.QIcon.fromTheme("document-edit"), "Edit...")
        self.fx_edit.setToolTip("Open your own vkBasalt settings in a text editor")
        self.fx_edit.clicked.connect(self._on_edit_effects)
        row.addWidget(self.fx_edit)
        self.fx = Qt.QComboBox()
        for key in ("off", "on", "sharpen", "custom"):
            self.fx.addItem({"off": "Off", "on": "The repack's effects", "sharpen": "FSR sharpening only",
                             "custom": "My own effects"}[key], key)
        self.fx.currentIndexChanged.connect(self._on_fx)
        row.addWidget(self.fx)
        col.addLayout(row)
        self.fx_note = self._dim(self._label(wrap=True), small=True)
        self.fx_note.setContentsMargins(0, 0, 0, 4)
        col.addWidget(self.fx_note)
        col.addStretch(1)
        self.settings_note = self._dim(self._label("The profile and fewer disk writes apply the next time the "
                                                   "servers start.", wrap=True), small=True)
        col.addWidget(self.settings_note)
        top.addWidget(box, 1)
        outer.addLayout(top)

        # Output of the last command
        self.op_label = self._label("Output")
        bold = QtGui.QFont(win.font())
        bold.setBold(True)
        self.op_label.setFont(bold)
        outer.addWidget(self.op_label)
        self.view = Qt.QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.view.setMaximumBlockCount(3000)
        self.view.setMinimumHeight(int(win.fontMetrics().height() * 7))
        self.view.setPlaceholderText("Each button runs an aion.py command. What it prints shows up here.")
        outer.addWidget(self.view, 1)

        bottom = Qt.QHBoxLayout()
        self.lutris_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("lutris", QtGui.QIcon.fromTheme("list-add")),
                                         "Add to Lutris")
        self.lutris_btn.clicked.connect(lambda: self.run_command(["lutris"], "Adding Aion Aetherfall to Lutris"))
        folder = Qt.QPushButton(QtGui.QIcon.fromTheme("folder-open"), "Open folder")
        folder.clicked.connect(self._on_folder)
        self.mail_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("mail-send", QtGui.QIcon.fromTheme("mail-message-new")),
                                       "Item mail...")
        self.mail_btn.clicked.connect(self._on_item_mail)
        self.mail = None
        self.admin_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("system-users", QtGui.QIcon.fromTheme("user-identity")),
                                        "Admin accounts...")
        self.admin_btn.clicked.connect(self._on_admins)
        self.admins = None
        close = Qt.QPushButton(QtGui.QIcon.fromTheme("window-close"), "Close")
        close.clicked.connect(win.close)
        bottom.addWidget(self.lutris_btn)
        bottom.addWidget(folder)
        bottom.addWidget(self.mail_btn)
        bottom.addWidget(self.admin_btn)
        bottom.addStretch(1)
        bottom.addWidget(close)
        outer.addLayout(bottom)
        self._set_title(self.r.version)

    def _set_title(self, version):
        self.title.setText("Aion Aetherfall %s" % version)

    # -- running aion.py commands -------------------------------------------------
    def busy(self):
        return self.proc is not None and self.proc.poll() is None

    def playing(self):
        return bool(self.busy() and self.proc_args and self.proc_args[0] == "play")

    def run_command(self, args, title, after=None):
        if self.busy():
            self.message("Wait for \"%s\" to finish first." % self.op_title)
            return False
        self.r.ensure_state_dirs()
        cmd = [sys.executable, SCRIPT_PATH, "--repack", self.r.root] + list(args)
        env = dict(os.environ, PYTHONUNBUFFERED="1", AIONPY_WINDOW="1")
        with open(self.log_path, "wb") as log:
            # Its own session and a log file, so it keeps going if this window closes.
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                         env=env, cwd=self.r.root, start_new_session=True)
        self.proc_args, self.op_title, self.after, self.log_pos = list(args), title, after, 0
        self.view.setPlainText("$ aion.py %s\n" % " ".join(args))
        self.op_label.setText(title + "...")
        self.refresh_sensitivity()
        return True

    def _check_command(self):
        if self.proc is None:
            return
        self._read_log()
        if self.busy():
            return
        proc, self.proc = self.proc, None
        self._read_log()
        code = proc.returncode
        self.op_label.setText("%s: %s" % (self.op_title, "done" if code == 0 else "stopped" if code < 0
                                          else "didn't finish; see below"))
        after, self.after = self.after, None
        self.proc_args = None
        self.refresh_sensitivity()
        self.refresh_settings()
        self.refresh_status()
        if after:
            after(code, self.log_text())

    def _read_log(self):
        try:
            with open(self.log_path, "rb") as f:
                f.seek(self.log_pos)
                data = f.read()
        except OSError:
            return
        if not data:
            return
        self.log_pos += len(data)
        text = re.sub(r"\x1b\[[0-9;]*m", "", data.decode("utf-8", "replace")).replace("\r\n", "\n").replace("\r", "\n")
        bar = self.view.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 4
        cursor = self.view.textCursor()
        cursor.movePosition(self.QtGui.QTextCursor.MoveOperation.End)
        cursor.insertText(text)
        if at_end:
            bar.setValue(bar.maximum())
        if self.share is not None:
            self.share.refresh()
        if self.playing() and "Opening the game launcher" in text:
            self.op_label.setText("Playing. The servers save and stop when you close the launcher and the game."
                                  if "--stop-after" in self.proc_args else "Playing.")

    def log_text(self):
        try:
            with open(self.log_path, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    # -- status and settings, read in the background ------------------------------------
    def refresh_status(self):
        if not self.status_busy:
            self.status_busy = True
            threading.Thread(target=self._status_thread, daemon=True).start()

    def _status_thread(self):
        st = {"rows": {}, "error": None, "client": bool(find_aion_clients())}
        try:
            rt = self.ctx.runtime
            ports = listening_ports()
            port, _ = self.r.credentials()
            wanted = ServerPorts(self.r)
            for key, p in [("db", port)] + [(s.name, wanted.ready(s)) for s in SERVERS]:
                alive = rt.is_running(key)
                st["rows"][key] = ("running" if alive and p in ports else "starting" if alive
                                   else "port in use" if p in ports else "stopped")
        except AionError as e:
            st["error"] = str(e)
        except Exception as e:      # keep the window alive whatever happens
            st["error"] = "Couldn't read the server status: %s" % e
        try:
            st["share"] = ShareServer(self.r)
            st["share"].supported()         # looks into the game server once, here in the background
        except Exception:
            st["share"] = None
        self.results.put(("status", st))

    def refresh_settings(self):
        if not self.settings_busy:
            self.settings_busy = True
            threading.Thread(target=self._settings_thread, daemon=True).start()

    def _settings_thread(self):
        out = {}
        try:
            cfg = load_config(CONFIG_PATH) or dict(self.ctx.cfg)
            r = Repack(self.r.root)
            cfg["paths.repack"] = r.root
            out["version"] = r.version
            prof = ServerProfile(r, cfg)
            out["profile"] = prof.detect()
            out["overrides"] = prof.overrides()
            dw = DiskWrites(r)
            out["disk"] = dw.state()
            out["disk_undone"] = out["disk"] == "off" and mod_switch_choice(r, "disk-writes") == "on"
            g = GlamourSkin(r).status()
            if g is None:
                out["glamour"] = "n/a"
            else:
                counts, total = g
                out["glamour"] = "on" if counts["glamour"] == total else "off" if counts["glamour"] == 0 else "partly"
            web = WebWindowsFix(r, cfg)
            out["web"] = "n/a" if web.state() in ("none", "unknown") else "on" if web.wanted else "off"
            client = Client(r, cfg)
            effects = PostEffects(r)
            out["reshade"] = client.reshade_mode()
            try:
                out["strength"] = min(1.0, max(0.0, float(client.reshade_strength())))
            except ValueError:
                out["strength"] = 0.8
            out["repack_fx"] = effects.available("on")
            out["custom_conf"] = effects.custom_conf
            out["vkbasalt"] = vkbasalt_installed()
            hd = HDTextures(r, None)
            out["hd"] = ("on" if (hd.state() or {}).get("enabled") else "off") if hd.available() else "n/a"
        except Exception as e:
            out["error"] = str(e)
        self.results.put(("settings", out))

    def _tick(self):
        while True:
            try:
                kind, data = self.results.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                self.status_busy = False
                self._show_status(data)
            elif kind == "settings":
                self.settings_busy = False
                self._show_settings(data)
            elif kind == "accounts":
                self.admins.result(*data)
            elif kind == "share":
                self.share.result(data)
            elif self.mail is not None:
                self.mail.result(kind, data)
        self._check_command()

    def _show_status(self, st):
        self.status = st
        c = self.colours
        colours = {"running": c["positive"], "starting": c["neutral"], "port in use": c["negative"],
                   "stopped": c["inactive"], "open": c["positive"], "closed": c["inactive"]}
        for key, lab in self.state_labels.items():
            state = ("open" if st["client"] else "closed") if key == "client" else st["rows"].get(key, "unknown")
            lab.setText("<span style='color:%s'>&#9679;</span>&nbsp;%s"
                        % (colours.get(state, c["inactive"]), state.capitalize()))
        share = st.get("share")
        colour, text = ("positive", "On") if share and share.on else ("neutral", "Unfinished") if share and share.state \
            else ("inactive", "Off")
        self.share_state.setText("<span style='color:%s'>&#9679;</span>&nbsp;%s" % (c[colour], text))
        self.share_state.setToolTip("Friends join at %s, login port %d." % (share.address, share.ports.values["login"])
                                    if share and share.on else "")
        if st["error"]:
            self.status_note.setText(st["error"])
        elif st["rows"].get("game-server") == "starting":
            self.status_note.setText("The game server takes a few minutes to load the world.")
        else:
            self.status_note.setText("")
        self.refresh_sensitivity()

    def _show_settings(self, out):
        self.settings = out
        self.updating = True
        try:
            if out.get("version"):
                self._set_title(out["version"])
            i = self.profile.findData(out.get("profile") or "custom")
            self.profile.setCurrentIndex(i if i >= 0 else self.profile.count() - 1)
            for key, (check, note, desc) in self.switches.items():
                state = out.get(key, "n/a")
                check.setChecked(state in ("on", "partly"))
                extra = ""
                if state == "n/a":
                    extra = " Not in this version of the repack."
                elif state == "partly":
                    extra = " Only partly on; switch it off and on to fix."
                elif key == "disk" and out.get("disk_undone"):
                    extra = " A repack update undid it; switch it on again."
                note.setText(desc + extra)
            mode = out.get("reshade", "off")
            i = self.fx.findData(mode)
            self.fx.setCurrentIndex(i if i >= 0 else 0)
            self.strength.setValue(out.get("strength", 0.8))
            self.strength.setVisible(mode == "sharpen")
            self.fx_edit.setVisible(mode == "custom")
            fx_text = {
                "off": "Effects through vkBasalt. Scroll Lock switches them in game.",
                "on": "SMAA, then the repack's light and colour and fine detail shaders.",
                "sharpen": "AMD FSR 1's sharpening (RCAS) and nothing else. Light on the graphics chip.",
                "custom": "Your own vkBasalt settings, which aion.py never changes. Edit... opens them.",
            }[mode]
            if not out.get("vkbasalt"):
                fx_text += " Install vkBasalt first: paru -S vkbasalt"
            elif mode == "on" and not out.get("repack_fx"):
                fx_text += " This repack version has no ReShade shaders."
            self.fx_note.setText(fx_text)
            note = "The profile and fewer disk writes apply the next time the servers start."
            if out.get("overrides"):
                note += (" aetherfall-mods.properties sets %s itself, so the profile can't change %s."
                         % (", ".join(l.lower() for l, _ in out["overrides"]),
                            "it" if len(out["overrides"]) == 1 else "them"))
            if out.get("error"):
                note = "Couldn't read the settings: %s" % out["error"]
            self.settings_note.setText(note)
        finally:
            self.updating = False
        self.refresh_sensitivity()

    def refresh_sensitivity(self):
        busy, st = self.busy(), self.status
        rows = st.get("rows", {})
        up = any(v in ("running", "starting") for v in rows.values())
        game = st.get("client", False)
        self.play_btn.setEnabled(not busy and not game)
        self.stop_after.setEnabled(not busy)
        self.launcher_btn.setEnabled(not busy and not game)
        self.stop_btn.setEnabled((up or self.playing()) and (not busy or self.playing()))
        self.update_btn.setEnabled(not busy and not up and not game)
        self.lutris_btn.setEnabled(not busy)
        settings_ok = not busy and not game and "error" not in self.settings and bool(self.settings)
        self.profile.setEnabled(settings_ok)
        for key, (check, _, _) in self.switches.items():
            state = self.settings.get(key, "n/a")
            ok = settings_ok and state != "n/a"
            check.setEnabled(ok)
        fx_ok = settings_ok and (self.settings.get("vkbasalt") or self.settings.get("reshade", "off") != "off")
        self.fx.setEnabled(bool(fx_ok))
        self.strength.setEnabled(bool(fx_ok))
        self.fx_edit.setEnabled(not busy)
        if self.mail is not None:
            self.mail.refresh()
        if self.admins is not None:
            self.admins.refresh()
        if self.server_settings is not None:
            self.server_settings.refresh()
        if self.share is not None:
            self.share.refresh()

    # -- buttons -------------------------------------------------------------------
    def message(self, text, detail=None):
        Qt = self.Qt
        box = Qt.QMessageBox(Qt.QMessageBox.Icon.Information, "Aion Aetherfall", text,
                             Qt.QMessageBox.StandardButton.Ok, self.win)
        if detail:
            box.setInformativeText(detail)
        box.exec()

    def confirm(self, text, detail, yes_label):
        Qt = self.Qt
        box = Qt.QMessageBox(Qt.QMessageBox.Icon.Question, "Aion Aetherfall", text,
                             Qt.QMessageBox.StandardButton.NoButton, self.win)
        box.setInformativeText(detail)
        yes = box.addButton(yes_label, Qt.QMessageBox.ButtonRole.AcceptRole)
        box.addButton(Qt.QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(yes)
        box.exec()
        return box.clickedButton() == yes

    def _on_play(self):
        args = ["play"] + (["--stop-after"] if self.stop_after.isChecked() else [])
        self.run_command(args, "Starting the servers and the game")

    def _on_launcher(self):
        self.run_command(["play", "--no-servers"], "Opening the launcher without your servers")

    def _on_stop(self):
        force = []
        if self.status.get("client"):
            if not self.confirm("The game is still open.", "Quit to the character screen or exit first so "
                                "everything saves. Stop the servers anyway?", "Stop anyway"):
                return
            force = ["--force"]
        elif self.status.get("share") and self.status["share"].on and not self.confirm(
                "Stop the servers?", "Your server is shared. Friends who are playing get disconnected.", "Stop servers"):
            return
        if self.playing():
            # The play command is only waiting for the game to close; end it, the game keeps running.
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
            self.proc = None
        self.run_command(["stop"] + force, "Stopping the servers")

    def _on_update(self):
        def checked(code, text):
            if code != 0:
                return
            if "up to date" in text.lower():
                self.message("Aion Aetherfall is up to date.")
                return
            last = "\n".join(l for l in text.splitlines()[-6:] if l.strip() and not l.startswith("$"))
            if self.confirm("Install the update?", last + "\n\nOnly the parts that changed are downloaded. "
                            "The servers must stay stopped while it installs.", "Install"):
                self.run_command(["update", "--yes"], "Installing the update")
        self.run_command(["update", "--check"], "Checking for updates", after=checked)

    def _on_profile(self, _index):
        if self.updating:
            return
        key = self.profile.currentData()
        if key in ("full", "light", "minimal") and key != self.settings.get("profile"):
            if self.run_command(["performance", key], "Choosing the %s profile" % key.capitalize()):
                return
        self._show_settings(self.settings)      # "Custom" only shows; put the choice back

    def _on_fx(self, _index):
        if self.updating:
            return
        mode = self.fx.currentData()
        if mode == self.settings.get("reshade"):
            return
        args = ["reshade", mode] + (["%.2f" % self.strength.value()] if mode == "sharpen" else [])
        title = {"off": "Turning the ReShade effects off", "on": "Switching to the repack's effects",
                 "sharpen": "Switching to FSR sharpening only", "custom": "Switching to your own effects"}[mode]
        if not self.run_command(args, title):
            self._show_settings(self.settings)

    def _on_strength(self, value):
        if self.updating or self.settings.get("reshade") != "sharpen":
            return
        if abs(value - self.settings.get("strength", 0.8)) < 0.001:
            return
        if not self.run_command(["reshade", "sharpen", "%.2f" % value], "Setting the sharpening strength"):
            self._show_settings(self.settings)

    def _on_edit_effects(self):
        path = self.settings.get("custom_conf")
        if not path or not os.path.exists(path):
            self.message("Choose \"My own effects\" first; that creates the file.")
            return
        try:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.message("Couldn't open the file.", path)

    def _on_switch(self, key, on):
        if self.updating:
            return
        if not self._switch(key, on):
            self._show_settings(self.settings)  # put the checkbox back

    def _switch(self, key, on):
        word = "on" if on else "off"
        if key == "disk":
            return self.run_command(["disk-writes", word], "Turning fewer disk writes %s" % word)
        if key == "glamour":
            return self.run_command(["glamour-skin", word], "Turning the Glamour skin %s" % word)
        if key == "web":
            return self.run_command(["web-fix", word], "Turning the web windows fix %s" % word)
        if key == "hd":
            if not on:
                return self.run_command(["hd-textures", "off"], "Switching back to the standard textures")
            latest, zip_path = {}, None
            try:
                hd = HDTextures(self.r, None)
                latest = hd.latest()
                zip_path = hd.find_zip(latest)
            except (AionError, OSError, ValueError):
                pass
            if not zip_path:
                zip_path = self._pick_zip(latest)
            if not zip_path:
                return False
            return self.run_command(["hd-textures", "on", zip_path], "Installing the HD world textures")
        return False

    def _pick_zip(self, latest):
        Qt = self.Qt
        url = latest.get("downloadUrl")
        if url and not self.confirm("Where is the HD texture ZIP?",
                                    "It wasn't in your Downloads folder. If you haven't downloaded it yet, get it "
                                    "from:\n%s\n(choose \"Download anyway\" if Google Drive warns)." % url,
                                    "Choose the file..."):
            return None
        start = os.path.expanduser("~/Downloads")
        path, _ = Qt.QFileDialog.getOpenFileName(self.win, "Choose %s" % (latest.get("archiveFile") or "the HD ZIP"),
                                                 start if os.path.isdir(start) else os.path.expanduser("~"),
                                                 "ZIP files (*.zip)")
        return path or None

    def _on_item_mail(self):
        if self.mail is None:
            self.mail = ItemMailDialog(self)
        self.mail.show()

    def _on_admins(self):
        if self.admins is None:
            self.admins = AdminDialog(self)
        self.admins.show()

    def _on_share(self):
        if self.share is None:
            self.share = ShareDialog(self)
        self.share.show()

    def _on_server_settings(self):
        if self.server_settings is None:
            self.server_settings = ServerSettingsDialog(self)
        self.server_settings.show()

    def _on_folder(self):
        try:
            subprocess.Popen(["xdg-open", self.r.root], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.message("Couldn't open the folder.", self.r.root)

    def may_close(self):
        if self.busy() and not self.playing():
            return self.confirm("\"%s\" is still running." % self.op_title,
                                "It keeps going in the background if you close this window. Its output is in %s."
                                % nice_path(self.log_path), "Close")
        return True

    def start(self):
        QtCore = self.QtCore
        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self._tick)
        self.timer.start(self.POLL_MS)
        self.status_timer = QtCore.QTimer()
        self.status_timer.timeout.connect(self.refresh_status)
        self.status_timer.start(self.STATUS_MS)
        self.win.show()
        self.play_btn.setFocus()
        self.refresh_status()
        self.refresh_settings()


class ItemMailDialog:
    """Item mail in the window: the same as 'aion-py mail-item', with the item found by ID or
    by name and the character picked from the game database."""

    def __init__(self, panel):
        self.p = panel
        Qt, QtGui, QtCore = panel.Qt, panel.QtGui, panel.QtCore
        self.items = None           # id -> item, loaded in the background
        self.names = []             # (lower name, id), for searching
        self.item = None            # the chosen item
        self.loading_chars = False
        self.chars_loaded = False
        d = self.dialog = Qt.QDialog(panel.win)
        d.setWindowTitle("Item mail")
        d.setWindowIcon(QtGui.QIcon.fromTheme("mail-send", QtGui.QIcon.fromTheme("applications-games")))
        d.resize(560, 520)
        col = Qt.QVBoxLayout(d)
        col.addWidget(panel._dim(panel._label(
            "Sends one item, or kinah, to a character as an in-game letter from \"Aetherfall\". "
            "The game server has to be stopped while it's written; the database can stay on.", wrap=True)))

        self.stop_row = Qt.QWidget()
        row = Qt.QHBoxLayout(self.stop_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.stop_note = panel._label("The game server is running.", wrap=True)
        row.addWidget(self.stop_note, 1)
        self.stop_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("media-playback-stop"), "Stop it, keep the database")
        self.stop_btn.clicked.connect(self._stop_servers)
        row.addWidget(self.stop_btn)
        col.addWidget(self.stop_row)

        form = Qt.QFormLayout()
        self.char = Qt.QComboBox()
        self.char.setEditable(True)
        self.char.setInsertPolicy(Qt.QComboBox.InsertPolicy.NoInsert)
        self.char.lineEdit().setPlaceholderText("Character name")
        self.char.editTextChanged.connect(lambda _t: self._update_buttons())
        form.addRow("Character", self.char)
        self.search = Qt.QLineEdit()
        self.search.setPlaceholderText("Item ID, or part of its name")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _t: self.typing.start())
        form.addRow("Item", self.search)
        self.list = Qt.QListWidget()
        self.list.setMinimumHeight(int(d.fontMetrics().height() * 8))
        self.list.currentItemChanged.connect(self._picked)
        form.addRow("", self.list)
        self.info = panel._dim(panel._label("Loading the item list...", wrap=True))
        form.addRow("", self.info)
        self.amount = Qt.QSpinBox()
        self.amount.setRange(1, 2147483647)
        self.amount.setGroupSeparatorShown(True)
        self.amount.valueChanged.connect(lambda _v: self._describe())
        form.addRow("Amount", self.amount)
        col.addLayout(form)

        self.outcome = panel._label(wrap=True)
        self.outcome.setTextFormat(QtCore.Qt.TextFormat.RichText)
        col.addWidget(self.outcome)
        buttons = Qt.QDialogButtonBox()
        self.send_btn = buttons.addButton("Send", Qt.QDialogButtonBox.ButtonRole.AcceptRole)
        self.send_btn.setIcon(QtGui.QIcon.fromTheme("mail-send"))
        self.send_btn.setDefault(True)
        close = buttons.addButton(Qt.QDialogButtonBox.StandardButton.Close)
        self.send_btn.clicked.connect(self._send)
        close.clicked.connect(d.hide)
        col.addWidget(buttons)

        self.typing = QtCore.QTimer(d)          # search once typing pauses
        self.typing.setSingleShot(True)
        self.typing.setInterval(200)
        self.typing.timeout.connect(self._search)
        threading.Thread(target=self._load_items, daemon=True).start()

    # background work; results arrive through the window's queue
    def _load_items(self):
        try:
            self.p.results.put(("mail-items", ItemMail(Repack(self.p.r.root), None).all_items()))
        except Exception as e:
            self.p.results.put(("mail-items", e))

    def _load_chars(self):
        try:
            self.p.results.put(("mail-chars", ItemMail(self.p.r, self.p.ctx.db()).characters()))
        except Exception as e:
            self.p.results.put(("mail-chars", e))

    def result(self, kind, data):
        if kind == "mail-items":
            if isinstance(data, Exception):
                self.info.setText("Couldn't read the item list: %s" % data)
                return
            self.items = data
            self.names = sorted(((it["name"].lower(), i) for i, it in data.items()), key=lambda x: (x[0], x[1]))
            self.info.setText("%s items. Type an ID or a few letters of a name." % "{:,}".format(len(data)))
            self._search()
        elif kind == "mail-chars":
            self.loading_chars = False
            if isinstance(data, Exception):
                return                       # typing the name still works
            self.chars_loaded = True
            typed = self.char.currentText()
            self.char.blockSignals(True)
            self.char.clear()
            for name, letters in data:
                self.char.addItem(name if letters < ItemMail.MAILBOX_LIMIT else "%s (mailbox full)" % name, name)
            self.char.setEditText(typed)
            self.char.blockSignals(False)
            self._update_buttons()

    def _search(self):
        if self.items is None:
            return
        text = self.search.text().strip()
        self.list.clear()
        hits = []
        if text.isdigit():
            if int(text) in self.items:
                hits = [int(text)]
        elif len(text) >= 2:
            low = text.lower()
            hits = [i for name, i in self.names if low in name][:300]
        for i in hits:
            it = self.items[i]
            extra = ", ".join(x for x in (("level %d" % it["level"]) if it["level"] else "", it["quality"]) if x)
            entry = self.p.Qt.QListWidgetItem("%d   %s%s" % (i, it["name"], ("   (%s)" % extra) if extra else ""))
            entry.setData(self.p.QtCore.Qt.ItemDataRole.UserRole, i)
            self.list.addItem(entry)
        if len(hits) == 1:
            self.list.setCurrentRow(0)
        elif not hits:
            self.item = None
            self.info.setText("No item with that ID." if text.isdigit() else
                              "No item matches." if len(text) >= 2 else "Type an ID or a few letters of a name.")
            self._update_buttons()

    def _picked(self, current, _previous=None):
        if current is None:
            return
        self.item = self.items.get(current.data(self.p.QtCore.Qt.ItemDataRole.UserRole))
        self._describe()

    def _describe(self):
        it = self.item
        if it:
            if it["id"] == ItemMail.KINAH:
                note = "Arrives as kinah attached to the letter."
            elif it["max_stack"] > 1:
                note = "Stacks up to %s." % "{:,}".format(it["max_stack"])
                if self.amount.value() > it["max_stack"]:
                    note += " Only %s will be sent." % "{:,}".format(it["max_stack"])
            else:
                note = "Doesn't stack: one letter carries one."
                if self.amount.value() > 1:
                    note += " Only 1 will be sent."
            self.info.setText("%s (%d). %s" % (it["name"], it["id"], note))
        self._update_buttons()

    def _character(self):
        i = self.char.findText(self.char.currentText())
        data = self.char.itemData(i) if i >= 0 else None
        return (data or self.char.currentText()).strip()

    def game_server_stopped(self):
        rows = self.p.status.get("rows", {})
        return rows.get("game-server") == "stopped" and not self.p.status.get("client")

    def _update_buttons(self):
        stopped = self.game_server_stopped()
        self.stop_row.setVisible(bool(self.p.status) and not stopped)
        if self.p.status.get("client"):
            self.stop_note.setText("The game is open. Quit it first, then stop the game server.")
        elif self.p.status.get("error"):
            self.stop_note.setText(self.p.status["error"])
        else:
            self.stop_note.setText("The game server is running. It has to be stopped while the letter is written.")
        self.stop_btn.setEnabled(not self.p.busy() and not self.p.status.get("client")
                                 and not self.p.status.get("error"))
        self.send_btn.setEnabled(bool(self.item) and bool(self._character()) and stopped and not self.p.busy())

    def refresh(self):
        """Called when the window's status changes."""
        if (not self.chars_loaded and not self.loading_chars and self.dialog.isVisible()
                and self.p.status.get("rows", {}).get("db") == "running"):
            self.loading_chars = True
            threading.Thread(target=self._load_chars, daemon=True).start()
        self._update_buttons()

    def show(self):
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        self.refresh()

    def _stop_servers(self):
        self.p.run_command(["stop", "--keep-db"], "Stopping the servers (the database stays on)")

    def _send(self):
        it, name, count = self.item, self._character(), self.amount.value()
        if not (it and name):
            return
        if it["id"] != ItemMail.KINAH:
            count = min(count, it["max_stack"])
        if not self.p.confirm("Send %s x %s to %s?" % ("{:,}".format(count), it["name"], name),
                              "It arrives as a letter in the mailbox the next time the servers run.", "Send"):
            return
        self.outcome.setText("")
        if self.p.run_command(["mail-item", name, str(it["id"]), str(count), "--yes"],
                              "Sending %s to %s" % (it["name"], name), after=self._sent):
            self._update_buttons()

    def _sent(self, code, text):
        esc = lambda t: t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        lines = [l for l in text.splitlines() if l.strip() and not l.startswith("$")]
        sent = [l for l in lines if l.startswith("Sent ")]
        c = self.p.colours
        if code == 0 and sent:
            self.outcome.setText("<span style='color:%s'>&#10004;</span> %s" % (c["positive"], esc(sent[-1])))
            self.chars_loaded = False         # mailbox counts changed
            self.refresh()
        else:
            err = [l for l in lines if l.startswith("Error:")] or lines[-1:] or ["Nothing was sent."]
            self.outcome.setText("<span style='color:%s'>%s</span>" % (c["negative"], esc(err[-1])))
        self._update_buttons()


class AdminDialog:
    """Admin accounts in the window: the same as 'aion-py make-admin NAME' and '--remove'. It talks to the
    database itself, not through a command, so it also works while Play waits for the game to close."""

    def __init__(self, panel):
        self.p = panel
        Qt, QtGui, QtCore = panel.Qt, panel.QtGui, panel.QtCore
        self.working = False
        self.loaded = False         # the list is from the database that's running now
        self.accounts = {}          # name -> (access level, whether it's in the game)
        d = self.dialog = Qt.QDialog(panel.win)
        d.setWindowTitle("Admin accounts")
        d.setWindowIcon(QtGui.QIcon.fromTheme("system-users", QtGui.QIcon.fromTheme("applications-games")))
        d.resize(560, 400)
        col = Qt.QVBoxLayout(d)
        col.addWidget(panel._dim(panel._label(
            "Admins can use every // command in game, and log in invisible and invulnerable. "
            "A change applies the next time the account logs in.", wrap=True)))

        self.db_row = Qt.QWidget()
        row = Qt.QHBoxLayout(self.db_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.db_note = panel._label(wrap=True)
        row.addWidget(self.db_note, 1)
        self.db_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("media-playback-start"), "Start the database")
        self.db_btn.setAutoDefault(False)
        self.db_btn.clicked.connect(lambda: panel.run_command(["start", "--db-only"], "Starting the database"))
        row.addWidget(self.db_btn)
        col.addWidget(self.db_row)

        self.list = Qt.QTreeWidget()
        self.list.setHeaderLabels(["Account", "Access", "Characters"])
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.currentItemChanged.connect(lambda _now, _before: self._update_buttons())
        col.addWidget(self.list, 1)
        line = Qt.QHBoxLayout()
        self.make_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("list-add-user", QtGui.QIcon.fromTheme("list-add")),
                                       "Make admin")
        self.remove_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("list-remove-user", QtGui.QIcon.fromTheme("list-remove")),
                                         "Remove admin")
        self.reload_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("view-refresh"), "Refresh")
        for button, action in ((self.make_btn, lambda: self._change(True)),
                               (self.remove_btn, lambda: self._change(False)), (self.reload_btn, self._load)):
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, a=action: a())
            line.addWidget(button)
        line.addStretch(1)
        col.addLayout(line)
        self.outcome = panel._label(wrap=True)
        self.outcome.setTextFormat(QtCore.Qt.TextFormat.RichText)
        col.addWidget(self.outcome)
        buttons = Qt.QDialogButtonBox(Qt.QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(d.hide)
        for b in buttons.buttons():
            b.setAutoDefault(False)
        col.addWidget(buttons)

    # background work; results arrive through the window's queue
    def _run(self, change=None):
        self.working = True
        self._update_buttons()

        def work():
            accounts, error = None, None
            try:
                data = GameAccounts(self.p.ctx.db())
                if change:
                    data.set_admin(*change)
                accounts = data.list()
            except Exception as e:
                error = e
            self.p.results.put(("accounts", (change, accounts, error)))
        threading.Thread(target=work, daemon=True).start()

    def result(self, change, accounts, error):
        self.working = False
        self.loaded = True                  # after an error, Refresh tries again
        if accounts is not None:
            self._fill(accounts)
        if error is not None:
            self._say("negative", str(error))
        elif change:
            name, admin = change
            self._say("positive", "\"%s\" is %s. %s" % (
                name, "an admin now" if admin else "a normal player again",
                "Log out fully and back in for it to apply." if self.accounts.get(name, (0, False))[1]
                else "It applies at the next login."))
        elif not accounts:
            self._say("neutral", "There are no accounts yet. Logging in for the first time creates one.")
        self._update_buttons()

    def _fill(self, accounts):
        chosen = self._chosen()
        self.accounts = {name: (level, online) for name, level, _, online in accounts}
        self.list.clear()
        for name, level, characters, online in accounts:
            access = "Admin" if level >= GameAccounts.ADMIN else "Level %d" % level if level else "Player"
            entry = self.p.Qt.QTreeWidgetItem([name, access, ", ".join(characters)
                                               + (" (in game)" if online else "")])
            entry.setToolTip(2, ", ".join(characters))
            self.list.addTopLevelItem(entry)
            if name == chosen or len(accounts) == 1:
                self.list.setCurrentItem(entry)
        for i in range(2):
            self.list.resizeColumnToContents(i)

    def _chosen(self):
        entry = self.list.currentItem()
        return entry.text(0) if entry else None

    def _load(self):
        self.outcome.setText("")
        self._run()

    def _change(self, admin):
        name = self._chosen()
        if name:
            self.outcome.setText("")
            self._run((name, admin))

    def _say(self, colour, text):
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        colour = self.p.colours.get(colour)
        self.outcome.setText("<span style='color:%s'>%s</span>" % (colour, text) if colour else text)

    def _db_running(self):
        return self.p.status.get("rows", {}).get("db") == "running"

    def _update_buttons(self):
        up, busy = self._db_running(), self.p.busy()
        db = self.p.status.get("rows", {}).get("db")
        self.db_row.setVisible(bool(self.p.status) and not up)
        self.db_note.setText(self.p.status.get("error") or (
            "The database is starting." if busy or db == "starting" else
            "Another program is using the database's port." if db == "port in use" else
            "The accounts are in the database, which isn't running."))
        self.db_btn.setEnabled(db == "stopped" and not busy)
        ready = up and not self.working
        level = self.accounts.get(self._chosen(), (None, False))[0]
        self.list.setEnabled(up)
        self.reload_btn.setEnabled(ready)
        self.make_btn.setEnabled(ready and level is not None and level != GameAccounts.ADMIN)
        self.remove_btn.setEnabled(ready and bool(level))

    def refresh(self):
        """Called when the window's status changes."""
        if not self._db_running():
            self.loaded = False
        elif self.dialog.isVisible() and not self.loaded and not self.working:
            self._load()
        self._update_buttons()

    def show(self):
        if not self.dialog.isVisible():
            self.outcome.setText("")
            self.loaded = False
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        self.refresh()


class ShareDialog:
    """Share Server in the window: the same as 'aion-py share on', 'share off' and 'share check'. The test runs in
    the window itself, not as a command, so it also works while Play waits for the game to close."""

    def __init__(self, panel):
        self.p = panel
        Qt, QtGui, QtCore = panel.Qt, panel.QtGui, panel.QtCore
        self.testing = False
        self.error = ""             # why the last button didn't work out
        self.note = ""              # what's left to do after sharing stopped
        d = self.dialog = Qt.QDialog(panel.win)
        d.setWindowTitle("Share server")
        d.setWindowIcon(QtGui.QIcon.fromTheme("network-server", QtGui.QIcon.fromTheme("applications-games")))
        d.resize(600, 360)
        col = Qt.QVBoxLayout(d)
        col.setSpacing(10)
        col.addWidget(panel._dim(panel._label(
            "Friends join your server over the internet with their own launcher. Your router and this PC's firewall let in "
            "only the ports the game needs. Stop sharing closes them and puts your settings back.", wrap=True)))
        self.headline = Qt.QLabel()
        self.headline.setTextFormat(QtCore.Qt.TextFormat.RichText)
        font = QtGui.QFont(d.font())
        font.setPointSizeF(font.pointSizeF() * 1.2)
        self.headline.setFont(font)
        col.addWidget(self.headline)

        self.friends = Qt.QGroupBox("For your friends")
        box = Qt.QVBoxLayout(self.friends)
        line = Qt.QHBoxLayout()
        mono = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
        line.addWidget(panel._label("Address"))
        self.address = Qt.QLineEdit()
        line.addWidget(self.address, 1)
        self.copy_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("edit-copy"), "Copy")
        self.copy_btn.clicked.connect(self._copy)
        line.addWidget(self.copy_btn)
        line.addSpacing(12)
        line.addWidget(panel._label("Login port"))
        self.port = Qt.QLineEdit()
        self.port.setMaximumWidth(d.fontMetrics().horizontalAdvance("0") * 10)
        line.addWidget(self.port)
        for field in (self.address, self.port):
            field.setReadOnly(True)
            field.setFont(mono)
        box.addLayout(line)
        box.addWidget(panel._dim(panel._label(ShareServer.HOW_TO_JOIN, wrap=True), small=True))
        col.addWidget(self.friends)

        self.details = panel._label(wrap=True)
        self.details.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.details.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        col.addWidget(self.details, 1)
        self.by_hand = Qt.QCheckBox("I forward the ports on the router myself")
        self.by_hand.setToolTip("Leave this off to have the router asked to open the ports (UPnP).")
        col.addWidget(self.by_hand)

        line = Qt.QHBoxLayout()
        self.on_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("network-connect"), "Share server")
        self.off_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("network-disconnect"), "Stop sharing")
        self.test_btn = Qt.QPushButton(QtGui.QIcon.fromTheme("view-refresh"), "Test from outside")
        self.test_btn.setToolTip("Has portchecker.io try the ports, and puts back forwards your router lost.")
        close = Qt.QPushButton(QtGui.QIcon.fromTheme("window-close"), "Close")
        for button, action in ((self.on_btn, self._on), (self.off_btn, self._off), (self.test_btn, self._test),
                               (close, d.hide)):
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, a=action: a())
            if button is close:
                line.addStretch(1)
            line.addWidget(button)
        self.copy_btn.setAutoDefault(False)
        col.addLayout(line)

    # -- what's going on ---------------------------------------------------------------
    def _share(self):
        return self.p.status.get("share")

    def _working(self):
        """'on' or 'off' while that command runs."""
        args = self.p.proc_args or []
        return args[1] if self.p.busy() and args[:1] == ["share"] else None

    def _servers_up(self):
        rows = self.p.status.get("rows", {})
        return all(rows.get(s.name) == "running" for s in SERVERS)

    def _situation(self):
        """(colour, headline, details)"""
        share, working = self._share(), self._working()
        if working:
            return "neutral", "Sharing your server..." if working == "on" else "Stopping sharing...", self._last_line()
        if self.testing:
            return "neutral", "Testing the way in from outside...", "This can take half a minute."
        if share is None:
            return "inactive", "One moment...", ""
        st, test = share.state, (share.state or {}).get("check")
        if not st:
            where = ("neutral", "Not shared", self.error) if self.error else ("inactive", "Not shared", self.note)
            return where if share.supported() else (
                "inactive", "Not shared", "Sharing needs repack 0.98.32 or newer. Update the repack first.")
        if st.get("stopping"):
            return "neutral", "Not shared anymore, but not everything could be undone", "\n\n".join(st["stopping"])
        if not share.on:
            return "neutral", "The setup was interrupted", "Share the server again to finish it, or stop sharing to undo it."
        if self.error:
            return "negative", "Shared, but something went wrong", self.error
        if share.ports_changed():
            return "negative", "Friends can't join yet", share.NEW_PORTS
        if test and test["ok"] is False and self._servers_up():
            return "negative", "Friends can't join yet", "\n\n".join(test["problems"])
        if not self._servers_up():
            return "neutral", "Shared, but the servers aren't all running", "Friends can join once the servers are up: " \
                "press Play, or Start servers here."
        if test and test["ok"]:
            return "positive", "Friends can join", "Tested from outside %s. Keep this PC and the servers running while " \
                "they play. Your internet address can change, for example when the router restarts; starting the servers " \
                "again takes care of that." % self._when(test["time"])
        return "neutral", "Shared, but not tested from outside yet", "\n\n".join(test["problems"]) if test else ""

    @staticmethod
    def _when(moment):
        minutes = int((time.time() - moment) / 60)
        if minutes < 1:
            return "just now"
        if minutes < 60:
            return "%d minute%s ago" % (minutes, "" if minutes == 1 else "s")
        return datetime.datetime.fromtimestamp(moment).strftime("on %d %b at %H:%M")

    def _last_line(self):
        """What the running command is doing, without the details that only the main window shows."""
        lines = [l.strip() for l in self.p.log_text().splitlines()]
        lines = [l for l in lines if l and not re.match(r"[./(]|Rule|Skipping|success|db  |login  |chat  |game  ", l)]
        return (lines[-1] + "\n\n" if lines else "") + "The main window shows every step."

    def refresh(self):
        """Called when the window's status changes, and for every line a command prints."""
        share, busy, working = self._share(), self.p.busy(), self._working()
        colour, title, details = self._situation()
        self.headline.setText("<span style='color:%s'>&#9679;</span>&nbsp;<b>%s</b>" % (self.p.colours[colour], title))
        self.details.setText(details)
        on, state = bool(share and share.on), share.state if share else None
        self.friends.setVisible(on and not working)
        if on:
            self.address.setText(share.address)
            self.port.setText(str(share.ports.values["login"]))
        game = self.p.status.get("client", False)
        free = bool(share) and not busy and not self.testing and not game
        self.on_btn.setText("Share again" if on else "Share server")
        self.on_btn.setEnabled(free and share.supported())
        self.off_btn.setEnabled(free and state is not None)
        why = "Close the game and its launcher first: this restarts the servers." if game or self.p.playing() else ""
        for button in (self.on_btn, self.off_btn):
            button.setToolTip(why)
        self.test_btn.setEnabled(on and not self.testing and not working and self._servers_up())
        self.by_hand.setEnabled(free)

    def show(self):
        if not self.dialog.isVisible():
            self.error = self.note = ""
            share = self._share()
            self.by_hand.setChecked(bool(share and share.on and share.state.get("manual")))
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        self.refresh()
        self.p.refresh_status()

    # -- buttons -----------------------------------------------------------------------
    def _copy(self):
        self.p.Qt.QApplication.clipboard().setText(self.address.text())
        self.copy_btn.setText("Copied")
        self.p.QtCore.QTimer.singleShot(1500, lambda: self.copy_btn.setText("Copy"))

    def _on(self):
        share = self._share()
        running = any(v in ("running", "starting") for k, v in self.p.status.get("rows", {}).items() if k != "db")
        if not share or not self.p.confirm("Share this server with friends over the internet?",
                                           "\n\n".join(share.question(running)), "Share server"):
            return
        self._command(["on", "--yes"] + (["--manual"] if self.by_hand.isChecked() else []), "Sharing your server")

    def _off(self):
        running = any(v in ("running", "starting") for k, v in self.p.status.get("rows", {}).items() if k != "db")
        if self.p.confirm("Stop sharing your server?", "The ports are closed and your settings put back." + (
                " The servers restart, which disconnects everyone who's playing." if running else ""), "Stop sharing"):
            self._command(["off"], "Stopping sharing")

    def _command(self, args, title):
        self.error = self.note = ""

        def done(code, text):
            if code != 0:
                why = text.rpartition("Error:")[2] if "Error:" in text else text.strip().rpartition("\n")[2]
                self.error = " ".join(why.split()) or "It didn't finish. The main window shows what happened."
            self.note = " ".join(l for l in text.splitlines() if l.startswith("If you forwarded"))
            self._changed()
        self.p.run_command(["share"] + args, title, after=done)
        self.refresh()

    def _test(self):
        self.testing, self.error, self.note = True, "", ""
        self.refresh()

        def work():
            try:
                ShareServer(self.p.r).check()
                error = ""
            except Exception as e:      # shown in the dialog
                error = str(e)
            self.p.results.put(("share", error))
        threading.Thread(target=work, daemon=True).start()

    def result(self, error):
        self.testing, self.error = False, error
        self._changed()

    def _changed(self):
        """Forget what was read before; the window's next status brings the new state."""
        self.p.status.pop("share", None)
        self.p.refresh_status()
        self.refresh()


class ServerSettingsDialog:
    """The server settings in the window: the same as 'aion-py settings' and 'aion-py ports'."""

    def __init__(self, panel):
        self.p = panel
        Qt, QtGui = panel.Qt, panel.QtGui
        self.data = self.ports = None
        self.boxes = {}             # name -> its spin boxes, or its checkbox
        self.shown = {}             # name -> what they showed when loaded
        self.filling = False        # True while many boxes change at once
        self.names = {}             # name -> the widget showing its name, bold once changed
        self.heads = []             # (a group's heading, the names of its settings)
        self.port_boxes, self.port_notes = {}, {}
        dialog = self

        class Dialog(Qt.QDialog):
            def reject(self):               # Close, Escape and the title bar's button
                if dialog.may_close():
                    super().reject()

        d = self.dialog = Dialog(panel.win)
        d.setWindowTitle("Server settings")
        d.setWindowIcon(QtGui.QIcon.fromTheme("configure", QtGui.QIcon.fromTheme("applications-games")))
        d.resize(680, 700)
        col = Qt.QVBoxLayout(d)
        self.note = panel._dim(panel._label(wrap=True))
        col.addWidget(self.note)
        self.tabs = Qt.QTabWidget()
        self.fill_btns = []
        for page, title, fields in ServerSettings.PAGES:
            self.tabs.addTab(self._build_page(page, fields), title)
        self.ports_tab = self.tabs.addTab(self._build_ports(), "Ports")
        self.tabs.currentChanged.connect(self._tab_changed)
        col.addWidget(self.tabs, 1)

        self.footer = Qt.QWidget()
        line = Qt.QHBoxLayout(self.footer)
        line.setContentsMargins(0, 0, 0, 0)
        line.addWidget(panel._label("Preset for all pages"))
        self.preset = Qt.QComboBox()
        self.preset.addItem("Choose...", "")
        for key, title in ServerSettings.PRESETS:
            self.preset.addItem(title, key)
        self.preset.setToolTip("The Hub's presets. They fill in every page except the ports; nothing changes until "
                               "you save.")
        self.preset.activated.connect(lambda _i: self._fill_preset())
        line.addWidget(self.preset)
        line.addStretch(1)
        self.save_btn = self._button("document-save", "Save settings", self._save_settings)
        line.addWidget(self.save_btn)
        col.addWidget(self.footer)
        self.outcome = panel._label(wrap=True)
        self.outcome.setTextFormat(panel.QtCore.Qt.TextFormat.RichText)
        col.addWidget(self.outcome)
        buttons = Qt.QDialogButtonBox(Qt.QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(d.reject)
        for b in buttons.buttons():         # Enter in a box must not close the window
            b.setAutoDefault(False)
        col.addWidget(buttons)

    def _tab_changed(self, index):
        self.outcome.setText("")
        self.footer.setVisible(index != self.ports_tab)
        self.note.setVisible(index != self.ports_tab)

    def may_close(self):
        n = len(self.changes()) + len(self.port_changes())
        return not n or self.p.confirm("Close without saving?", "%d change%s not saved."
                                       % (n, " is" if n == 1 else "s are"), "Close without saving")

    def _button(self, icon, text, action):
        b = self.p.Qt.QPushButton(self.p.QtGui.QIcon.fromTheme(icon), text)
        b.setAutoDefault(False)
        b.clicked.connect(lambda _checked=False: action())
        return b

    def _build_page(self, page_name, fields):
        Qt, QtGui, QtCore, panel = self.p.Qt, self.p.QtGui, self.p.QtCore, self.p
        page = Qt.QWidget()
        col = Qt.QVBoxLayout(page)
        inner = Qt.QWidget()
        grid = Qt.QGridLayout(inner)
        grid.setHorizontalSpacing(12)
        grid.setColumnStretch(0, 1)
        bold = QtGui.QFont(self.dialog.font())
        bold.setBold(True)
        row, group = 0, None
        for f in fields:
            if f.group != group:
                group = f.group
                head = panel._label(group)
                head.setFont(bold)
                head.setContentsMargins(0, 8 if row else 0, 0, 0)
                self.heads.append((head, [x.name for x in fields if x.group == group]))
                grid.addWidget(head, row, 0)
                if row == 0 and page_name == "rates":
                    grid.addWidget(panel._dim(panel._label("Regular")), row, 1)
                    grid.addWidget(panel._dim(panel._label("Premium")), row, 2)
                row += 1
            tip = "%s\n%s" % (f.hint, f.key)
            if f.switch:
                box = Qt.QCheckBox(f.label.replace("&", "&&"))
                box.toggled.connect(lambda _v: self._update_buttons())
                box.setToolTip(tip)
                grid.addWidget(box, row, 0, 1, 3)
                self.boxes[f.name], self.names[f.name] = [box], box
            elif f.kind == "choice":
                name = panel._label(f.label)
                name.setToolTip(tip)
                grid.addWidget(name, row, 0)
                box = Qt.QComboBox()
                for value in f.choices:
                    box.addItem(Setting.choice_label(value), value)
                box.setToolTip(tip)
                box.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
                box.wheelEvent = lambda event: event.ignore()
                box.currentIndexChanged.connect(lambda _i: self._update_buttons())
                grid.addWidget(box, row, 1)
                self.boxes[f.name], self.names[f.name] = [box], name
            elif f.kind == "hours":
                name = panel._label(f.label)
                name.setToolTip(tip)
                grid.addWidget(name, row, 0)
                box = Qt.QLineEdit()
                box.setPlaceholderText("12,19")
                box.setToolTip(tip)
                box.textChanged.connect(lambda _t: self._update_buttons())
                grid.addWidget(box, row, 1)
                self.boxes[f.name], self.names[f.name] = [box], name
            else:
                name = panel._label(f.label)
                name.setToolTip(tip)
                grid.addWidget(name, row, 0)
                self.names[f.name] = name
                boxes = []
                for i in range(2 if f.kind == "rate" else 1):
                    box = Qt.QSpinBox() if f.kind == "int" else Qt.QDoubleSpinBox()
                    if f.kind != "int":
                        box.setDecimals(2)
                    box.setRange(int(f.low) if f.kind == "int" else f.low, int(f.high) if f.kind == "int" else f.high)
                    box.setSingleStep(int(f.step) if f.kind == "int" else f.step)
                    if f.zero is not None:      # one step below the lowest value stands for 0
                        box.setMinimum(f.low - f.step)
                        box.setSpecialValueText(f.zero.capitalize())
                        box.editingFinished.connect(lambda b=box, n=f.step: b.setValue(round(b.value() / n) * n))
                    (box.setPrefix if f.unit == "+" else box.setSuffix)(f.unit)
                    box.setToolTip(tip)
                    # The list scrolls: the wheel must not change a value on the way.
                    box.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
                    box.wheelEvent = lambda event: event.ignore()
                    box.valueChanged.connect(lambda _v: self._update_buttons())
                    grid.addWidget(box, row, 1 + i)
                    boxes.append(box)
                self.boxes[f.name] = boxes
            row += 1
        grid.setRowStretch(row, 1)
        scroll = Qt.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(Qt.QFrame.Shape.NoFrame)
        scroll.setWidget(inner)
        col.addWidget(scroll, 1)
        line = Qt.QHBoxLayout()
        names = [f.name for f in fields]
        for text, preset, tip in (("This page: repack's own", "default", "Fill in what the repack comes with"),
                                  ("Retail rates", "vanilla+", "Fill in the original game's rates")):
            if preset == "default" or page_name == "rates":
                b = self._button("edit-undo", text, lambda p=preset: self._fill(p, names))
                b.setToolTip(tip)
                line.addWidget(b)
                self.fill_btns.append(b)
        line.addStretch(1)
        col.addLayout(line)
        return page

    def _build_ports(self):
        Qt, panel = self.p.Qt, self.p
        page = Qt.QWidget()
        col = Qt.QVBoxLayout(page)
        col.addWidget(panel._dim(panel._label("Change a port only if another program on this PC needs it.", wrap=True)))
        self.stop_row = Qt.QWidget()
        line = Qt.QHBoxLayout(self.stop_row)
        line.setContentsMargins(0, 0, 0, 0)
        self.stop_note = panel._label(wrap=True)
        line.addWidget(self.stop_note, 1)
        self.stop_btn = self._button("media-playback-stop", "Stop servers", panel._on_stop)
        line.addWidget(self.stop_btn)
        col.addWidget(self.stop_row)
        grid = Qt.QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setColumnStretch(0, 1)
        for i, (name, (label, hint)) in enumerate(ServerPorts.LABELS.items()):
            grid.addWidget(panel._label(label), i * 2, 0)
            box = Qt.QSpinBox()
            box.setRange(ServerPorts.lowest_allowed(), 65535)
            box.setGroupSeparatorShown(False)
            box.valueChanged.connect(lambda _v: self._update_buttons())
            grid.addWidget(box, i * 2, 1)
            note = panel._dim(panel._label(hint, wrap=True), small=True)
            note.setContentsMargins(0, 0, 0, 6)
            grid.addWidget(note, i * 2 + 1, 0, 1, 2)
            self.port_boxes[name], self.port_notes[name] = box, note
        col.addLayout(grid)
        self.sync = Qt.QCheckBox()
        self.sync.toggled.connect(lambda _v: self._update_buttons())
        col.addWidget(self.sync)
        self.ports_note = panel._label(wrap=True)
        col.addWidget(self.ports_note)
        col.addStretch(1)
        line = Qt.QHBoxLayout()
        self.ports_default_btn = self._button("edit-undo", "Standard ports", self._fill_ports)
        self.save_ports = self._button("document-save", "Save ports", self._save_ports)
        line.addWidget(self.ports_default_btn)
        line.addStretch(1)
        line.addWidget(self.save_ports)
        col.addLayout(line)
        return page

    # -- showing what's in the files -----------------------------------------------
    def load(self, settings=True, ports=True):
        """Read the files again. Saving the ports keeps what you typed on the other pages."""
        try:
            if settings:
                self.data = ServerSettings(self.p.r)
                self._show_values(self.data.values)
                for name, boxes in self.boxes.items():
                    for widget in boxes + [self.names[name]]:
                        widget.setVisible(name in self.data.known)
                for head, names in self.heads:
                    head.setVisible(any(name in self.data.known for name in names))
                self.shown = {name: self._text(name) for name in self.boxes}
            if ports:
                self.ports = ServerPorts(self.p.r)
                for name, box in self.port_boxes.items():
                    box.setValue(self.ports.values[name])
                launcher = self.ports.launcher()
                local = self.ports.launcher_is_local()
                self.sync.setEnabled(local)
                self.sync.setChecked(local)
                self.sync.setText("Also change the login port in the game launcher (now %d)" % launcher[1] if local
                                  else "The game launcher connects to another server (%s)" % launcher[0] if launcher
                                  else "The game launcher's connection settings weren't found")
        except (AionError, OSError) as e:
            self._say("negative", str(e))
        self._update_buttons()

    def _show_values(self, values):
        self.filling = True
        try:
            self._set_boxes(values)
        finally:
            self.filling = False

    def _set_boxes(self, values):
        for name, value in values.items():
            f, boxes = ServerSettings.BY_NAME[name], self.boxes[name]
            if f.switch:
                boxes[0].setChecked(f.is_on(value))
                continue
            if f.kind == "choice":
                boxes[0].setCurrentIndex(max(0, boxes[0].findData(value)))
                continue
            if f.kind == "hours":
                boxes[0].setText(value)
                continue
            parts = [p.strip() for p in value.split(",")]
            for i, box in enumerate(boxes):
                try:
                    number = float(parts[min(i, len(parts) - 1)])
                except ValueError:          # something odd typed in the file; the box can replace it
                    number = box.minimum()
                box.setValue(int(number) if f.kind == "int" else number)

    def _text(self, name):
        f, boxes = ServerSettings.BY_NAME[name], self.boxes[name]
        if f.switch:
            return f.switched(boxes[0].isChecked())
        if f.kind == "choice":
            return boxes[0].currentData()
        if f.kind == "hours":
            return f.tidy(boxes[0].text())
        if f.zero is not None:
            slots = round(boxes[0].value() / f.step) * f.step
            return str(slots) if slots >= f.low else "0"
        if f.kind == "int":
            return str(boxes[0].value())
        text = [Setting.number(b.value()) for b in boxes]
        if f.kind == "rate":                # keep the values of further membership levels
            text += [p.strip() for p in self.data.values[name].split(",")[2:]]
        return ", ".join(text)

    def changes(self):
        if self.data is None:
            return {}
        return {name: self._text(name) for name in self.boxes if self._text(name) != self.shown.get(name)}

    def port_changes(self):
        if self.ports is None:
            return {}
        return {name: box.value() for name, box in self.port_boxes.items() if box.value() != self.ports.values[name]}

    def _update_buttons(self):
        if self.filling:
            return
        if self.data is None or self.ports is None:
            for b in [self.save_btn, self.preset, self.save_ports, self.ports_default_btn] + self.fill_btns:
                b.setEnabled(False)
            return
        busy, status = self.p.busy(), self.p.status
        rows = status.get("rows", {})
        up = any(rows.get(s.name) in ("running", "starting") for s in SERVERS)
        ok = self.data.available()
        changes = self.changes()
        self.note.setText(
            "This repack version has no aetherfall-mods.properties. Update the repack to change these settings here."
            if not ok else "Bold: different from the repack's own settings. " +
            ("The servers are running, so changes apply after you restart them." if up else
             "Changes apply the next time the servers start."))
        no_xp = self.boxes[ServerSettings.NO_XP][0].isChecked()
        for name, boxes in self.boxes.items():
            for box in boxes:
                box.setEnabled(ok and not busy and not (no_xp and name in ServerSettings.XP_RATES))
            now = changes.get(name, self.data.values[name])
            f = ServerSettings.BY_NAME[name]
            differs = f.is_on(now) != f.is_on(self.data.base[name]) if f.switch else now != self.data.base[name]
            font = self.names[name].font()
            if font.bold() != differs:
                font.setBold(differs)
                self.names[name].setFont(font)
        for b in self.fill_btns + [self.preset]:
            b.setEnabled(ok and not busy)
        self.save_btn.setEnabled(ok and not busy and bool(changes))
        self.save_btn.setText("Save %d change%s" % (len(changes), "" if len(changes) == 1 else "s")
                              if changes else "Save settings")

        stopped = bool(status) and not up and not status.get("client") and not status.get("error")
        self.stop_row.setVisible(bool(status) and not stopped)
        self.stop_btn.setVisible(up)
        self.stop_btn.setEnabled(self.p.stop_btn.isEnabled())
        self.stop_note.setText(status.get("error") or (
            "The servers are running. Stop them to change their ports." if up else
            "The game is open. Close it to change the ports."))
        for box in self.port_boxes.values():
            box.setEnabled(stopped and not busy)
        self.sync.setEnabled(stopped and not busy and self.ports.launcher_is_local())
        values = {name: box.value() for name, box in self.port_boxes.items()}
        problem = self.ports.clash(values)
        self.ports_note.setText(problem or ("Saving fixes this: " + "; ".join(self.ports.problems)
                                            if self.ports.problems else ""))
        launcher = self.ports.launcher()
        resync = self.sync.isChecked() and bool(launcher) and launcher[1] != values["login"]
        in_use = listening_ports() if stopped else set()
        for name, note in self.port_notes.items():
            standard, hint = ServerPorts.DEFAULTS[name], ServerPorts.LABELS[name][1]
            note.setText(hint + ("" if values[name] == standard else " Standard: %d." % standard)
                         + (" Another program is using this port now." if values[name] in in_use else ""))
        self.ports_default_btn.setEnabled(stopped and not busy)
        self.save_ports.setEnabled(stopped and not busy and not problem
                                   and bool(self.port_changes() or self.ports.problems or resync))

    def refresh(self):
        """Called when the window's status changes."""
        if self.dialog.isVisible():
            self._update_buttons()

    def show(self):
        if not self.dialog.isVisible():
            self.outcome.setText("")
            self.load()
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    # -- buttons -------------------------------------------------------------------
    def _fill(self, preset, names):
        values = self.data.preset(preset)
        self._show_values({name: values[name] for name in names if name in values})
        self._update_buttons()

    def _fill_preset(self):
        key = self.preset.currentData()
        self.preset.setCurrentIndex(0)
        if key:
            self._fill(key, list(self.boxes))
            title = dict(ServerSettings.PRESETS)[key]
            self._say("positive", "Filled in \"%s\". Save to use it." % title if self.changes()
                      else "\"%s\" is what you already have." % title)

    def _fill_ports(self):
        for name, box in self.port_boxes.items():
            box.setValue(ServerPorts.DEFAULTS[name])
        self._update_buttons()

    def _save_settings(self):
        for name, value in self.changes().items():
            if not value:
                self._say("negative", "%s needs at least one hour from 0 to 23." % ServerSettings.BY_NAME[name].label)
                return
        changes = ["%s=%s" % (n, v.replace(" ", "")) for n, v in self.changes().items()]
        if changes:
            self.outcome.setText("")
            self.p.run_command(["settings", "set"] + changes, "Saving the server settings",
                               after=lambda code, text: self._saved(code, text, settings=True))

    def _save_ports(self):
        args = ["ports", "set"] + ["%s=%d" % kv for kv in self.port_changes().items()]
        if not self.sync.isChecked():
            args.append("--no-launcher")
        self.outcome.setText("")
        self.p.run_command(args, "Saving the server ports",
                           after=lambda code, text: self._saved(code, text, ports=True))

    def _say(self, colour, text):
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self.outcome.setText("<span style='color:%s'>%s</span>" % (self.p.colours[colour], text))

    def _saved(self, code, text, settings=False, ports=False):
        lines = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("$")]
        if code == 0:
            notes = [l for l in lines if l.startswith(("Saved", "Those", "That's", "!"))]
            self._say("positive", " ".join(notes) or "Saved.")
            self.load(settings=settings, ports=ports)
        else:
            self._say("negative", " ".join([l for l in lines if l.startswith("Error:")] or lines[-1:]
                                           or ["Nothing was saved."]))
            self._update_buttons()



def cmd_gui(ctx):
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
            or os.environ.get("QT_QPA_PLATFORM") == "offscreen"):
        raise AionError("The window needs a desktop session. Every button is also a command: see '%s --help'."
                        % nice_path(SCRIPT_PATH))
    qt = load_qt()
    if qt is None:
        raise AionError("The window needs Qt 6 for Python, which makes it follow your Plasma theme. "
                        "Install it with: sudo pacman -S python-pyqt6")
    QtCore, QtGui, QtWidgets = qt
    if ctx.args.shortcut:
        install_gui_shortcut(ctx.repack)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([sys.argv[0]])
    app.setApplicationName("Aion Aetherfall Control")
    app.setDesktopFileName("aion-aetherfall-control")
    panel = ControlPanel(ctx, QtCore, QtGui, QtWidgets)
    panel.start()
    app.exec()


def build_parser():
    p = argparse.ArgumentParser(
        prog="aion-py", description="Run the Aion Aetherfall repack on Windows.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Everyday use: 'aion-py play' to start and play, 'aion-py stop' when you're done.")
    p.add_argument("--repack", help="repack folder (overrides aion.conf)")
    p.add_argument("--version", action="version", version="aion.py " + TOOL_VERSION)
    sub = p.add_subparsers(dest="command", metavar="command")

    def add(name, func, help_text):
        sp = sub.add_parser(name, help=help_text, description=help_text)
        sp.set_defaults(func=func)
        sp.add_argument("--pause", action="store_true", help=argparse.SUPPRESS)
        return sp

    sp = add("play", cmd_play, "start whatever isn't running, then open the game")
    sp.add_argument("--allow-db-upgrade", action="store_true", help="allow a newer MariaDB to upgrade the data")
    how = sp.add_mutually_exclusive_group()
    how.add_argument("--stop-after", action="store_true",
                     help="wait, and save and stop the servers when the launcher and game close")
    how.add_argument("--no-servers", action="store_true",
                     help="open only the launcher and leave your servers off, to play on someone else's server")
    sp = add("start", cmd_start, "start the database and servers without opening the game")
    sp.add_argument("--allow-db-upgrade", action="store_true", help="allow a newer MariaDB to upgrade the data")
    sp.add_argument("--db-only", action="store_true", help="only the database, not the servers")
    sp = add("stop", cmd_stop, "save and stop the servers and the database")
    sp.add_argument("--force", action="store_true", help="don't ask if the game is still open")
    sp.add_argument("--keep-db", action="store_true", help="leave the database running")
    add("status", cmd_status, "show what's running and its memory use")
    sp = add("logs", cmd_logs, "show recent server log lines")
    sp.add_argument("server", nargs="?", choices=["login", "chat", "game", "db"], help="one server only")
    sp.add_argument("-n", "--lines", type=int, default=30)
    sp.add_argument("-e", "--errors", action="store_true", help="show server_errors.log instead")
    sp.add_argument("-f", "--follow", action="store_true", help="keep showing new lines")
    sp = add("update", cmd_update, "download and install the latest repack update")
    sp.add_argument("--check", action="store_true", help="only check whether an update exists")
    sp.add_argument("--patch", help="install from a downloaded Aetherfall-Patch-*.json/.zip")
    sp.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    sp = add("verify", cmd_verify, "check the install against FILES.json")
    sp.add_argument("--repair", action="store_true", help="restore damaged files from the update server")
    sp = add("make-admin", cmd_make_admin, "give a game account admin rights, or take them away")
    sp.add_argument("account", nargs="?", help="account name (log in once first); leave it out to list the accounts")
    sp.add_argument("--remove", action="store_true", help="make it a normal player again")
    sp = add("mail-item", cmd_mail_item, "send an item (or kinah) to a character as an in-game letter")
    sp.add_argument("character", help="character name")
    sp.add_argument("item_id", type=int, help="item ID, e.g. 162000002 (kinah: 182400001)")
    sp.add_argument("count", type=int, nargs="?", default=1, help="amount (default 1)")
    sp.add_argument("--yes", action="store_true", help="don't ask before sending")
    add("db", cmd_db, "open a MariaDB console on the game database")
    add("prepare-client", cmd_prepare_client, "update the client's mod paths for this folder (the launcher does too)")
    sp = add("hd-textures", cmd_hd_textures, "switch the optional HD world textures on or off")
    sp.add_argument("action", choices=["status", "on", "off"], help="status, on or off")
    sp.add_argument("zip", nargs="?", help="the downloaded Aetherfall-HD-Textures-*.zip (for 'on')")
    sp = add("web-fix", cmd_web_fix, "fix for the in-game web windows on someone else's shared server (on by itself)")
    sp.add_argument("action", nargs="?", default="status", choices=["status", "on", "off"], help="status, on or off")
    sp = add("glamour-skin", cmd_glamour_skin, "switch the repack's glossy 'Glamour skin' character textures on or off")
    sp.add_argument("action", choices=["status", "on", "off"], help="status, on or off")
    sp = add("reshade", cmd_reshade, "ReShade-style effects through vkBasalt: the repack's, FSR sharpening, or your own")
    sp.add_argument("action", choices=["status", "on", "repack", "sharpen", "custom", "off"],
                    help="status, on (the repack's effects), sharpen (FSR sharpening only), custom (your own) or off")
    sp.add_argument("strength", type=float, nargs="?", help="sharpening strength, 0 (gentlest) to 1 (sharpest)")
    sp = add("renderer", cmd_renderer, "how Direct3D 9 is translated: dxvk (default) or wined3d (fallback)")
    sp.add_argument("choice", nargs="?", default="status", choices=["status", "dxvk", "wined3d"])
    sp = add("shaders", cmd_shaders, "who compiles the game's shaders (microsoft or wine); rebuild clears the cache")
    sp.add_argument("choice", nargs="?", default="status", choices=["status", "microsoft", "wine", "rebuild"])
    sp = add("performance", cmd_performance,
             "server performance profile: full, light or minimal (shared with the Windows tool)")
    sp.add_argument("profile", nargs="?", default="status", choices=["status", "show", "full", "light", "minimal"],
                    help="status (default), show, full, light or minimal")
    sp = add("settings", cmd_settings, "every server setting in the Hub's Mods Config: rates, stores, bots, world, QoL")
    sp.add_argument("action", nargs="?", default="show", choices=["show", "set", "preset"],
                    help="show (default), set or preset")
    sp.add_argument("values", nargs="*", metavar="value",
                    help="for show: page names (%s); for set: name=value; for preset: %s"
                         % (", ".join(p[0] for p in ServerSettings.PAGES),
                            ", ".join(p[0] for p in ServerSettings.PRESETS)))
    sp = add("rates", cmd_rates, "XP, drop, kinah, gathering, AP, DP and enchanting rates (shared with the Hub)")
    sp.add_argument("action", nargs="?", default="show", choices=["show", "set", "preset"],
                    help="show (default), set or preset")
    sp.add_argument("values", nargs="*", metavar="name=value",
                    help="for set: e.g. xp.solo=3 drop=2,4 (regular,premium) or drop=default; "
                         "for preset: default (the repack's own rates) or retail")
    sp = add("ports", cmd_ports, "the servers' ports (shared with the Hub)")
    sp.add_argument("action", nargs="?", default="show", choices=["show", "set", "default"],
                    help="show (default), set, or default (back to the standard ports)")
    sp.add_argument("values", nargs="*", metavar="name=port",
                    help="for set: e.g. login-bridge=9015 web=8191 (names: %s)" % ", ".join(ServerPorts.DEFAULTS))
    sp.add_argument("--no-launcher", action="store_true", help="don't change the login port in the game launcher")
    sp = add("share", cmd_share, "let friends join your server over the internet (like the Hub's Share Server)")
    sp.add_argument("action", nargs="?", default="status", choices=["status", "on", "off", "check"],
                    help="status (default), on, off (closes everything and puts your settings back), or check (tests it "
                         "from outside)")
    sp.add_argument("-y", "--yes", action="store_true", help="for on: don't ask before sharing")
    sp.add_argument("--force", action="store_true", help="restart the servers even if the game is open")
    sp.add_argument("--manual", action="store_true",
                    help="for on: don't ask the router to open the ports; you've forwarded them yourself")
    sp.add_argument("--no-firewall", action="store_true", help="for on: leave this PC's firewall alone")
    sp = add("disk-writes", cmd_disk_writes, "fewer database and log writes, for SSDs (shared with the Windows tool)")
    sp.add_argument("action", nargs="?", default="status", choices=["status", "on", "off"], help="status, on or off")
    sp = add("lutris", cmd_lutris, "add Aion Aetherfall to Lutris (it opens the control window)")
    sp.add_argument("--play", action="store_true",
                    help="make the entry start the game directly instead ('play --stop-after')")
    add("remove-shortcuts", cmd_remove_shortcuts, "remove aion.py's entries from the Start menu")
    sp = add("gui", cmd_gui, "open a window with the servers, Play and the settings")
    sp.add_argument("--shortcut", action="store_true", help="also add it to the Start menu")
    sp = add("winetricks", cmd_winetricks, "install Windows components into the game's Wine prefix (e.g. dotnet48)")
    sp.add_argument("verbs", nargs="+", metavar="component", help="winetricks name, e.g. dotnet48")
    add("stop-wine", cmd_stop_wine, "close leftover Proton programs (e.g. the Windows database)")
    sp = add("setup", cmd_setup, "check the setup, optionally add Play to the Start menu")
    sp.add_argument("--shortcut", action="store_true", help="add 'Aion Aetherfall' to the Start menu")
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        desktop = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        if desktop and not sys.stdin.isatty() and not sys.stdout.isatty():
            # Double-clicked in a file manager: there's no terminal to show anything, so open the window.
            args = parser.parse_args(list(sys.argv[1:] if argv is None else argv) + ["gui"])
        else:
            parser.print_help()
            say("")
            say("To open the window instead: %s gui   (add --shortcut to put it in the Start menu)"
                % nice_path(SCRIPT_PATH))
            return 0
    code = 0
    try:
        ctx = Context(args)
        args.func(ctx)
    except AionError as e:
        say(red("Error: ") + str(e))
        desktop_notify("Error: %s" % e, urgent=True)
        code = 1
    except KeyboardInterrupt:
        say("")
        say(yellow("Interrupted.") + " Anything already started keeps running; 'aion-py status' shows it.")
        code = 130
    finally:
        if getattr(args, "pause", False) and sys.stdin.isatty():
            try:
                input(dim("Press Enter to close..."))
            except EOFError:
                pass
    return code


# ==========================================================================
# Windows. Everything above is the same code as the Linux aion.py. This part replaces what talks to the
# system: programs and ports, the repack's own Java and MariaDB, the firewall, and starting the game.
# The servers are started so that the Hub sees them as its own and can stop them, and the other way round.
# ==========================================================================

import ctypes
import msvcrt
import winreg
from ctypes import wintypes

FROZEN = bool(getattr(sys, "frozen", False))
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
STOP_CONSOLE = "_stop-console"          # our own helper command, see stop_console

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_psapi = ctypes.WinDLL("psapi", use_last_error=True)
_iphlp = ctypes.WinDLL("iphlpapi")
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
        (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                       "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                                       "PagefileUsage", "PeakPagefileUsage")]


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD)] + [
        (n, ctypes.c_ulonglong) for n in ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                                          "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]


class MIB_IPFORWARDROW(ctypes.Structure):
    _fields_ = [(n, wintypes.DWORD) for n in (
        "dwForwardDest", "dwForwardMask", "dwForwardPolicy", "dwForwardNextHop", "dwForwardIfIndex", "dwForwardType",
        "dwForwardProto", "dwForwardAge", "dwForwardNextHopAS", "dwForwardMetric1", "dwForwardMetric2",
        "dwForwardMetric3", "dwForwardMetric4", "dwForwardMetric5")]


class MIB_IFROW(ctypes.Structure):
    _fields_ = [("wszName", wintypes.WCHAR * 256), ("dwIndex", wintypes.DWORD), ("dwType", wintypes.DWORD),
                ("dwMtu", wintypes.DWORD), ("dwSpeed", wintypes.DWORD), ("dwPhysAddrLen", wintypes.DWORD),
                ("bPhysAddr", ctypes.c_ubyte * 8)] + [("d%d" % i, wintypes.DWORD) for i in range(15)] + [
                    ("bDescr", ctypes.c_ubyte * 256)]


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]


class INPUT_RECORD(ctypes.Structure):        # only its keyboard form
    _fields_ = [("EventType", wintypes.WORD), ("pad", wintypes.WORD), ("bKeyDown", wintypes.BOOL),
                ("wRepeatCount", wintypes.WORD), ("wVirtualKeyCode", wintypes.WORD),
                ("wVirtualScanCode", wintypes.WORD), ("UnicodeChar", wintypes.WCHAR),
                ("dwControlKeyState", wintypes.DWORD)]


def _api(lib, name, result, *args):
    f = getattr(lib, name)
    f.restype, f.argtypes = result, list(args)
    return f


_OpenProcess = _api(_k32, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_CloseHandle = _api(_k32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_WaitForSingleObject = _api(_k32, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
_TerminateProcess = _api(_k32, "TerminateProcess", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
_GetExitCodeProcess = _api(_k32, "GetExitCodeProcess", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_Snapshot = _api(_k32, "CreateToolhelp32Snapshot", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
_Process32First = _api(_k32, "Process32FirstW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
_Process32Next = _api(_k32, "Process32NextW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W))
_ImageName = _api(_k32, "QueryFullProcessImageNameW", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
                  wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
_ProcessInfo = _api(_ntdll, "NtQueryInformationProcess", ctypes.c_long, wintypes.HANDLE, ctypes.c_int,
                    ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG))
_ReadMemory = _api(_k32, "ReadProcessMemory", wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_size_t, ctypes.c_void_p)
_MemoryInfo = _api(_psapi, "GetProcessMemoryInfo", wintypes.BOOL, wintypes.HANDLE,
                   ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD)
_TcpTable = _api(_iphlp, "GetExtendedTcpTable", wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                 wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG)
_GetBestRoute = _api(_iphlp, "GetBestRoute", wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                     ctypes.POINTER(MIB_IPFORWARDROW))
_GetIfEntry = _api(_iphlp, "GetIfEntry", wintypes.DWORD, ctypes.POINTER(MIB_IFROW))
_SendARP = _api(_iphlp, "SendARP", wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                ctypes.POINTER(wintypes.ULONG))
_ShellExecuteEx = _api(_shell32, "ShellExecuteExW", wintypes.BOOL, ctypes.POINTER(SHELLEXECUTEINFOW))
_MessageBox = _api(_user32, "MessageBoxW", ctypes.c_int, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT)
_ConsoleList = _api(_k32, "GetConsoleProcessList", wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD)
_AttachConsole = _api(_k32, "AttachConsole", wintypes.BOOL, wintypes.DWORD)
_FreeConsole = _api(_k32, "FreeConsole", wintypes.BOOL)
_SetCtrlHandler = _api(_k32, "SetConsoleCtrlHandler", wintypes.BOOL, ctypes.c_void_p, wintypes.BOOL)
_CtrlEvent = _api(_k32, "GenerateConsoleCtrlEvent", wintypes.BOOL, wintypes.DWORD, wintypes.DWORD)
_CreateFile = _api(_k32, "CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                   ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
_WriteConsoleInput = _api(_k32, "WriteConsoleInputW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(INPUT_RECORD),
                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
_DriveType = _api(_k32, "GetDriveTypeW", wintypes.UINT, wintypes.LPCWSTR)
_GetStdHandle = _api(_k32, "GetStdHandle", wintypes.HANDLE, wintypes.DWORD)
_GetConsoleMode = _api(_k32, "GetConsoleMode", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
_SetConsoleMode = _api(_k32, "SetConsoleMode", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD)
_INVALID = ctypes.c_void_p(-1).value
_QUERY, _SYNCHRONIZE, _TERMINATE = 0x1000, 0x100000, 1      # 0x1000: PROCESS_QUERY_LIMITED_INFORMATION


if not _ConsoleList((wintypes.DWORD * 1)(), 1):
    # Without a console of our own, every program we run would open one.
    class _QuietPopen(subprocess.Popen):
        def __init__(self, *args, **kw):
            if not kw.get("creationflags"):
                kw["creationflags"] = CREATE_NO_WINDOW
            super().__init__(*args, **kw)

    subprocess.Popen = _QuietPopen


def self_command():
    """How to run this program's commands from another process."""
    if FROZEN:
        return [SCRIPT_PATH]
    exe = sys.executable
    plain = os.path.join(os.path.dirname(exe), "python.exe")
    if os.path.basename(exe).lower() == "pythonw.exe" and os.path.isfile(plain):
        exe = plain                 # pythonw.exe has no output
    return [exe, SCRIPT_PATH]


def system32(*parts):
    return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", *parts)


def nice_path(path):
    try:
        rel = os.path.relpath(path)
    except ValueError:              # another drive
        return path
    if rel.startswith(".."):
        return path
    return rel if os.sep in rel else "." + os.sep + rel


def same_path(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def total_memory_bytes():
    m = MEMORYSTATUSEX(dwLength=ctypes.sizeof(MEMORYSTATUSEX))
    return m.ullTotalPhys if _k32.GlobalMemoryStatusEx(ctypes.byref(m)) else 0


# -- programs ---------------------------------------------------------------

def process_list():
    """[(process id, its parent's, program name)]"""
    found, snap = [], _Snapshot(2, 0)
    if snap in (None, _INVALID):
        return found
    try:
        entry = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
        more = _Process32First(snap, ctypes.byref(entry))
        while more:
            found.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile))
            more = _Process32Next(snap, ctypes.byref(entry))
    finally:
        _CloseHandle(snap)
    return found


@contextlib.contextmanager
def open_process(pid, access=_QUERY):
    """A handle to a process, or None."""
    handle = _OpenProcess(access, False, pid) if pid else None
    try:
        yield handle
    finally:
        if handle:
            _CloseHandle(handle)


def proc_image(pid):
    """The full path of a process's program."""
    with open_process(pid) as h:
        if h:
            size = wintypes.DWORD(32768)
            text = ctypes.create_unicode_buffer(size.value)
            if _ImageName(h, 0, text, ctypes.byref(size)):
                return text.value
    return ""


def proc_cmdline(pid):
    with open_process(pid) as h:
        if h:
            need = wintypes.ULONG(0)
            _ProcessInfo(h, 60, None, 0, ctypes.byref(need))        # 60: ProcessCommandLineInformation
            if 0 < need.value < 1 << 20:
                raw = ctypes.create_string_buffer(need.value)
                if _ProcessInfo(h, 60, raw, need.value, ctypes.byref(need)) == 0:
                    text = UNICODE_STRING.from_buffer(raw)
                    return ctypes.wstring_at(text.Buffer, text.Length // 2) if text.Buffer else ""
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return ""
    with open_process(pid, 0x410) as h:         # Windows before 8.1, and Wine: read it from the process itself
        def read(address, size):
            data = ctypes.create_string_buffer(size)
            if not h or not address or not _ReadMemory(h, address, data, size, None):
                raise OSError
            return data.raw

        basic = (ctypes.c_size_t * 6)()
        try:
            if not h or _ProcessInfo(h, 0, basic, ctypes.sizeof(basic), None) != 0:
                return ""
            parameters = int.from_bytes(read(basic[1] + 0x20, 8), "little")
            size = int.from_bytes(read(parameters + 0x70, 2), "little")
            return read(int.from_bytes(read(parameters + 0x78, 8), "little"), size).decode("utf-16-le", "replace")
        except OSError:
            return ""


def proc_rss(pid):
    with open_process(pid) as h:
        info = PROCESS_MEMORY_COUNTERS(cb=ctypes.sizeof(PROCESS_MEMORY_COUNTERS))
        return info.WorkingSetSize if h and _MemoryInfo(h, ctypes.byref(info), info.cb) else 0


def pid_alive(pid):
    with open_process(pid) as h:
        code = wintypes.DWORD()
        return bool(h and _GetExitCodeProcess(h, ctypes.byref(code)) and code.value == 259)     # STILL_ACTIVE


def windows_programs(*names):
    """The processes whose program has one of these names."""
    wanted = {n.lower() for n in names}
    return [pid for pid, _, name in process_list() if name.lower() in wanted and pid != os.getpid()]


def kill_process(pid):
    with open_process(pid, _TERMINATE) as h:
        return bool(h and _TerminateProcess(h, 1))


# -- ports ------------------------------------------------------------------

def tcp_listeners():
    """[(port, process id, whether other PCs can connect)]"""
    found = []
    for family, row, address, port, pid in ((socket.AF_INET, 24, (4, 8), 8, 20), (socket.AF_INET6, 56, (0, 16), 20, 52)):
        size = wintypes.DWORD(0)
        for _ in range(5):
            data = ctypes.create_string_buffer(size.value or 1)
            error = _TcpTable(data, ctypes.byref(size), False, int(family), 3, 0)   # 3: listeners and their owners
            if error != 122:                                                        # 122: the table grew
                break
        if error:
            continue
        raw = data.raw
        for i in range(int.from_bytes(raw[:4], "little")):
            r = raw[4 + i * row:4 + (i + 1) * row]
            local = r[address[0]:address[1]]
            own = local[0] == 127 if family == socket.AF_INET else local == b"\0" * 15 + b"\1"
            found.append((int.from_bytes(r[port:port + 2], "big"), int.from_bytes(r[pid:pid + 4], "little"), not own))
    return found


def listening_ports():
    return {port for port, _, _ in tcp_listeners()}


def port_listener_names(port):
    names = {pid: name for pid, _, name in process_list()}
    return {proc_image(pid) or names.get(pid) or "process %d" % pid for p, pid, _ in tcp_listeners() if p == port}


def open_to_network(port):
    return any(p == port and public for p, _, public in tcp_listeners())


# -- running things as administrator -------------------------------------------

def is_admin():
    return bool(_shell32.IsUserAnAdmin())


def shell_execute(program, args=(), folder=None, verb=None, wait=False, show=1):
    """Start a program the way Explorer does. Its exit code with wait, otherwise True; None if it didn't start."""
    info = SHELLEXECUTEINFOW(cbSize=ctypes.sizeof(SHELLEXECUTEINFOW), fMask=0x40 | 0x400, lpVerb=verb, lpFile=program,
                             lpParameters=subprocess.list2cmdline(args), lpDirectory=folder, nShow=show)
    if not _ShellExecuteEx(ctypes.byref(info)):
        return None
    if not info.hProcess:
        return None if wait else True
    try:
        if not wait:
            return True
        _WaitForSingleObject(info.hProcess, 0xFFFFFFFF)
        code = wintypes.DWORD()
        return code.value if _GetExitCodeProcess(info.hProcess, ctypes.byref(code)) else None
    finally:
        _CloseHandle(info.hProcess)


def as_root(commands, reason):
    """Run commands as administrator; Windows asks for permission for each. False if that didn't work out."""
    asks = "" if is_admin() else " Windows asks for your permission, for:"
    say("  %s%s" % (reason, asks))
    for c in commands:
        say(dim("      " + subprocess.list2cmdline([os.path.basename(c[0])] + c[1:])))
    for c in commands:
        code = subprocess.call(c, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) if is_admin() \
            else shell_execute(c[0], c[1:], verb="runas", wait=True, show=0)
        if code != 0:
            return False
    return True


def admin_tool(name):
    path = system32(name + ".exe")
    return path if os.path.isfile(path) else None


# -- stopping a server: Ctrl+C in its console, as the Hub does -----------------

def console_processes():
    ids = (wintypes.DWORD * 64)()
    n = _ConsoleList(ids, 64)
    return set(ids[:n]) if 0 < n <= 64 else None


def stop_console(pid, timeout):
    """Runs in a process of its own (STOP_CONSOLE), because a process has one console at most. Presses Ctrl+C in the
    console of a server and waits until it has saved and quit. If it was started from a start.bat window, by the Hub
    or by hand, that window is closed too. Returns 0, or 3: no access, 4: another program is in there, 5: still running."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    _FreeConsole()
    if not _AttachConsole(pid):
        return 3
    _SetCtrlHandler(None, True)
    table = {p: (parent, name.lower()) for p, parent, name in process_list()}
    shells, parent = [], table.get(pid, (0, ""))[0]
    while len(shells) < 4 and table.get(parent, (0, ""))[1] == "cmd.exe" and parent not in shells:
        shells.append(parent)
        parent = table[parent][0]
    inside = console_processes()
    if inside is None or pid not in inside or inside - {os.getpid(), pid} - set(shells):
        return 4
    shells = [s for s in shells if s in inside]
    with open_process(pid, _QUERY | _SYNCHRONIZE) as server:
        if not server or not _CtrlEvent(0, 0):
            return 3
        if _WaitForSingleObject(server, int(timeout * 1000)) != 0:
            return 5
    # start.bat now asks "Terminate batch job (Y/N)?", or waits for a key.
    answer = (INPUT_RECORD * 4)(*[INPUT_RECORD(1, 0, down, 1, ord(c), 0, c, 0) for c in "Y\r" for down in (1, 0)])
    for _ in range(20):
        if not any(pid_alive(s) for s in shells):
            break
        window = _CreateFile("CONIN$", 0xC0000000, 3, None, 3, 0, None)
        if window in (None, _INVALID):
            break
        done = wintypes.DWORD()
        _WriteConsoleInput(window, answer, 4, ctypes.byref(done))
        _CloseHandle(window)
        time.sleep(0.25)
    return 0


# --------------------------------------------------------------------------
# The repack folder and the settings file
# --------------------------------------------------------------------------

CONFIG_TEMPLATE = """\
# Settings for aion.py. Delete this file to detect everything again.

[paths]
# The repack folder (the one containing REPACK.json, Client and Server).
repack = {repack}

[servers]
# Game server memory limit, e.g. 4g. Empty = the repack's default (25% of RAM),
# or AETHERFALL_GS_MAX_HEAP in Server/game-server/config/jvm-options.cmd.
game_max_heap =
"""


def find_repack_candidates(extra=()):
    home = os.path.expanduser("~")
    patterns = []
    for base in list(extra) + [SCRIPT_DIR, os.getcwd()]:
        patterns += [(base,), (base, "*"), (os.path.dirname(base),), (os.path.dirname(base), "Aetherfall*")]
    bases = [home] + [os.path.join(home, d) for d in ("Games", "Desktop", "Documents", "Downloads")]
    bases += [d for d in ("%s:\\" % c for c in "CDEFGHIJKLMNOPQRSTUVWXYZ") if _DriveType(d) in (2, 3)]
    for base in bases:
        patterns += [(base, "*"), (base, "Games", "*"), (base, "*", "Aetherfall*")]
    found = []
    for pattern in patterns:
        for hit in glob.glob(os.path.join(glob.escape(pattern[0]), *pattern[1:] + ("REPACK.json",))):
            root = os.path.abspath(os.path.dirname(hit))
            if os.path.normcase(root) not in map(os.path.normcase, found) and os.path.isdir(os.path.join(root, "Server")):
                found.append(root)

    def ver(root):
        try:
            return version_key(json_get_ci(read_json(os.path.join(root, "release.json")), "Version", "0"))
        except (OSError, ValueError):
            return (0, -1, -1, -1)
    return sorted(found, key=ver, reverse=True)


def ensure_config(quiet=False):
    cfg = load_config()
    if cfg is not None:
        return cfg
    repacks = find_repack_candidates()
    repack = repacks[0] if repacks else ""
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(CONFIG_TEMPLATE.format(repack=repack))
    except OSError as e:
        raise AionError("Couldn't write %s (%s). Put this program in a folder you can change, not in Program Files."
                        % (CONFIG_PATH, e.strerror))
    if not quiet and repack:
        say(dim("First run: saved detected settings to %s" % CONFIG_PATH))
        say(dim("  repack: %s" % repack))
    return load_config()


class Repack(Repack):
    def __init__(self, root):
        super().__init__(root)
        # Like the Hub, keep the path as it was given: realpath changes a folder behind a subst drive or a link.
        self.root = os.path.abspath(os.path.expanduser(root))
        self.db_root = self.p("Server", "database")
        self.data_dir = self.p("Server", "database", "data")
        linux = self.p("Server", ".linux")          # shared with the Linux aion.py, if the folder is used there too
        self.state_dir = linux if os.path.isdir(linux) else self.p("Server", ".aion-py")
        self.logs_dir = os.path.join(self.state_dir, "logs")
        Firewall.PROGRAM = self.java

    @property
    def java(self):
        return self.p("Server", "runtime", "java", "bin", "java.exe")


# --------------------------------------------------------------------------
# The servers, with the Java and MariaDB that come with the repack
# --------------------------------------------------------------------------

class WindowsRuntime(NativeRuntime):
    name = "windows"
    OLD_NAMES = {"mariadbd": "mysqld", "mariadb": "mysql", "mariadb-admin": "mysqladmin",
                 "mariadb-upgrade": "mysql_upgrade", "mariadb-install-db": "mysql_install_db"}

    def _find_java(self):
        return self.r.java if os.path.isfile(self.r.java) else ""

    def _find_mariadb_dir(self):
        folder = os.path.join(self.r.db_root, "runtime", "bin")
        return folder if glob.glob(os.path.join(glob.escape(folder), "m*d.exe")) else ""

    def describe(self):
        return "the repack's own Java and MariaDB"

    def tool(self, name):
        # mysqld.exe is the name the repack starts, so the Hub's scripts and antivirus exceptions know it.
        names = (self.OLD_NAMES[name], name) if name == "mariadbd" else (name, self.OLD_NAMES[name])
        for n in names:
            path = os.path.join(self.bin, n + ".exe")
            if self.bin and os.path.isfile(path):
                return path
        raise AionError("Server/database/runtime/bin/%s.exe is missing. Check the install with: %s verify"
                        % (names[0], nice_path(SCRIPT_PATH)))

    def check(self):
        missing = [what for what, have in (("Server/runtime/java", self.java), ("Server/database/runtime", self.bin))
                   if not have]
        if missing:
            raise AionError("The repack's own %s %s missing. Check the install with: %s verify"
                            % (" and ".join(missing), "is" if len(missing) == 1 else "are", nice_path(SCRIPT_PATH)))

    def _read_pid(self, key):
        """The server's process, whoever started it: this program, the Hub or its start.bat."""
        if key == "db":
            names, folder, main = ("mysqld.exe", "mariadbd.exe"), os.path.join(self.r.db_root, "runtime"), None
        else:
            names, folder = ("java.exe", "javaw.exe"), self.r.p("Server", "runtime", "java")
            main = re.compile(r"(?:^|\s)%s(?:\s|$)" % re.escape(SERVER_BY_NAME[key].main_class))
        folders = {os.path.normcase(f) + os.sep for f in (folder, os.path.realpath(folder))}
        for pid in windows_programs(*names):
            image = os.path.normcase(proc_image(pid))
            if image.startswith(tuple(folders)) and (main is None or main.search(proc_cmdline(pid))) and pid_alive(pid):
                return pid
        return None

    def _spawn(self, key, cmd, cwd, env, marker):
        self.r.ensure_state_dirs()
        log_path = os.path.join(self.r.logs_dir, key + ".log")
        with contextlib.suppress(OSError):
            os.replace(log_path, log_path + ".1")
        _SetCtrlHandler(None, False)            # a server must not inherit "ignore Ctrl+C": that's how it's stopped
        with open(log_path, "ab") as log:
            # A console of its own without a window, so closing this one doesn't stop the server.
            return subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, creationflags=CREATE_NO_WINDOW).pid

    def start_db(self, cnf):
        self._spawn("db", [self.tool("mariadbd"), "--defaults-file=" + cnf, "--console"], self.r.db_root,
                    dict(os.environ), "")

    def stop_db_hard(self, timeout):
        pid = self._read_pid("db")
        if pid:
            kill_process(pid)
            self._wait_gone("db", timeout)

    def stop_java(self, server, timeout):
        pid = self._read_pid(server.name)
        if not pid:
            return True
        code = subprocess.call(self_command() + [STOP_CONSOLE, str(pid), str(timeout)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=DETACHED_PROCESS)
        if code == 4:
            raise AionError("The %s server runs in a console window together with another program. Press Ctrl+C in that "
                            "window to stop it." % server.short)
        if code != 5 and pid_alive(pid):
            raise AionError("Couldn't reach the %s server's console. If it was started as administrator, stop it from "
                            "its own window or the Hub, or run this as administrator too." % server.short)
        if self._wait_gone(server.name, 2):
            return True
        warn("%s didn't stop within %ds; terminating it." % (server.short, timeout))
        kill_process(pid)
        self._wait_gone(server.name, 20)
        return False


def pick_runtime(repack, cfg):
    rt = WindowsRuntime(repack, cfg)
    rt.check()
    return rt


class Database(Database):
    """Uses the files of the repack's Start-Database.ps1, so either can stop what the other started."""

    def __init__(self, repack, runtime):
        super().__init__(repack, runtime)
        self.cnf = os.path.join(repack.db_root, "my.ini")
        self.client_cnf = os.path.join(repack.db_root, "local-client.ini")

    def server_cnf_text(self, datadir):
        data = datadir.replace("\\", "/")
        return "\r\n".join([
            "[mysqld]", "basedir=%s" % os.path.join(self.r.db_root, "runtime").replace("\\", "/"), "datadir=" + data,
            "port=%d" % self.port, "bind-address=127.0.0.1", "character-set-server=utf8mb4",
            "collation-server=utf8mb4_general_ci", "max_allowed_packet=64M", "innodb_buffer_pool_size=128M",
            "pid-file=%s/aetherfall.pid" % data, "log-error=%s/database-error.log" % data,
            "default-time-zone=+00:00", "log-warnings=1"] + self.extra_settings() + [""])

    def write_client_cnf(self, password):
        write_text_atomic(self.client_cnf, "[client]\r\nprotocol=tcp\r\nhost=127.0.0.1\r\nport=%d\r\nuser=root\r\n"
                                           "password=%s\r\n" % (self.port, password))

    def assert_own(self):
        if not self.is_listening():
            raise AionError("The database isn't running.")
        self.write_client_cnf(self.root_password)
        try:
            actual = self.datadir_of_running()
        except AionError as e:
            raise AionError("Something else is using port %d (couldn't log in to it as this repack's database: %s)."
                            % (self.port, e))
        if not same_path(actual, self.r.data_dir):
            raise AionError("Port %d belongs to a different database (%s). Nothing was sent to it." % (self.port, actual))

    def check_no_windows_db_process(self):
        pass                        # ensure_running has looked for it already

    def initialize_fresh(self):
        data = self.r.data_dir
        if os.path.isdir(data) and os.listdir(data):
            if os.path.exists(os.path.join(self.r.db_root, "ready.json")):
                raise AionError("The database finished setup earlier, but its mysql system folder is now missing. Nothing "
                                "was changed. Restore Server/database/data from a backup, and check whether antivirus "
                                "removed files.")
            self.move_aside(data)
        building = os.path.join(self.r.db_root, "data.init")
        if os.path.exists(building):
            self.move_aside(building)
        say("Creating the database (first start)...")
        log_out, log_err = (os.path.join(self.r.db_root, n) for n in ("install.log", "install-errors.log"))
        rc = self.rt.install_db(["--datadir=" + building, "--password=" + self.root_password, "--port=%d" % self.port,
                                 "--silent"], log_out, log_err)
        if rc != 0:
            reason = (tail_lines(log_err, 3) or tail_lines(log_out, 3) or [""])[-1]
            raise AionError("Database initialization failed (exit %d): %s\nSee Server/database/install-errors.log, and "
                            "check antivirus and folder permissions." % (rc, reason))
        if os.path.isdir(data):
            os.rmdir(data)
        os.rename(building, data)
        self.write_configs()
        started = time.time()
        self.rt.start_db(self.cnf)
        self.wait_listening(started)


class Servers(Servers):
    def java_command(self, server):
        """What the repack's start.bat runs, and the environment it sets up."""
        java = self.r.p("Server", "runtime", "java")
        extra = {"JAVA_HOME": java, "PATH": os.path.join(java, "bin") + os.pathsep + os.environ.get("PATH", "")}
        parsed = self._parse_start_bat(server, self.windows_jvm_settings(server))
        if parsed:
            return parsed[0], extra
        heap = ["-Xms1024m", "-XX:MaxRAMPercentage=25"] if server.name == "game-server" else ["-Xmx512m"]
        return heap + ["-XX:+UseNUMA", "-cp", "libs/*", server.main_class], extra


def stop_database_for_update(ctx):
    """Windows can't replace the files of a running program, and the database comes with the repack."""
    db = ctx.db()
    if db.is_listening() or ctx.runtime.is_running("db"):
        say("Stopping the database for the update...")
        db.stop()


# --------------------------------------------------------------------------
# The game
# --------------------------------------------------------------------------

class Client(Client):
    """On Windows the launcher prepares the client and has its own graphics settings; it only needs starting."""

    def __init__(self, repack, cfg):
        self.r, self.cfg, self.process = repack, cfg, None
        self.prefix = self.proton = self.umu = ""

    def windows_client_path(self):
        return self.r.p("Client")

    def launch(self):
        exe = self.r.p("Client", "Aetherfall Launcher.exe")
        if not os.path.exists(exe):
            raise AionError("Client/Aetherfall Launcher.exe is missing.")
        try:
            self.process = subprocess.Popen([exe], cwd=self.r.p("Client"), stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            # 740: it's set to run as administrator. Let Windows ask for that.
            if e.winerror != 740 or not shell_execute(exe, folder=self.r.p("Client")):
                raise AionError("Windows couldn't start the launcher: %s" % e.strerror)


def cleanup_old_attempts(repack):
    pass


def cmd_play(ctx):
    only_launcher = ctx.args.no_servers
    ports = ServerPorts(ctx.repack)
    if only_launcher:
        say("Only the launcher: your own servers are left as they are.")
    else:
        if ports.launcher() and not ports.launcher_is_local():
            warn("The launcher is set to another server (%s:%d). To play on your own, change it in the launcher to "
                 "127.0.0.1 and port %d: %s." % (ports.launcher() + (ports.values["login"], LAUNCHER_ADDRESS)))
        start_everything(ctx, ctx.args.allow_db_upgrade)
    share = ShareServer(ctx.repack)
    if share.on and ports.launcher_is_local() and (not only_launcher or ports.values["game"] in listening_ports()) \
            and not share.make_reachable_here():
        warn("This PC can't reach itself at %s, the address of your shared server, so the game will stop after the "
             "server list. Friends can still join." % share.address)
    client = ctx.client()
    if find_aion_clients():
        say("The game is already open.")
        return
    client.launch()
    say(green("Opening the game launcher..."))
    if only_launcher:
        address = ports.launcher()
        if address and ports.launcher_is_local() and address[1] not in listening_ports():
            warn("The launcher is set to your own server (%s:%d), which isn't running. For someone else's, enter their "
                 "address and login port in the launcher: %s, then Save settings." % (address + (LAUNCHER_ADDRESS,)))
        elif address:
            say("It connects to %s:%d. You can change that in the launcher: %s." % (address + (LAUNCHER_ADDRESS,)))
        return
    say("Log in with any username and password; the account is created on first login.")
    if not ctx.args.stop_after:
        say(dim("When you're done, quit the game and run: %s stop" % nice_path(SCRIPT_PATH)))
        return
    say(dim("The servers stop when you close the launcher and the game (Ctrl+C leaves them running)."))
    try:
        seen = wait_for_game_to_close(client.process, 120)
    except KeyboardInterrupt:
        say("")
        say(yellow("Left the servers running.") + " Stop them with: %s stop" % nice_path(SCRIPT_PATH))
        return
    if not seen:
        warn("The launcher didn't open, so the servers were left running.")
        return
    friends = players_online(ctx.db()) if ShareServer(ctx.repack).on else 0
    if friends:
        say(yellow("%s still playing on your server, so it keeps running." % (
            "1 friend is" if friends == 1 else "%d friends are" % friends)) + " Stop it with: %s stop" % nice_path(SCRIPT_PATH))
        return
    say(bold("The game is closed. Saving and stopping the servers..."))
    clean = ctx.servers().stop()
    say("  stopping db...")
    ctx.db().stop()
    say(green("Stopped.") if clean else yellow("Stopped, but a server had to be forced to quit."))


def follow_file(path, count):
    """Show the end of a file, then whatever is added to it, until Ctrl+C."""
    for line in tail_lines(path, count):
        say(line)
    try:
        pos = os.path.getsize(path)
    except OSError:
        pos = 0
    try:
        while True:
            time.sleep(0.5)
            try:
                size = os.path.getsize(path)
                if size < pos:
                    pos = 0             # the server started a new file
                if size > pos:
                    with open(path, "rb") as f:
                        f.seek(pos)
                        data = f.read()
                    pos += len(data)
                    sys.stdout.write(strip_ansi(data.decode("utf-8", "replace").replace("\r\n", "\n")))
                    sys.stdout.flush()
            except OSError:
                pass
    except KeyboardInterrupt:
        pass


def cmd_setup(ctx):
    say(bold("Aion Aetherfall %s" % ctx.repack.version) + dim("  %s" % ctx.repack.root))
    say("Settings file: %s" % CONFIG_PATH)
    say("Servers:  %s" % ctx.runtime.describe())
    problem = Updater(ctx.repack).installation_problem()
    say("Window:   %s" % ("ready" if load_qt() else "needs PyQt6: %s" % PIP_QT))
    if ctx.args.shortcut:
        install_shortcut(ctx.repack)
    if problem:
        say(yellow("Needs attention: ") + problem)
    else:
        say(green("Setup looks good.") + " Start playing with: %s play" % nice_path(SCRIPT_PATH))


# --------------------------------------------------------------------------
# Share Server: this PC's network, Windows Firewall and the certificate
# --------------------------------------------------------------------------

class HomeNetwork(HomeNetwork):
    @staticmethod
    def _default_route():
        """(the router's address, the number of the network card), for the way to the internet that Windows picks."""
        row = MIB_IPFORWARDROW()
        target = int.from_bytes(socket.inet_aton("192.0.2.1"), "little")
        if _GetBestRoute(target, 0, ctypes.byref(row)) != 0:
            return None, None
        if row.dwForwardType == 3:          # 3: straight to the target, so there's no router
            return None, row.dwForwardIfIndex
        return socket.inet_ntoa(row.dwForwardNextHop.to_bytes(4, "little")), row.dwForwardIfIndex

    def router_mac(self):
        if not self.gateway:
            return None
        mac, size = (ctypes.c_ubyte * 8)(), wintypes.ULONG(8)
        if _SendARP(int.from_bytes(socket.inet_aton(self.gateway), "little"), 0, mac, ctypes.byref(size)) or size.value != 6:
            return None
        return ":".join("%02x" % b for b in mac[:6])

    @staticmethod
    def _is_tunnel(card):
        row = MIB_IFROW(dwIndex=card or 0)
        # 6: network cable, 71: wifi, 243 and 244: mobile data. VPNs are 23, 53 or 131.
        return _GetIfEntry(ctypes.byref(row)) == 0 and row.dwType not in (6, 71, 243, 244)


class Firewall(Firewall):
    """Windows Firewall, through netsh. Every change needs the player's permission."""
    PROGRAM = ""
    KEY = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy"

    @classmethod
    def active(cls):
        for profile in ("StandardProfile", "PublicProfile", "DomainProfile"):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, cls.KEY + "\\" + profile) as key:
                    if winreg.QueryValueEx(key, "EnableFirewall")[0]:
                        return "Windows Firewall"
            except OSError:
                pass
        return None

    @classmethod
    def blocks_program(cls):
        """Whether the player once answered "Cancel" when Windows asked about the servers' Java. That block is
        stronger than any rule that lets friends in."""
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, cls.KEY + r"\FirewallRules") as key:
                for i in range(winreg.QueryInfoKey(key)[1]):
                    rule = str(winreg.EnumValue(key, i)[1]).lower()
                    app = re.search(r"\|app=([^|]*)\|", rule)
                    if app and "|action=block|" in rule and "|active=true|" in rule and "|dir=in|" in rule \
                            and same_path(os.path.expandvars(app.group(1)), cls.PROGRAM):
                        return True
        except OSError:
            pass
        return False

    @classmethod
    def opening(cls, kind, ports):
        rule = {"kind": kind, "ports": sorted(ports), "program": cls.PROGRAM}
        if cls.blocks_program():
            warn("Windows Firewall has a rule that blocks the servers' Java, which keeps friends out. In \"Allow an app "
                 "through Windows Firewall\", tick the Java entry (OpenJDK Platform binary), then test again.")
        return [[admin_tool("netsh"), "advfirewall", "firewall", "add", "rule", "name=" + cls.NAME, "dir=in",
                 "action=allow", "protocol=TCP", "localport=" + ",".join(map(str, rule["ports"])),
                 "program=" + cls.PROGRAM, "profile=any"]], rule

    @classmethod
    def closing(cls, rule):
        # By name and ports, so a second repack that's shared as well keeps its rule.
        if not cls._there(rule):
            return []
        return [[admin_tool("netsh"), "advfirewall", "firewall", "delete", "rule", "name=" + cls.NAME, "dir=in",
                 "protocol=TCP", "localport=" + ",".join(map(str, rule["ports"])), "program=" + rule["program"]]]

    @classmethod
    def _there(cls, rule):
        return subprocess.call([admin_tool("netsh"), "advfirewall", "firewall", "show", "rule", "name=" + cls.NAME],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0


def loop_command(what, address):
    """Adds the public address to this PC's loopback interface (always number 1) until it restarts, or removes it."""
    return [admin_tool("netsh"), "interface", "ipv4", what, "address", "name=1", "address=" + address] + (
        ["mask=255.255.255.255", "store=active"] if what == "add" else ["store=active"])


class ShareServer(ShareServer):
    def __init__(self, repack):
        self.r = repack
        self.ports = ServerPorts(repack)
        # The folder the game server reads the certificate from, and the Hub's too. The name of ours differs, so
        # neither program mistakes the other's record for its own.
        self.home = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
        self.base = os.path.join(self.home, "Aetherfall", "ShareServer")
        self.id = hashlib.sha256(("aion.py|" + os.path.normcase(repack.p("Server"))).encode("utf-8")).hexdigest()[:16].upper()
        self.net = self.router = None
        self.up_to_date = self.by_hub = False
        used = self.SHARED.match(self.ports.props["game"].get("gameserver.web.share", ""))
        if used and used.group(1) != self.id:
            try:
                state = read_json(os.path.join(self.base, used.group(1), "state.json"))
            except (OSError, ValueError):
                state = None
            if isinstance(state, dict):
                if "batch" in state:
                    self.by_hub = True
                else:
                    self.id = used.group(1)         # the repack folder was moved or renamed while sharing
        self.folder = os.path.join(self.base, self.id)
        self.path = os.path.join(self.folder, "state.json")
        self.load()

    @contextlib.contextmanager
    def _alone(self):
        os.makedirs(self.folder, exist_ok=True)
        if "\\packages\\pythonsoftwarefoundation" in os.path.realpath(self.folder).lower():
            raise AionError("Python from the Microsoft Store hides its files from other programs, so the game server "
                            "couldn't find its certificate. Use Python from python.org, or the .exe version of this.")
        with open(os.path.join(self.base, "aion-py.lock"), "a") as lock:
            try:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise AionError("Another aion.py is changing or checking the sharing right now. Try again in a moment.")
            try:
                self.load()
                yield
            finally:
                lock.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

    def _assert_possible(self, ctx):
        if self.by_hub:
            raise AionError("The Hub is sharing this server already. Stop sharing there first to share it from here.")
        super()._assert_possible(ctx)

    def make_reachable_here(self):
        address = self.state["address"]
        if self._reaches_itself(address):
            return True
        commands, old = [], self.state.get("loop")
        if old and old != address and has_address(old):
            commands.append(loop_command("delete", old))
        if not has_address(address):
            commands.append(loop_command("add", address))
        self.state["loop"] = address
        self._save()
        if commands and not as_root(commands, "Your router doesn't let this PC reach itself at %s, so your own game "
                                              "couldn't join. Giving this PC that address too fixes it, until you "
                                              "restart the PC." % address):
            return False
        for _ in range(10):                 # Windows checks a new address for a moment before it can be used
            if has_address(address):
                break
            time.sleep(0.5)
        return self._reaches_itself(address)

    @staticmethod
    def _make_certificate(address, folder):
        """The same as the Hub makes, with the keytool program of the servers' Java."""
        keytool = os.path.join(os.path.dirname(Firewall.PROGRAM), "keytool.exe")
        password = secrets.token_urlsafe(32)
        env = dict(os.environ, AION_SHARE_PASSWORD=password)
        with tempfile.TemporaryDirectory(dir=folder) as work:
            pfx = os.path.join(work, "identity.pfx")
            store = ["-alias", "aetherfall", "-keystore", pfx, "-storetype", "PKCS12", "-storepass:env", "AION_SHARE_PASSWORD"]
            # Valid from ten minutes ago, in case a friend's clock is slow.
            run([keytool, "-genkeypair", "-keyalg", "RSA", "-keysize", "2048", "-sigalg", "SHA256withRSA", "-dname",
                 "CN=" + address, "-startdate", "-10M", "-validity", "365", "-ext", "san=ip:" + address, "-ext",
                 "eku:critical=serverAuth", "-ext", "bc:critical=ca:false"] + store, env=env, check=True)
            der = os.path.join(work, "identity.der")
            run([keytool, "-exportcert", "-file", der] + store, env=env, check=True)
            with open(der, "rb") as f:
                fingerprint = hashlib.sha256(f.read()).hexdigest()
            with open(pfx, "rb") as f:
                write_bytes_atomic(os.path.join(folder, "identity.pfx"), f.read(), 0o600)
        write_text_atomic(os.path.join(folder, "identity.txt"), password, 0o600)
        return fingerprint


class ServerPorts(ServerPorts):
    @staticmethod
    def lowest_allowed():
        return 1


# --------------------------------------------------------------------------
# Shortcuts and the window
# --------------------------------------------------------------------------

PIP_QT = "py -m pip install PyQt6"
SHORTCUTS = ("Aion Aetherfall.lnk", "Aion Aetherfall Control.lnk")


def start_menu():
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming"),
                        "Microsoft", "Windows", "Start Menu", "Programs")


def make_shortcut(name, command, icon, comment):
    """A Start menu entry. Windows has no simple call for this, so its script host does it."""
    path = os.path.join(start_menu(), name)
    script = ("$ErrorActionPreference='Stop'; $s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:AION_LNK); "
              "$s.TargetPath=$env:AION_EXE; $s.Arguments=$env:AION_ARGS; $s.WorkingDirectory=$env:AION_DIR; "
              "$s.IconLocation=$env:AION_ICON; $s.Description=$env:AION_TEXT; $s.Save()")
    run([system32("WindowsPowerShell", "v1.0", "powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
         script], check=True, env=dict(os.environ, AION_LNK=path, AION_EXE=command[0], AION_DIR=SCRIPT_DIR,
                                       AION_ARGS=subprocess.list2cmdline(command[1:]), AION_ICON=icon + ",0", AION_TEXT=comment))
    say("Added \"%s\" to the Start menu." % name[:-4])


def install_shortcut(repack):
    make_shortcut(SHORTCUTS[0], self_command() + ["play", "--pause"], repack.p("Client", "Aetherfall Launcher.exe"),
                  "Start the servers and play")


def window_command():
    """What opens the window without a console behind it."""
    if FROZEN:
        return [os.path.join(SCRIPT_DIR, "Aion Control.exe")]
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return [exe if os.path.isfile(exe) else sys.executable, SCRIPT_PATH, "gui"]


def install_gui_shortcut(repack):
    make_shortcut(SHORTCUTS[1], window_command(), repack.p("Client", "Aetherfall Launcher.exe"),
                  "Servers, Play and settings for the Aion Aetherfall repack")


def cmd_remove_shortcuts(ctx):
    gone = 0
    for name in SHORTCUTS:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(start_menu(), name))
            gone += 1
    say("Removed %d Start menu entr%s." % (gone, "y" if gone == 1 else "ies"))


def kde_colors(fallback_inactive):
    return {"positive": "#27ae60", "neutral": "#f67400", "negative": "#da4453", "inactive": fallback_inactive}


def desktop_notify(body, urgent=False):
    """An error nobody would see, because there's no console or window to show it."""
    if urgent and NO_STREAMS:
        _MessageBox(None, strip_ansi(body), "Aion Aetherfall", 0x10)


class ControlPanel(ControlPanel):
    def _build(self):
        super()._build()
        win = self.win
        win.setWindowIcon(self.Qt.QFileIconProvider().icon(
            self.QtCore.QFileInfo(self.r.p("Client", "Aetherfall Launcher.exe"))))
        # These settings are about running the game on Linux. On Windows the launcher has the graphics settings.
        hide = [self.fx, self.fx_edit, self.strength, self.fx_note] + list(self.switches["web"][:2])
        hide += [lab for lab in win.findChildren(self.Qt.QLabel) if lab.text() == "ReShade effects"]
        for w in hide:
            w.setMaximumHeight(0)
            w.hide()
        self.hidden = hide
        self.lutris_btn.setText("Add to Start menu")
        self.lutris_btn.clicked.disconnect()
        self.lutris_btn.clicked.connect(lambda: self.run_command(["shortcuts"], "Adding shortcuts to the Start menu"))

    def _show_settings(self, out):
        super()._show_settings(out)
        for w in self.hidden:
            w.hide()

    def run_command(self, args, title, after=None):
        if self.busy():
            self.message("Wait for \"%s\" to finish first." % self.op_title)
            return False
        self.r.ensure_state_dirs()
        cmd = self_command() + ["--repack", self.r.root] + list(args)
        env = dict(os.environ, PYTHONUNBUFFERED="1", AIONPY_WINDOW="1")
        with open(self.log_path, "wb") as log:
            # No console shared with this window and a log file, so it keeps going if this window closes.
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                         env=env, cwd=self.r.root, creationflags=CREATE_NO_WINDOW)
        self.proc_args, self.op_title, self.after, self.log_pos = list(args), title, after, 0
        self.view.setPlainText("> aion-py %s\n" % " ".join(args))
        self.op_label.setText(title + "...")
        self.refresh_sensitivity()
        return True

    def _on_stop(self):
        force = []
        if self.status.get("client"):
            if not self.confirm("The game is still open.", "Quit to the character screen or exit first so "
                                "everything saves. Stop the servers anyway?", "Stop anyway"):
                return
            force = ["--force"]
        elif self.status.get("share") and self.status["share"].on and not self.confirm(
                "Stop the servers?", "Your server is shared. Friends who are playing get disconnected.", "Stop servers"):
            return
        if self.playing():
            # The play command is only waiting for the game to close; end it, the game keeps running.
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                self.proc.terminate()
                self.proc.wait(timeout=10)
            self.proc = None
        self.run_command(["stop"] + force, "Stopping the servers")

    def _on_folder(self):
        try:
            os.startfile(self.r.root)
        except OSError:
            self.message("Couldn't open the folder.", self.r.root)


def qt_app():
    qt = load_qt()
    if qt is None:
        raise AionError("The window needs PyQt6. Install it in a command prompt with: %s" % PIP_QT)
    app = qt[2].QApplication.instance() or qt[2].QApplication([sys.argv[0]])
    app.setApplicationName("Aion Aetherfall Control")
    return qt, app


def ask_repack_folder(args):
    """The window asks where the repack is if it wasn't found. Commands say how to set it."""
    cfg = ensure_config(quiet=True)
    try:
        Repack(getattr(args, "repack", None) or cfg.get("paths.repack"))
        return
    except AionError:
        (_, _, Qt), _app = qt_app()
    while True:
        folder = Qt.QFileDialog.getExistingDirectory(
            None, "Where is the Aetherfall repack? Choose the folder with REPACK.json, Client and Server")
        if not folder:
            raise AionError("No repack folder was chosen.")
        folder = os.path.abspath(folder)
        if os.path.isfile(os.path.join(folder, "REPACK.json")):
            set_or_add_config_value("repack", folder, "paths")
            args.repack = folder
            return
        Qt.QMessageBox.warning(None, "Aion Aetherfall", "%s has no REPACK.json, so it isn't the repack folder." % folder)


def cmd_gui(ctx):
    (QtCore, QtGui, QtWidgets), app = qt_app()
    if ctx.args.shortcut:
        install_gui_shortcut(ctx.repack)
    panel = ControlPanel(ctx, QtCore, QtGui, QtWidgets)
    panel.start()
    app.exec()


def cmd_shortcuts(ctx):
    install_gui_shortcut(ctx.repack)
    install_shortcut(ctx.repack)


LINUX_COMMANDS = ("web-fix", "reshade", "renderer", "shaders", "lutris", "winetricks", "stop-wine")

_linux_parser, _linux_main = build_parser, main


def build_parser():
    p = _linux_parser()
    sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
    for name in LINUX_COMMANDS:
        sub._name_parser_map.pop(name)
    sub._choices_actions = [a for a in sub._choices_actions if a.dest not in LINUX_COMMANDS]
    sp = sub.add_parser("shortcuts", help="add the window and Play to the Start menu")
    sp.set_defaults(func=cmd_shortcuts)
    return p


def own_console():
    """Whether the console was opened just for us (a double-click), so it closes when we end."""
    names = {pid: name.lower() for pid, _, name in process_list()}
    inside = console_processes() or ()
    return bool(inside) and all(names.get(p, "").startswith(("py", "aion")) for p in inside)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == [STOP_CONSOLE]:
        return stop_console(int(argv[1]), float(argv[2]))
    console, mode = _GetStdHandle(-11 & 0xFFFFFFFF), wintypes.DWORD()
    if _GetConsoleMode(console, ctypes.byref(mode)):
        _SetConsoleMode(console, mode.value | 4)        # have the console understand colours
    if not argv and (NO_STREAMS or own_console()):          # double-clicked
        if load_qt() is None:
            say(red("Error: ") + "The window needs PyQt6. Install it in a command prompt with: %s" % PIP_QT)
            desktop_notify("The window needs PyQt6. Install it in a command prompt with: %s" % PIP_QT, urgent=True)
            if not NO_STREAMS:
                input("Press Enter to close...")
            return 1
        argv = ["gui"]
        if own_console() and os.path.basename(window_command()[0]).lower() != "python.exe":
            subprocess.Popen(window_command(), creationflags=DETACHED_PROCESS, close_fds=True)
            return 0                # and this console closes
    if "gui" in argv and "-h" not in argv and "--help" not in argv:
        try:
            args = build_parser().parse_args(argv)
            if args.command == "gui":
                ask_repack_folder(args)
                if args.repack:
                    argv = ["--repack", args.repack] + [a for a in argv if a != "--repack" and a != args.repack]
        except AionError as e:
            say(red("Error: ") + str(e))
            desktop_notify(str(e), urgent=True)
            return 1
    return _linux_main(argv)


if __name__ == "__main__":
    sys.exit(main())
