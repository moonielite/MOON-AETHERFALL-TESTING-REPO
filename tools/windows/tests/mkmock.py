"""Makes a small stand-in for an installed repack: mkmock.py FOLDER JAVA_HOME MARIADB_FOLDER CONFIG_ROOT
No game files: three fake servers, a tiny database, the real folder layout, and config files from CONFIG_ROOT."""
import glob, json, os, shutil, subprocess, sys, zipfile
root, java, maria, conf = sys.argv[1:5]
java_out = os.environ.get("MOCK_JAVAC") or os.path.join(java, "bin", "javac.exe")
p = lambda *a: os.path.join(root, *a)
def w(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f: f.write(text)
w(p("REPACK.json"), "{}"); w(p("release.json"), '{"Version": "0.98.32"}'); w(p("FILES.json"), '{"files": []}')
shutil.copytree(java, p("Server", "runtime", "java"), dirs_exist_ok=True)
shutil.copytree(maria, p("Server", "database", "runtime"), dirs_exist_ok=True)
b = p("Server", "database", "runtime", "bin")
if not os.path.exists(os.path.join(b, "mysqld.exe")): shutil.copy(os.path.join(b, "mariadbd.exe"), os.path.join(b, "mysqld.exe"))
w(p("Server", "database", "credentials.json"), '{"port": 33306, "rootPassword": "Te$t pass\'word"}')
w(p("Server", "database", "bootstrap.sql"), """/*M!999999\\- enable the sandbox mode */
CREATE DATABASE aetherfall_ls; CREATE DATABASE aetherfall_gs; CREATE DATABASE aetherfall_cs;
CREATE TABLE aetherfall_ls.account_data (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(45), access_level TINYINT DEFAULT 0);
CREATE TABLE aetherfall_ls.gameservers (id INT); INSERT INTO aetherfall_ls.gameservers VALUES (1);
CREATE TABLE aetherfall_gs.players (id INT, name VARCHAR(50), account_id INT, account_name VARCHAR(50), race VARCHAR(20), online TINYINT DEFAULT 0, deletion_date TIMESTAMP NULL);
""")
for folder, cls, ports in (("login-server", "com.aionemu.loginserver.LoginServer", "2106, 9014"),
                           ("chat-server", "com.aionemu.chatserver.ChatServer", "10241, 9021"),
                           ("game-server", "com.aionemu.gameserver.GameServer", "7777, 8091")):
    d = p("Server", folder)
    shutil.copytree(os.path.join(conf, folder, "config"), os.path.join(d, "config"), dirs_exist_ok=True)
    src = p("src", folder); pkg, name = cls.rsplit(".", 1)
    w(os.path.join(src, *pkg.split("."), name + ".java"),
      "package %s; public class %s { public static void main(String[] a) throws Exception { Class.forName(\"FakeServer\")"
      ".getDeclaredMethod(\"run\", String.class, int[].class).invoke(null, \"%s\", new int[]{%s}); } }" % (pkg, name, name, ports))
    text = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "FakeServer.java")).read().replace("static void run", "public static void run")
    w(os.path.join(src, "FakeServer.java"), text)
    subprocess.check_call([java_out, "-d", os.path.join(src, "out")] + glob.glob(os.path.join(src, "**", "*.java"), recursive=True))
    os.makedirs(os.path.join(d, "libs"), exist_ok=True); os.makedirs(os.path.join(d, "log"), exist_ok=True)
    jar = os.path.join(d, "libs", "game-server-4.8-SNAPSHOT.jar" if folder == "game-server" else folder + ".jar")
    with zipfile.ZipFile(jar, "w") as z:
        out = os.path.join(src, "out")
        for dd, _, ff in os.walk(out):
            for f in ff: z.write(os.path.join(dd, f), os.path.relpath(os.path.join(dd, f), out).replace("\\", "/"))
        if folder == "game-server": z.writestr("com/aionemu/gameserver/services/SharedWindows.class", b"")
    args = ("-Xms%AETHERFALL_GS_MIN_HEAP% %AETHERFALL_GS_HEAP_ARGS% " if folder == "game-server" else "-Xmx512m ")
    w(os.path.join(d, "start.bat"), "\r\n".join(["@echo off", "setlocal", 'pushd "%~dp0"', 'set "JAVA_HOME=%~dp0..\\runtime\\java"',
        'set "PATH=%JAVA_HOME%\\bin;%PATH%"', "title Aetherfall - " + folder] + ([
        'IF EXIST "%~dp0config\\jvm-options.cmd" CALL "%~dp0config\\jvm-options.cmd"',
        'IF NOT DEFINED AETHERFALL_GS_MIN_HEAP SET "AETHERFALL_GS_MIN_HEAP=64m"',
        'IF NOT DEFINED AETHERFALL_GS_MAX_RAM_PERCENT SET "AETHERFALL_GS_MAX_RAM_PERCENT=25"',
        'SET "AETHERFALL_GS_HEAP_ARGS=-XX:MaxRAMPercentage=%AETHERFALL_GS_MAX_RAM_PERCENT%"',
        'IF DEFINED AETHERFALL_GS_MAX_HEAP SET "AETHERFALL_GS_HEAP_ARGS=-Xmx%AETHERFALL_GS_MAX_HEAP%"'] if folder == "game-server" else []) + [
        "", ":START", '"%JAVA_HOME%\\bin\\java.exe" ' + args + '-XX:+UseNUMA -DconsoleEncoding=CP850 -cp "libs/*" ' + cls,
        "if %ERRORLEVEL% EQU 2 goto START", "echo.", "echo %s has stopped." % folder, "popd", "pause", ""]))
w(p("Server", "game-server", "config", "jvm-options.cmd"), "@echo off\r\nset \"AETHERFALL_GS_MAX_HEAP=300m\"\r\n")
for rel in ("Client/bin64/aion.bin", "Client/Data/Items/Items.pak", "Client/Data/World/World.pak", "Client/Textures/Textures.pak",
            "Client/Mods/Launcher/Assets/atreia.png", "Client/Mods/Launcher/Assets/frame.png"):
    w(p(*rel.split("/")), "x")
for n in ("Database-Common.ps1", "Start-Database.ps1", "Start-Servers.ps1"):
    src = os.path.join(conf, "Control", n)
    if os.path.exists(src): os.makedirs(p("Control"), exist_ok=True); shutil.copy(src, p("Control", n))
    else: w(p("Control", n), "Write-DatabaseFile $iniPath $ini\r\n")
print("mock repack at", root)
