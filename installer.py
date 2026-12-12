#!/usr/bin/env python3

import argparse
import ctypes
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


APP_FILES = (
    "racer-doer.py",
    "ui_handler.py",
    "system_messages.json",
    "requirements.txt",
)
MODELS = ("gemma4:e2b", "gemma4:e4b", "gemma4:12b")
GITHUB_RAW_BASE = (
    "https://raw.githubusercontent.com/thingsparentsdo-droid/racer-doer/main/"
)


def is_windows():
    return platform.system() == "Windows"


def resource_path(name):
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    bundled = base / name
    if bundled.exists():
        return bundled

    target = Path(tempfile.gettempdir()) / "racer-installer" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(GITHUB_RAW_BASE + name, target)
    return target


def default_app_dir():
    if is_windows():
        local_app_data = Path(
            os.environ.get(
                "LOCALAPPDATA",
                Path.home() / "AppData" / "Local",
            )
        )
        return local_app_data / "RacerDoer"
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "RacerDoer"
    data_home = Path(
        os.environ.get(
            "XDG_DATA_HOME",
            Path.home() / ".local" / "share",
        )
    )
    return data_home / "racer-doer"


def run(command, cwd=None):
    print("+", " ".join(shlex.quote(str(part)) for part in command))
    subprocess.run(command, cwd=cwd, check=True)


def find_python_command():
    if not getattr(sys, "frozen", False):
        return [sys.executable]

    candidates = (
        (["py", "-3"], "py"),
        (["python"], "python"),
        (["python3"], "python3"),
    )
    for command, executable in candidates:
        if shutil.which(executable):
            return command
    return None


def install_python_windows():
    if shutil.which("winget") is None:
        raise RuntimeError(
            "Python is not installed and Windows Package Manager is unavailable."
        )
    run([
        "winget",
        "install",
        "--id",
        "Python.Python.3.14",
        "--exact",
        "--accept-package-agreements",
        "--accept-source-agreements",
    ])


def ensure_python_command():
    command = find_python_command()
    if command:
        return command
    if is_windows():
        install_python_windows()
        command = find_python_command()
        if command:
            return command
    raise RuntimeError(
        "Python 3.10 or newer is required. Install Python and rerun this installer."
    )


def venv_python(app_dir):
    if is_windows():
        return app_dir / ".venv" / "Scripts" / "python.exe"
    return app_dir / ".venv" / "bin" / "python"


def copy_app_files(app_dir):
    app_dir.mkdir(parents=True, exist_ok=True)
    for name in APP_FILES:
        source = resource_path(name)
        target = app_dir / name
        if source.resolve() != target.resolve():
            shutil.copy2(source, target)
    (app_dir / "content").mkdir(exist_ok=True)
    (app_dir / "artifacts").mkdir(exist_ok=True)


def create_virtual_environment(app_dir, python_command):
    python = venv_python(app_dir)
    if not python.exists():
        run([*python_command, "-m", "venv", str(app_dir / ".venv")])
    if not python.exists():
        raise RuntimeError(f"Could not create the app virtual environment at {app_dir}.")
    return python


def install_python_dependencies(app_dir, python):
    run([str(python), "-m", "pip", "install", "--upgrade", "pip"])
    run([
        str(python),
        "-m",
        "pip",
        "install",
        "-r",
        str(app_dir / "requirements.txt"),
    ])


def find_ollama():
    executable = shutil.which("ollama")
    if executable:
        return Path(executable)

    candidates = []
    if is_windows():
        local_app_data = Path(
            os.environ.get(
                "LOCALAPPDATA",
                Path.home() / "AppData" / "Local",
            )
        )
        candidates.append(local_app_data / "Programs" / "Ollama" / "ollama.exe")
    else:
        candidates.extend([
            Path("/usr/local/bin/ollama"),
            Path("/usr/bin/ollama"),
            Path("/opt/homebrew/bin/ollama"),
            Path.home() / ".local" / "bin" / "ollama",
        ])

    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def ensure_ollama():
    ollama = find_ollama()
    if ollama:
        return ollama

    if is_windows():
        run([
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            "irm https://ollama.com/install.ps1 | iex",
        ])
    else:
        run([
            "sh",
            "-c",
            "curl -fsSL https://ollama.com/install.sh | sh",
        ])

    ollama = find_ollama()
    if ollama is None:
        raise RuntimeError("Ollama was installed but its command could not be found.")
    return ollama


def pull_models(ollama):
    for model in MODELS:
        run([str(ollama), "pull", model])


