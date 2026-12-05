"""Build the Windows release for RemoteAi's "Build & publish".

Run from anywhere:  py -3 scripts/release.py
Reads RELEASE_VERSION / RELEASE_TAG (only for messages: the project has no version
file). Installs the requirements plus PyInstaller, runs build.py, runs the packaged
app's --selftest (as CI does), and copies the result to dist/PlaylistHelper-Windows.exe.

The Mac .dmg files can only be built on a Mac; .github/workflows/build.yml makes them.
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "PlaylistHelper"


def run(*args: str) -> None:
    print(">", " ".join(args), flush=True)
    subprocess.run(args, cwd=ROOT, check=True)


def main() -> None:
    if sys.platform != "win32":
        sys.exit("This release script builds the Windows .exe and must run on Windows.")
    version = os.environ.get("RELEASE_VERSION", "dev")
    print(f"Building {NAME} {version}", flush=True)

    run(sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q",
        "-r", "requirements.txt", "pyinstaller")
    run(sys.executable, "build.py")

    exe = os.path.join(ROOT, "dist", f"{NAME}.exe")
    if not os.path.isfile(exe):
        sys.exit(f"build.py did not produce {exe}")

    # Same check as CI: the packaged app imports its modules, fetches a playlist and opens its window.
    report = os.path.join(ROOT, "build", "selftest.txt")
    os.makedirs(os.path.dirname(report), exist_ok=True)
    result = subprocess.run([exe, "--selftest", report], cwd=ROOT, timeout=600)
    if os.path.isfile(report):
        with open(report, encoding="utf-8", errors="replace") as f:
            print(f.read())
    if result.returncode != 0:
        sys.exit(f"Self-test failed (exit code {result.returncode})")

    out = os.path.join(ROOT, "dist", f"{NAME}-Windows.exe")
    shutil.copy2(exe, out)
    print(f"Built {os.path.relpath(out, ROOT)} ({os.path.getsize(out) // 1_000_000} MB)")


if __name__ == "__main__":
    main()
