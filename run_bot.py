#!/usr/bin/env python3
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if os.name == "nt":
    VENV_PY = HERE / "venv" / "Scripts" / "python.exe"
else:
    VENV_PY = HERE / "venv" / "bin" / "python"


def run(cmd, **kwargs):
    return subprocess.run(cmd, cwd=HERE, **kwargs)


def pause(msg="Press Enter to close..."):
    try:
        input(msg)
    except (EOFError, KeyboardInterrupt):
        pass


def main():
    print("Hello in my bot")
    print("=" * 48)
    print("Dalili - Faculty of Specific Education, Benha University")
    print("=" * 48)
    print()

    if not (HERE / "requirements.txt").exists():
        print("ERROR: requirements.txt not found in this folder.")
        print("You are probably running this file from inside the ZIP")
        print("without extracting it, or the file was moved alone.")
        print()
        print('Fix: right-click the ZIP file, choose "Extract All",')
        print("then open the extracted folder and double-click run_bot.py.")
        pause()
        return 1

    python = str(VENV_PY) if VENV_PY.exists() else sys.executable
    if not VENV_PY.exists():
        print("[1/4] Creating virtual environment (first run only)...")
        r = run([sys.executable, "-m", "venv", "venv"])
        if r.returncode != 0:
            print("ERROR: could not create venv. Is Python installed")
            print("and in PATH? Install Python 3.11+ from python.org")
            print('and tick "Add python.exe to PATH" during setup.')
            pause()
            return 1
        python = str(VENV_PY)

    print("[2/4] Installing requirements...")
    r = run([python, "-m", "pip", "install", "-q", "-r", "requirements.txt"])
    if r.returncode != 0:
        print("ERROR: pip install failed. Check your internet connection.")
        pause()
        return 1

    if not (HERE / ".env").exists():
        print()
        print("WARNING: .env file not found!")
        print("Copy .env.example to .env and fill in your bot token and API key:")
        print("   copy .env.example .env")
        print("Then open .env in Notepad and fill the values.")
        pause()
        return 1

    print("[3/4] Starting the bot...")
    print()
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    r = run([python, "bot.py"], env=env)
    print()
    print("[4/4] The bot stopped (exit code: %s)." % r.returncode)
    pause("Press Enter to close this window...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
