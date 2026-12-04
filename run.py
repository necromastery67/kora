# language: Python, file: run.py
# One-command start: virtual environment, dependencies, example regulations, server, browser.
#   python run.py                 start and open the browser
#   python run.py --no-browser    start without opening the browser
#   PORT=8000 python run.py       another port
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import venv
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
DOCS = ROOT / "docs"
DATA = ROOT / "data"
EXAMPLES = DOCS / "examples"
DEFAULT_PORT = 8899


def python_in(venv_dir: Path) -> str:
    return str(venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))


def say(text: str):
    print("  > " + text, flush=True)


def env_port() -> str:
    """PORT from the environment, else from .env, else the default."""
    value = os.environ.get("PORT", "").strip()
    if not value and (ROOT / ".env").exists():
        for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            key, sep, val = line.partition("=")
            if sep and key.strip() in ("PORT", "export PORT"):
                value = val.strip().strip("\"'")
    return value or str(DEFAULT_PORT)


def prepare() -> str:
    """The interpreter of the project's virtual environment, with dependencies installed."""
    if sys.version_info < (3, 10):
        sys.exit("Kora needs Python 3.10 or newer, this one is " + sys.version.split()[0])
    py = python_in(VENV)
    if not Path(py).exists():
        say("creating the virtual environment (.venv), the first start takes a minute...")
        venv.create(VENV, with_pip=True)
    # the stamp remembers which requirements.txt was installed, so an update installs the rest
    stamp = VENV / ".kora-requirements"
    wanted = hashlib.sha256((ROOT / "requirements.txt").read_bytes()).hexdigest()
    try:
        installed = stamp.read_text(encoding="utf-8").strip()
    except OSError:
        installed = ""
    if installed != wanted:
        say("installing dependencies...")
        code = subprocess.call([py, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")])
        if code:
            sys.exit("The dependencies did not install. See the messages above.")
        stamp.write_text(wanted, encoding="utf-8")
    return py


def seed_examples():
    """First start with an empty docs/: copy the example regulations in, once."""
    marker = DATA / "examples_copied"
    if marker.exists():
        return
    DOCS.mkdir(exist_ok=True)
    DATA.mkdir(exist_ok=True)
    if EXAMPLES.is_dir() and not any(DOCS.glob("*.txt")):
        for src in sorted(EXAMPLES.glob("*.txt")):
            shutil.copy(src, DOCS / src.name)
        say("example regulations copied into docs/ - replace them with your own")
    marker.write_text("yes\n", encoding="utf-8")


def port_is_free(port: str) -> bool:
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", int(port)))
        return True
    except (OSError, ValueError):
        return False


def open_when_up(url: str):
    for _ in range(120):
        try:
            urllib.request.urlopen(url, timeout=1)
            break
        except urllib.error.HTTPError:
            break   # the server answers, even if with an error
        except OSError:
            time.sleep(0.5)
    webbrowser.open(url)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    no_browser = "--no-browser" in sys.argv[1:]
    port = env_port()
    url = f"http://127.0.0.1:{port}"
    if not port_is_free(port):
        say(f"port {port} is busy: Kora is probably already running at {url}")
        if not no_browser:
            webbrowser.open(url)
        return
    py = prepare()
    seed_examples()
    say(f"Kora is at {url}   (Ctrl+C stops it)")
    if not no_browser:
        threading.Thread(target=open_when_up, args=(url,), daemon=True).start()
    sys.exit(subprocess.call(
        [py, "-m", "uvicorn", "kora.main:app", "--host", "127.0.0.1", "--port", port], cwd=ROOT))


if __name__ == "__main__":
    main()
