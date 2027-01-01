#!/usr/bin/env python3
"""Makes the Windows version of aion.py: build.py LINUX_AION_PY OUTPUT

The Windows version is the Linux aion.py with the few lines below changed and windows_layer.py at the end, so both
get the same settings, updates and fixes. Every change has to fit exactly; if a new aion.py doesn't fit any more, this
stops and says which line to look at."""
import os
import re
import sys

HEADER = '''NO_STREAMS = sys.stdout is None         # started without a console, such as from pythonw.exe
for _name, _mode in (("stdin", "r"), ("stdout", "w"), ("stderr", "w")):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, _mode, encoding="utf-8"))
    elif _mode == "w":
        getattr(sys, _name).reconfigure(encoding="utf-8", errors="replace")

'''

CHANGES = [     # (old text, new text, how often it's there)
    ("import fcntl\n", "", 1),
    ('SCRIPT_PATH = os.path.realpath(__file__)\n',
     'SCRIPT_PATH = os.path.abspath(os.path.join(os.path.dirname(sys.executable), "aion-py.exe")\n'
     '                              if getattr(sys, "frozen", False) else __file__)\n', 1),
    ("_COLOR = sys.stdout.isatty()", HEADER + "_COLOR = sys.stdout.isatty()", 1),
    ("database-error-linux.log", "database-error.log", None),
    ("Aetherfall-Updater (Linux)", "Aetherfall-Updater", 2),
    ('subprocess.call(["tail", "-n", str(ctx.args.lines), "-F", path])', "follow_file(path, ctx.args.lines)", 1),
    ('''        if windows_programs("java.exe", "javaw.exe"):
            raise AionError("A Windows copy of the servers is running through Proton. Run './aion.py stop-wine'.")
''', "        stop_database_for_update(ctx)\n", 1),
    ('a = a.replace("\\\\", "/").replace(";", ":")', 'a = a.replace("\\\\", "/")', 1),
    ('''Another server (maybe the Windows copy "
                            "through Proton, or a Docker container) is using them. Close it first; "
                            "'./aion.py stop-wine' closes the Proton copy. Or choose other ports with "
                            "'./aion.py ports set'.''',
     '''Close that "
                            "program first, or choose other ports with './aion.py ports set'.''', 1),
    ('''        if not shutil.which("openssl"):
            raise AionError("Sharing needs the openssl program: sudo pacman -S openssl")
''', "", 1),
    ('admin_tool("ip")', 'admin_tool("netsh")', 2),
    ('[ip, "address", "del", loop + "/32", "dev", "lo"]', 'loop_command("delete", loop)', 1),
    ("Try again with your password, ", "Try again and allow the change, ", 1),
    ("This needs to be run as root:", "This needs to be run as administrator:", 1),
    ("This server was shared on another system, for example with the Hub on Windows. Stop sharing",
     "This server was shared with the Hub. Stop sharing", 1),
    ("Linux doesn't let", "Windows doesn't let", 1),
    ("Run the Aion Aetherfall repack on Linux.", "Run the Aion Aetherfall repack on Windows.", 1),
    ('"setup.log"), "w")', '"setup.log"), "w", encoding="utf-8")', 1),
    ('"setup-errors.log"), "w")', '"setup-errors.log"), "w", encoding="utf-8")', 1),
    ('open(report, "w")', 'open(report, "w", encoding="utf-8")', 1),
    ("update the client's mod paths for this folder", "update the client's mod paths for this folder (the launcher does too)", 1),
    ("check the setup, download Docker images, optionally add a menu shortcut",
     "check the setup, optionally add Play to the Start menu", 1),
    ("your applications menu", "the Start menu", None),
    ("the applications menu", "the Start menu", None),
    ('prog="aion.py"', 'prog="aion-py"', 1),
    ("Everyday use: 'aion.py play' to start and play, 'aion.py stop' when", "Everyday use: 'aion-py play' to start and play, 'aion-py stop' when", 1),
    ("./aion.py", "aion-py", None),
]

DOC = '''#!/usr/bin/env python3
"""
aion-windows.py - run the Aion Aetherfall repack on Windows.

The Windows version of aion.py %s. It does what the Hub's server controls, updater, Mods Config and Share Server do,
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
'''


def main(source, target):
    with open(source, encoding="utf-8") as f:
        text = f.read()
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "windows_layer.py"), encoding="utf-8") as f:
        layer = f.read()
    text = text[text.index("\nimport argparse\n"):]
    for old, new, times in CHANGES:
        n = text.count(old)
        if n != times if times else not n:
            sys.exit("This aion.py is different from what build.py knows (%d times instead of %s): %s" % (n, times or "some", old))
        text = text.replace(old, new)
    end = '\n\nif __name__ == "__main__":\n    sys.exit(main())\n'
    if not text.endswith(end):
        sys.exit("This aion.py doesn't end the way build.py knows.")
    version = re.search(r'^TOOL_VERSION = "([^"]+)"$', text, re.M).group(1)
    text = DOC % version + text[:-len(end)] + "\n" + layer
    compile(text, target, "exec")
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print("%s: aion.py %s for Windows, %d bytes" % (target, version, len(text.encode())))


if __name__ == "__main__":
    main(*sys.argv[1:])
