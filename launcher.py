"""DarkMail launcher — menu-bar app + native window.

Process model:
  * Main process: menu-bar item (rumps) + uvicorn server thread.
    Runs in the background syncing mail even with no window open.
  * Window process: same executable relaunched with `--window PORT`,
    showing the UI in a native WKWebView window (pywebview).
  * Double-clicking the app while it is already running just opens
    a new window onto the running instance.
"""

import os
import socket
import sys
import time
import signal
import threading
import traceback
from pathlib import Path

DEFAULT_PORT = 8025
APP_NAME = "DarkMail"


def get_bundle_dir():
    if getattr(sys, '_MEIPASS', None):
        # Running from PyInstaller bundle
        return Path(sys._MEIPASS)
    return Path(__file__).parent


def get_app_dir():
    """Create ~/Library/Application Support/DarkMail and populate it from the bundle."""
    import shutil

    bundle_dir = get_bundle_dir()
    data_dir = Path.home() / "Library" / "Application Support" / APP_NAME
    data_dir.mkdir(parents=True, exist_ok=True)

    # First run: install the clean default config (never ship personal config)
    config_dest = data_dir / "config.json"
    if not config_dest.exists():
        for candidate in ("config.default.json", "config.json"):
            default_config = bundle_dir / candidate
            if default_config.exists():
                shutil.copy2(default_config, config_dest)
                break

    for sub in ("data/attachments", "credentials", "static", "templates"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    for subdir in ("static", "templates"):
        src = bundle_dir / subdir
        dst = data_dir / subdir
        if src.exists():
            for f in src.iterdir():
                if f.is_file():
                    shutil.copy2(f, dst / f.name)

    for pyfile in ("database.py", "fetcher.py", "triager.py", "sender.py", "app.py"):
        src = bundle_dir / pyfile
        if src.exists():
            shutil.copy2(src, data_dir / pyfile)

    return data_dir


def setup_logging(app_dir):
    """Redirect stdout/stderr to log file for GUI launches only."""
    log_file = app_dir / "darkmail.log"
    try:
        log_handle = open(log_file, "a")
        log_handle.write(f"\n=== {APP_NAME} started at {time.strftime('%Y-%m-%d %H:%M:%S')} (pid {os.getpid()}) ===\n")
        log_handle.flush()

        if not sys.stdout or not sys.stdout.isatty():
            sys.stdout = log_handle
            sys.stderr = log_handle

        return log_handle
    except Exception:
        return None


def pick_port(preferred=DEFAULT_PORT, tries=20):
    """Return `preferred` if free, otherwise the next free port."""
    for port in range(preferred, preferred + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"No free port found in range {preferred}-{preferred + tries - 1}")


def check_running(app_dir):
    """Return the port of an already-running packaged instance, or None."""
    import json
    import urllib.request

    port_file = app_dir / "port"
    if not port_file.exists():
        return None
    try:
        port = int(port_file.read_text().strip())
    except (ValueError, OSError):
        return None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats", timeout=2) as r:
            data = json.load(r)
        if "stats" in data:
            return port
    except Exception:
        pass
    return None


def wait_for_server(port, timeout=15):
    """Block until the server accepts connections (or timeout)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.25)
    return False


# --- Window process -------------------------------------------------------

def run_window(port):
    """Native WKWebView window onto the running server."""
    import webview

    wait_for_server(port, timeout=15)
    url = f"http://127.0.0.1:{port}"
    kwargs = dict(width=1280, height=860, min_size=(900, 600))
    try:
        # macOS liquid-glass: transparent webview over an NSVisualEffectView
        webview.create_window(APP_NAME, url, transparent=True, vibrancy=True, **kwargs)
    except TypeError:
        # older pywebview without vibrancy support
        webview.create_window(APP_NAME, url, **kwargs)
    webview.start()


def spawn_window(port):
    """Launch the window as a separate process so the Cocoa event loops
    of rumps (menu bar) and pywebview (window) never collide."""
    import subprocess

    if getattr(sys, 'frozen', False):
        cmd = [sys.executable, "--window", str(port)]
    else:
        cmd = [sys.executable, os.path.abspath(__file__), "--window", str(port)]
    subprocess.Popen(cmd)


# --- Menu-bar process -----------------------------------------------------

def run_menubar(app_dir, port):
    import urllib.request
    import rumps
    import uvicorn

    config = uvicorn.Config(
        "app:app",
        host="127.0.0.1",
        port=port,
        log_level="info",
        access_log=True,
    )
    server = uvicorn.Server(config)

    # Server runs in a background thread; uvicorn skips signal handler
    # installation automatically off the main thread.
    threading.Thread(target=server.run, daemon=True).start()
    (app_dir / "port").write_text(str(port))

    def do_quit():
        server.should_exit = True
        try:
            (app_dir / "port").unlink()
        except Exception:
            pass
        rumps.quit_application()

    class DarkMailApp(rumps.App):

        @rumps.clicked("Open DarkMail")
        def open_win(self, _):
            spawn_window(port)

        @rumps.clicked("Sync Now")
        def sync_now(self, _):
            def do():
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/sync", method="POST")
                    urllib.request.urlopen(req, timeout=300)
                    rumps.notification(APP_NAME, "", "Sync finished")
                except Exception as e:
                    rumps.notification(APP_NAME, "", f"Sync failed: {e}")
            threading.Thread(target=do, daemon=True).start()

        @rumps.clicked("Quit DarkMail")
        def quit_app(self, _):
            do_quit()

    # Open the window on launch so the app doesn't feel invisible
    # (and so first-run setup is impossible to miss).
    def open_initial_window():
        wait_for_server(port, timeout=15)
        spawn_window(port)
    threading.Thread(target=open_initial_window, daemon=True).start()

    # Also handle plain TERM signals from the main thread
    signal.signal(signal.SIGTERM, lambda s, f: do_quit())

    app = DarkMailApp(APP_NAME, title="✉", quit_button=None)
    app.menu = ["Open DarkMail", "Sync Now", None, "Quit DarkMail"]
    app.run()


# --- Entry point ----------------------------------------------------------

def main():
    app_dir = None
    try:
        # Child process: window only
        if "--window" in sys.argv:
            i = sys.argv.index("--window")
            port = int(sys.argv[i + 1]) if len(sys.argv) > i + 1 else DEFAULT_PORT
            run_window(port)
            return

        app_dir = get_app_dir()
        setup_logging(app_dir)

        # Already running? Just open another window onto it.
        existing = check_running(app_dir)
        if existing:
            print(f"{APP_NAME} already running on port {existing} — opening window.")
            run_window(existing)
            return

        port = pick_port()
        if port != DEFAULT_PORT:
            print(f"Port {DEFAULT_PORT} busy (dev server?) — using port {port}.")

        # Load credentials from saved files
        creds_dir = app_dir / "credentials"
        if creds_dir.exists():
            for cred_file in creds_dir.glob("*.txt"):
                account_id = cred_file.stem
                env_var = f"EMAIL_PASS_{account_id.upper().replace('-', '_')}"
                if env_var not in os.environ:
                    os.environ[env_var] = cred_file.read_text().strip()

        os.chdir(str(app_dir))
        sys.path.insert(0, str(app_dir))

        run_menubar(app_dir, port)

    except KeyboardInterrupt:
        pass
    except BaseException as e:
        error_msg = f"{APP_NAME} crashed: {e!r}\n{traceback.format_exc()}\n"
        if app_dir:
            try:
                with open(app_dir / "darkmail.log", "a") as f:
                    f.write(error_msg)
            except Exception:
                pass
        try:
            print(error_msg, file=sys.__stderr__)
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
