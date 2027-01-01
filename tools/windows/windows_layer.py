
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
