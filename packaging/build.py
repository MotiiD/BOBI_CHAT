"""Build BOBI for Windows: single files, a ready-to-run folder, or an installer.

    py -3.14 packaging/build.py onefile  [app|server|all]
    py -3.14 packaging/build.py folder
    py -3.14 packaging/build.py installer

Run it with the Python that has PyInstaller AND pywebview installed -- on the
build machine that is `py -3.14` (packaging skill, gotcha #10). The VS Code
tasks in .vscode/tasks.json call it that way.

onefile    dist/app/BOBI.exe and dist/server/BOBI-SERVER.exe, each with a
           copy of its config.json -- the original two builds, unchanged.
           One file each, but every launch unpacks itself to a temp folder,
           which is slower and is what Windows Defender's machine-learning
           checks most often mistake for malware.

folder     dist/BOBI/, laid out exactly the way the source tree is, so the
           relative paths in both config.json files work as they are:

               dist/BOBI/app/BOBI.exe          + _internal/, config.json
               dist/BOBI/server/BOBI-SERVER.exe + _internal/, config.json
               dist/BOBI/queue/requests, queue/responses
               dist/BOBI/history

           Copy the whole BOBI folder anywhere and run app/BOBI.exe. Starts
           instantly (nothing to unpack) and is flagged far less often.

installer  The folder build, wrapped by NSIS into dist/installer/BOBI-Setup.exe
           (packaging/installer.nsi). Installs per user, no admin.

The configs that ship are cleaned: no client_id (each install makes its own
on first run, so two installs never share one) and no API key (the server
reads it from the environment variable llm.api_key_env).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICON = os.path.join(ROOT, "pic", "logo-rounded.ico")
WEB = os.path.join(ROOT, "app", "web")
NSIS_SCRIPT = os.path.join(ROOT, "packaging", "installer.nsi")
VERSION = "2.0.0"

MAKENSIS_CANDIDATES = [
    os.path.join(os.environ.get("ProgramFiles(x86)", ""), "NSIS", "makensis.exe"),
    os.path.join(os.environ.get("ProgramFiles", ""), "NSIS", "makensis.exe"),
]


def say(message):
    print(f"[build] {message}", flush=True)


def check_tools():
    """Fail early, in words, rather than with a half-built dist/."""
    missing = []
    for module, why in (("PyInstaller", "to build"), ("webview", "for the app (pywebview)")):
        try:
            __import__(module)
        except ImportError:
            missing.append(f"{module} ({why})")
    if missing:
        sys.exit(
            f"This Python ({sys.executable}) is missing: {', '.join(missing)}.\n"
            "Run the build with the Python that has them, e.g.  py -3.14 packaging/build.py ..."
        )


def pyinstaller(name, script, paths, mode, distpath, workpath, console, data=None, exclude=()):
    args = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
        "--name", name, f"--{mode}", "--console" if console else "--windowed",
        "--icon", ICON,
        "--distpath", distpath, "--workpath", workpath, "--specpath", workpath,
    ]
    for path in paths:
        args += ["--paths", os.path.join(ROOT, path)]
    for module in exclude:
        args += ["--exclude-module", module]
    if data:
        # Absolute source: a relative one breaks with a custom --specpath
        # (packaging skill, gotcha #4).
        args += ["--add-data", f"{data};web"]
    args.append(os.path.join(ROOT, script))
    say(f"PyInstaller {name} ({mode})")
    subprocess.run(args, cwd=ROOT, check=True)


def build_app(mode, distpath, workpath):
    pyinstaller("BOBI", "app/main.py", ["app", "contract"], mode, distpath,
                os.path.join(workpath, "app"), console=False, data=WEB)


def build_server(mode, distpath, workpath):
    # openai/httpx2 stay out: a build machine that happens to have them would
    # otherwise ship 30 MB nobody asked for (gotcha #9).
    pyinstaller("BOBI-SERVER", "server/main.py", ["server", "contract"], mode, distpath,
                os.path.join(workpath, "server"), console=True,
                exclude=("openai", "httpx2"))


def clean_config(source, target, drop_client_id=False):
    """Copy a config.json without anything that belongs to one machine."""
    with open(source, encoding="utf-8") as f:
        config = json.load(f)
    if drop_client_id:
        config["client_id"] = ""
    if isinstance(config.get("llm"), dict):
        config["llm"]["api_key"] = ""
    with open(target, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write("\n")


# -- The three builds --

def onefile(which):
    work = os.path.join(ROOT, "build", "onefile")
    if which in ("app", "all"):
        out = os.path.join(ROOT, "dist", "app")
        build_app("onefile", out, work)
        # The developer's own config, as these tasks always copied it
        # (gotcha #1: never bundled, always copied in after).
        shutil.copy2(os.path.join(ROOT, "app", "config.json"), os.path.join(out, "config.json"))
        say(f"done: {os.path.join(out, 'BOBI.exe')}")
    if which in ("server", "all"):
        out = os.path.join(ROOT, "dist", "server")
        build_server("onefile", out, work)
        shutil.copy2(os.path.join(ROOT, "server", "config.json"), os.path.join(out, "config.json"))
        say(f"done: {os.path.join(out, 'BOBI-SERVER.exe')}")


def folder():
    """dist/BOBI/, ready to run or to wrap in the installer."""
    work = os.path.join(ROOT, "build", "onedir")
    staging = os.path.join(work, "dist")
    target = os.path.join(ROOT, "dist", "BOBI")

    build_app("onedir", staging, work)
    build_server("onedir", staging, work)

    if os.path.exists(target):
        say(f"replacing {target}")
        shutil.rmtree(target)
    # PyInstaller names each folder after its exe; the layout wants app/ and
    # server/, the same depth as in the source tree (gotcha #6).
    shutil.copytree(os.path.join(staging, "BOBI"), os.path.join(target, "app"))
    shutil.copytree(os.path.join(staging, "BOBI-SERVER"), os.path.join(target, "server"))
    clean_config(os.path.join(ROOT, "app", "config.json"),
                 os.path.join(target, "app", "config.json"), drop_client_id=True)
    clean_config(os.path.join(ROOT, "server", "config.json"),
                 os.path.join(target, "server", "config.json"))
    for sub in (("queue", "requests"), ("queue", "responses"), ("history",)):
        os.makedirs(os.path.join(target, *sub), exist_ok=True)
    say(f"done: {target}  (run app\\BOBI.exe)")
    return target


def installer():
    makensis = next((p for p in MAKENSIS_CANDIDATES if os.path.isfile(p)), None) \
        or shutil.which("makensis")
    if not makensis:
        sys.exit("NSIS is not installed (makensis.exe not found). Get it from nsis.sourceforge.io.")

    source = folder()
    out_dir = os.path.join(ROOT, "dist", "installer")
    os.makedirs(out_dir, exist_ok=True)
    out_file = os.path.join(out_dir, "BOBI-Setup.exe")
    say("NSIS installer")
    subprocess.run(
        [makensis, "/V2", f"/DVERSION={VERSION}", f"/DSOURCE={source}",
         f"/DOUTFILE={out_file}", f"/DICON={ICON}", NSIS_SCRIPT],
        cwd=ROOT, check=True,
    )
    say(f"done: {out_file}")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="kind", required=True)
    one = sub.add_parser("onefile", help="dist/app/BOBI.exe, dist/server/BOBI-SERVER.exe")
    one.add_argument("which", nargs="?", default="all", choices=("app", "server", "all"))
    sub.add_parser("folder", help="dist/BOBI/ ready-to-run folder")
    sub.add_parser("installer", help="dist/installer/BOBI-Setup.exe")
    args = parser.parse_args()

    check_tools()
    if args.kind == "onefile":
        onefile(args.which)
    elif args.kind == "folder":
        folder()
    else:
        installer()


if __name__ == "__main__":
    main()
