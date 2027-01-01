"""Tests the Windows version of aion.py on a stand-in repack made by mkmock.py: run_tests.py REPACK COMMAND...
COMMAND is how to start it, such as: python aion-windows.py. Starts, stops and changes only that stand-in."""
import contextlib, glob, hashlib, importlib.util, json, os, re, shutil, subprocess, sys, time, zipfile

ROOT, CMD = os.path.abspath(sys.argv[1]), sys.argv[2:]
ONLY = os.environ.get("ONLY", "").split()
HERE = os.path.dirname(os.path.abspath(__file__))
p = lambda *a: os.path.join(ROOT, *a)
results = []
NAMES = ("login-server", "chat-server", "game-server")
PS = [os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe"), "-NoProfile", "-Command"]


def aion(*args, want=0, timeout=150):
    t = time.time()
    r = subprocess.run(CMD + ["--repack", ROOT] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=timeout)
    out = r.stdout.decode("utf-8", "replace")
    print("  > %s   (exit %s, %.1fs)\n%s" % (" ".join(args), r.returncode, time.time() - t,
                                            "".join("    | %s\n" % l for l in out.splitlines())), flush=True)
    assert r.returncode == want, "exit code %s" % r.returncode
    return out


def ps(script):
    return subprocess.run(PS + [script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode("utf-8", "replace").strip()


def load():
    spec = importlib.util.spec_from_file_location("aw", os.environ["AION_WINDOWS_PY"])
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def saved():
    return [n for n in NAMES if os.path.exists(p("Server", n, "saved.txt"))]


def forget_saved():
    for n in saved():
        os.unlink(p("Server", n, "saved.txt"))


def r_java():
    return p("Server", "runtime", "java", "bin", "java.exe")


def test(name, needs_windows=False):
    def deco(f):
        if (ONLY and f.__name__ not in ONLY) or (needs_windows and os.environ.get("WINE")):
            return f
        print("== " + name, flush=True)
        try:
            f()
            results.append((True, name, ""))
        except Exception as e:
            import traceback
            traceback.print_exc(file=sys.stdout)
            results.append((False, name, "%s: %s" % (type(e).__name__, str(e)[:300])))
        print("   -> %s" % ("OK" if results[-1][0] else "FAILED " + results[-1][2]), flush=True)
        return f
    return deco


@test("first start creates the database, starts everything and stop saves it all")
def first():
    forget_saved()
    out = aion("start")
    assert "Database created" in out and "All servers are up" in out
    out = aion("status")
    assert out.count("running") >= 4 and "stopped" not in out
    assert "heap 300 MB" in open(p("Server", ".aion-py", "logs", "game-server.log"), errors="replace").read()
    out = aion("stop")
    assert out.rstrip().endswith("Stopped."), out
    assert saved() == list(NAMES), saved()
    assert aion("status").count("stopped") == 4


@test("the Hub recognises the servers this starts, by its own rules", True)
def hub_sees():
    aion("start")
    rows = json.loads(ps("Get-CimInstance Win32_Process -Filter \"Name='java.exe'\" | select ExecutablePath,CommandLine | ConvertTo-Json"))
    java = p("Server", "runtime", "java") + "\\"
    for main in ("login", "chat", "game"):
        cls = {"login": "com.aionemu.loginserver.LoginServer", "chat": "com.aionemu.chatserver.ChatServer",
               "game": "com.aionemu.gameserver.GameServer"}[main]
        assert any(r["ExecutablePath"].lower().startswith(java.lower()) and re.search(r"(?:^|\s)%s(?:\s|$)" % re.escape(cls), r["CommandLine"])
                   for r in rows), rows


@test("stops servers that run in the Hub's start.bat windows, and closes those windows", True)
def from_hub():
    aion("stop"); forget_saved()
    aion("start", "--db-only")
    for n in NAMES:             # as Start-Servers.ps1 does
        bat = p("Server", n, "start.bat")
        subprocess.Popen('"%s" /c ""%s""' % (os.environ["ComSpec"], bat), cwd=os.path.dirname(bat), creationflags=0x10)
    for _ in range(40):
        if aion("status").count(" running ") >= 4:
            break
        time.sleep(1)
    count = "@(Get-CimInstance Win32_Process -Filter \"Name='cmd.exe'\" | where CommandLine -like '*start.bat*').Count"
    assert ps(count) == "3", ps(count)
    out = aion("stop")
    assert out.rstrip().endswith("Stopped.") and saved() == list(NAMES), saved()
    time.sleep(1)
    assert ps(count) == "0", ps(count)


@test("play --stop-after opens the launcher and stops everything when it closes", True)
def play():
    forget_saved()
    out = aion("play", "--stop-after")
    assert "Opening the game launcher" in out and "The game is closed" in out and saved() == list(NAMES)


@test("settings, ports, profiles, disk writes and admin accounts")
def settings():
    mods = p("Server", "game-server", "config", "aetherfall-mods.properties")
    out = aion("rates", "set", "xp.solo=3")
    assert "3" in out and re.search(r"(?m)^gameserver\.rates\.xp\.solo\s*=\s*3", open(mods).read()), open(mods).read()[-500:]
    aion("settings", "show"); aion("rates", "preset", "default")
    aion("ports", "set", "web=8191"); assert "8191" in aion("ports")
    aion("ports", "default")
    aion("performance", "light"); aion("performance", "full")
    aion("disk-writes", "on"); aion("start", "--db-only")
    assert "innodb_flush_log_at_trx_commit=2" in open(p("Server", "database", "my.ini")).read()
    m = load(); r = m.Repack(ROOT); db = m.Database(r, m.WindowsRuntime(r, {}))
    db.assert_own()
    db.query("INSERT INTO aetherfall_ls.account_data (name) VALUES ('t\u00e9st')")
    assert "t\u00e9st" in aion("make-admin") and "Admin access is set" in aion("make-admin", "t\u00e9st")
    assert db.query("SELECT access_level FROM aetherfall_ls.account_data") == "9"
    aion("make-admin", "t\u00e9st", "--remove")
    db.query("DELETE FROM aetherfall_ls.account_data")
    aion("stop"); aion("disk-writes", "off")


@test("an update installs while the database runs, and a bad one is refused")
def update():
    new = {"release.json": b'{"Version": "0.98.99"}', "Client/new file.txt": os.urandom(5000),
           "Server/database/runtime/bin/mysqld.exe": open(p("Server", "database", "runtime", "bin", "mysqld.exe"), "rb").read() + b"\0" * 512}
    sha = lambda b: hashlib.sha256(b).hexdigest()
    folder = p("Updates"); os.makedirs(folder, exist_ok=True)
    def patch(version, files, spoil=b""):
        with zipfile.ZipFile(os.path.join(folder, "chunk.zip"), "w") as z:
            for data in files.values():
                z.writestr(sha(data), data + spoil)
        raw = open(os.path.join(folder, "chunk.zip"), "rb").read()
        name = "Aetherfall-Chunk-%s.zip" % sha(raw)
        os.replace(os.path.join(folder, "chunk.zip"), os.path.join(folder, name))
        path = os.path.join(folder, "Aetherfall-Patch-%s.json" % version)
        json.dump({"schema": 2, "format": "chunked-v1", "version": version, "removed": [{"path": "Client/Textures/old.pak"}],
                   "assets": [{"file": name, "bytes": len(raw), "sha256": sha(raw), "url": "https://example.invalid/x"}],
                   "files": [{"path": k, "bytes": len(v), "sha256": sha(v), "parts": [{"bytes": len(v), "sha256": sha(v), "asset": name}]}
                             for k, v in files.items()]}, open(path, "w"))
        return path
    open(p("Client", "Textures", "old.pak"), "w").close()
    aion("start", "--db-only")
    bad = patch("0.98.99", new, b"!")
    aion("update", "--patch", bad, "-y", want=1)
    assert "0.98.32" in open(p("release.json")).read() and not os.path.exists(p("Client", "new file.txt"))
    out = aion("update", "--patch", patch("0.98.99", new), "-y")
    assert "Updated Aion Aetherfall from 0.98.32 to 0.98.99" in out
    assert open(p("Client", "new file.txt"), "rb").read() == new["Client/new file.txt"] and not os.path.exists(p("Client", "Textures", "old.pak"))
    aion("start", "--db-only"); aion("stop")
    aion("start"); aion("update", "--patch", bad, "-y", want=1); aion("stop")


@test("Share Server's certificate, settings and lock; stopping puts every file back")
def share():
    m = load(); r = m.Repack(ROOT); s = m.ShareServer(r)
    files = [p("Server", "game-server", "config", "mygs.properties"), p("Server", "server-address.properties")]
    before = [open(f, "rb").read() if os.path.exists(f) else None for f in files]
    class Net:
        direct, lan, gateway = False, "192.168.0.5", "192.168.0.1"
        router_mac = lambda self: "00:11:22:33:44:55"
    class Route:
        external, table = "93.184.216.34", {}
        def get(self, port): return self.table.get(port)
        def add(self, port, name): self.table[port] = (Net.lan, port, True, name)
        def remove(self, port): self.table.pop(port, None)
    route = Route()
    m.HomeNetwork = Net; m.Router.find = classmethod(lambda *a, **k: route); m.public_address = lambda: route.external
    m.Firewall.active = classmethod(lambda c: None)
    m.ShareServer._reaches_itself = lambda self, a: True
    with s._alone():
        other = subprocess.run([sys.executable, "-c", "import sys,importlib.util as u\nsys.argv=['x']\n"
            "s=u.spec_from_file_location('a',r'''%s''');m=u.module_from_spec(s);s.loader.exec_module(m)\n"
            "with m.ShareServer(m.Repack(r'''%s'''))._alone(): print('GOT IT')" % (os.environ["AION_WINDOWS_PY"], ROOT)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode()
        assert "Another aion.py is changing" in other, other
        assert s._set_up(False, False)
        assert sorted(route.table) == [2106, 7777, 8443, 10241]
        s = m.ShareServer(r); assert s.on and s.address == route.external and not s.by_hub
        batch = os.path.join(s.folder, s.state["identity"]["batch"])
        password = open(os.path.join(batch, "identity.txt")).read()
        text = subprocess.run([p("Server", "runtime", "java", "bin", "keytool.exe"), "-list", "-v", "-keystore", os.path.join(batch, "identity.pfx"),
                               "-storepass", password], stdout=subprocess.PIPE).stdout.decode("utf-8", "replace")
        print("    | " + "\n    | ".join(l for l in text.splitlines() if re.search("Valid|IPAddress|SHA256:|serverAuth|CA:", l)))
        assert "93.184.216.34" in text and s.state["identity"]["fingerprint"] in text.lower().replace(":", "")
        assert s._take_down() == (True, []) and not route.table
    assert before == [open(f, "rb").read() if os.path.exists(f) else None for f in files]
    # the Hub's own sharing is recognised and left alone
    hub = os.path.join(s.base, "0123456789ABCDEF"); os.makedirs(hub, exist_ok=True)
    open(os.path.join(hub, "state.json"), "w").write('{"batch": "x", "ready": true}')
    old = before[0] or b""
    open(files[0], "wb").write(old + b"\ngameserver.web.share = 0123456789ABCDEF/" + b"0" * 32 + b"\n")
    try:
        s = m.ShareServer(r); assert s.by_hub and not s.on
        assert "Hub is sharing" in aion("share", "on", "-y", want=1)
    finally:
        open(files[0], "wb").write(old) if before[0] is not None else os.unlink(files[0])
        shutil.rmtree(hub)


@test("Windows Firewall, the way to the router and the extra loopback address", True)
def network():
    m = load(); m.Repack(ROOT); F = m.Firewall
    print("  firewall:", F.active(), " admin:", m.is_admin(), " route:", m.HomeNetwork._default_route(), " memory:", m.total_memory_bytes())
    gateway, card = m.HomeNetwork._default_route()
    print("  ipconfig gateway:", ps("(Get-NetRoute -DestinationPrefix 0.0.0.0/0).NextHop"), " tunnel:", m.HomeNetwork._is_tunnel(card))
    assert gateway == ps("(Get-NetRoute -DestinationPrefix 0.0.0.0/0 | select -First 1).NextHop") and not m.HomeNetwork._is_tunnel(card)
    net = object.__new__(m.HomeNetwork); net.gateway = gateway
    mac = net.router_mac(); print("  router's hardware address found:", bool(mac))
    commands, rule = F.opening("Windows Firewall", [2106, 7777, 8443])
    assert m.as_root(commands, "test")
    shown = ps("Get-NetFirewallRule -DisplayName '%s' | %%{ $_.Direction; $_.Action; ($_|Get-NetFirewallPortFilter).LocalPort -join ','; ($_|Get-NetFirewallApplicationFilter).Program }" % F.NAME)
    print("  rule:", shown.splitlines())
    assert "Inbound" in shown and "Allow" in shown and "2106,7777,8443" in shown and r_java().lower() in shown.lower()
    closing = F.closing(rule); assert closing and m.as_root(closing, "test") and not F.closing(rule)
    assert not F.blocks_program()
    ps("New-NetFirewallRule -DisplayName aiontest -Direction Inbound -Action Block -Program '%s'" % r_java())
    assert F.blocks_program()
    ps("Remove-NetFirewallRule -DisplayName aiontest")
    a = "93.184.216.34"
    assert not m.has_address(a) and m.as_root([m.loop_command("add", a)], "test")
    for _ in range(20):
        if m.has_address(a): break
        time.sleep(0.5)
    assert m.has_address(a)
    s = m.ShareServer(m.Repack(ROOT)); assert s._reaches_itself(a)
    assert m.as_root([m.loop_command("delete", a)], "test") and not m.has_address(a)


@test("the list of ports tells local ones from public ones")
def ports():
    import socket
    m = load()
    a, b = socket.create_server(("127.0.0.1", 0)), socket.create_server(("0.0.0.0", 0))
    pa, pb = a.getsockname()[1], b.getsockname()[1]
    assert {pa, pb} <= m.listening_ports() and not m.open_to_network(pa) and m.open_to_network(pb)
    names = m.port_listener_names(pa); print("  listener:", names); assert len(names) == 1 and (os.environ.get("WINE") or "python" in str(names).lower())
    assert m.proc_rss(os.getpid()) > 1 << 20 and "run_tests" in m.proc_cmdline(os.getpid()) and m.nice_path("Q:\\x") == "Q:\\x"


@test("Start menu shortcuts are made and removed", True)
def shortcuts():
    aion("shortcuts")
    menu = os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs")
    for n in ("Aion Aetherfall.lnk", "Aion Aetherfall Control.lnk"):
        print("  ", n, "->", ps("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s'); $s.TargetPath; $s.Arguments" % os.path.join(menu, n)).splitlines())
        assert os.path.exists(os.path.join(menu, n))
    aion("remove-shortcuts"); assert not glob.glob(os.path.join(menu, "Aion Aetherfall*.lnk"))


@test("the window opens, runs commands and hides the Linux settings")
def window():
    m = load()
    try:
        from PyQt6 import QtCore, QtTest, QtWidgets
    except ImportError as e:
        raise AssertionError("no PyQt6: %s" % e)
    ctx = m.Context(m.build_parser().parse_args(["--repack", ROOT, "gui"]))
    (C, G, W), app = m.qt_app()
    panel = m.ControlPanel(ctx, C, G, W); panel.start()
    if "aion-py.exe" in CMD[0]:
        m.self_command = lambda: CMD
    def wait(cond, seconds=60):
        end = time.time() + seconds
        while time.time() < end and not cond():
            QtTest.QTest.qWait(100)
        assert cond()
    def shot(name):
        QtTest.QTest.qWait(300); panel.win.grab().save(os.path.join(os.environ["SHOTS"], name + ".png"))
    wait(lambda: panel.status and panel.settings); print("  settings:", {k: panel.settings.get(k) for k in ("profile", "disk", "error")}, panel.status)
    assert not panel.fx.isVisible() and not panel.switches["web"][0].isVisible() and panel.switches["disk"][0].isVisible()
    shot("window")
    panel._on_server_settings(); panel._on_share(); panel._on_admins(); QtTest.QTest.qWait(1500)
    for n, d in (("settings", panel.server_settings), ("share", panel.share), ("admins", panel.admins)):
        w = next(v for v in vars(d).values() if isinstance(v, W.QWidget) and v.isWindow()); w.grab().save(os.path.join(os.environ["SHOTS"], n + ".png")); w.close()
    assert panel.run_command(["start"], "Starting"); wait(lambda: not panel.busy() and panel.proc is None, 100)
    print("    | " + panel.view.toPlainText().replace("\n", "\n    | "))
    panel.refresh_status(); wait(lambda: panel.status["rows"].get("game-server") == "running"); shot("running")
    panel._on_stop(); wait(lambda: not panel.busy() and panel.proc is None, 100)
    print("    | " + panel.view.toPlainText().replace("\n", "\n    | ")); assert "Stopped." in panel.view.toPlainText()
    panel.win.close()


@test("double-clicking opens the window without leaving a console", True)
def double_click():
    w = os.path.join(os.path.dirname(CMD[0]), "Aion Control.exe")
    exe = [w] if os.path.exists(w) else [CMD[0].replace("python.exe", "pythonw.exe")] + CMD[1:]
    q = subprocess.Popen(exe, cwd=os.path.dirname(ROOT))
    title = ""
    for _ in range(40):
        time.sleep(0.5)
        title = ps("(Get-Process -Id %d).MainWindowTitle" % q.pid)
        if title: break
    print("  title:", title); q.kill(); assert title == "Aion Aetherfall", title


with contextlib.suppress(Exception):
    aion("stop", "--force")
print("\n" + "\n".join("%s  %s  %s" % ("OK    " if ok else "FAILED", name, why) for ok, name, why in results))
sys.exit(not all(ok for ok, _, _ in results))