def add_windows_user_path(directory):
    import winreg

    key = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        "Environment",
        0,
        winreg.KEY_READ | winreg.KEY_SET_VALUE,
    )
    try:
        try:
            current = winreg.QueryValueEx(key, "Path")[0]
        except FileNotFoundError:
            current = ""
        entries = [entry.strip() for entry in current.split(";") if entry.strip()]
        directory_text = str(directory)
        if directory_text.casefold() not in {
            entry.casefold() for entry in entries
        }:
            entries.append(directory_text)
            winreg.SetValueEx(
                key,
                "Path",
                0,
                winreg.REG_EXPAND_SZ,
                ";".join(entries),
            )
    finally:
        winreg.CloseKey(key)

    ctypes.windll.user32.SendMessageTimeoutW(
        0xFFFF,
        0x001A,
        0,
        "Environment",
        0x0002,
        5000,
        None,
    )


def create_windows_launcher(app_dir):
    launcher_dir = app_dir / "bin"
    launcher_dir.mkdir(parents=True, exist_ok=True)
    launcher = launcher_dir / "racer.cmd"
    launcher.write_text(
        '@echo off\r\n'
        '"%~dp0..\\.venv\\Scripts\\python.exe" '
        '"%~dp0..\\racer-doer.py" %*\r\n',
        encoding="utf-8",
    )
    add_windows_user_path(launcher_dir)


def add_unix_user_path():
    launcher_dir = Path.home() / ".local" / "bin"
    shell_name = Path(os.environ.get("SHELL", "")).name
    rc_file = Path.home() / (
        ".zshrc" if shell_name == "zsh" else ".bashrc"
    )
    path_line = 'export PATH="$HOME/.local/bin:$PATH"'
    existing = rc_file.read_text(encoding="utf-8") if rc_file.exists() else ""
    if path_line not in existing:
        with rc_file.open("a", encoding="utf-8") as rc:
            if existing and not existing.endswith("\n"):
                rc.write("\n")
            rc.write(f"\n{path_line}\n")


def create_unix_launcher(app_dir):
    launcher_dir = Path.home() / ".local" / "bin"
    launcher_dir.mkdir(parents=True, exist_ok=True)
    launcher = launcher_dir / "racer"
    python = shlex.quote(str(venv_python(app_dir)))
    script = shlex.quote(str(app_dir / "racer-doer.py"))
    launcher.write_text(
        f"#!/usr/bin/env sh\nexec {python} {script} \"$@\"\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    add_unix_user_path()


def create_launcher(app_dir):
    if is_windows():
        create_windows_launcher(app_dir)
    else:
        create_unix_launcher(app_dir)


def confirm_install(yes):
    if yes:
        return True
    print("This will install Racer Doer, Ollama, and the required Gemma models.")
    try:
        answer = input("Continue? [Y/n]: ").strip().casefold()
    except EOFError:
        return False
    return answer in {"", "y", "yes"}


def print_usage():
    print("\nRacer Doer installation complete.")
    print("Open a new terminal so the updated PATH is loaded.")
    print("Run:")
    print("  racer")
    print("\nUseful terminal commands:")
    print("  /help")
    print("  /voice on")
    print("  /voice off")
    print("  /new")
    print("  /chats")
    print("\nPress Ctrl+C to exit Racer Doer.")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Install Racer Doer, Ollama, and required local models."
    )
    parser.add_argument(
        "--app-dir",
        type=Path,
        help="Override the application installation directory.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Install without an interactive confirmation.",
    )
    parser.add_argument(
        "--skip-ollama",
        action="store_true",
        help="Do not install Ollama.",
    )
    parser.add_argument(
        "--skip-models",
        action="store_true",
        help="Do not download the required models.",
    )
    parser.add_argument(
        "--skip-launcher",
        action="store_true",
        help="Do not create a racer terminal launcher.",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    if not confirm_install(args.yes):
        print("Installation cancelled.")
        return 0

    app_dir = (
        args.app_dir.expanduser().resolve()
        if args.app_dir
        else default_app_dir()
    )
    print(f"Installing Racer Doer to {app_dir}")

    try:
        copy_app_files(app_dir)
        python_command = ensure_python_command()
        python = create_virtual_environment(app_dir, python_command)
        install_python_dependencies(app_dir, python)

        if not args.skip_ollama:
            ollama = ensure_ollama()
        else:
            ollama = find_ollama()
            if ollama is None:
                raise RuntimeError(
                    "Ollama was skipped but no Ollama command was found."
                )

        if not args.skip_models:
            pull_models(ollama)

        if not args.skip_launcher:
            create_launcher(app_dir)
        print_usage()
    except (
        OSError,
        RuntimeError,
        subprocess.CalledProcessError,
        urllib.error.URLError,
        ValueError,
    ) as error:
        print(f"Installation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
