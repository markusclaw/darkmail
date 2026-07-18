"""DarkMail launcher — starts the server and opens the browser."""

import os
import socket
import sys
import time
import signal
import webbrowser
import threading
import traceback
from pathlib import Path

DEFAULT_PORT = 8025


def get_bundle_dir():
    if getattr(sys, '_MEIPASS', None):
        # Running from PyInstaller bundle
        return Path(sys._MEIPASS)
    return Path(__file__).parent


def get_app_dir():
    """Create ~/Library/Application Support/DarkMail and populate it from the bundle."""
    import shutil

    bundle_dir = get_bundle_dir()
    data_dir = Path.home() / "Library" / "Application Support" / "DarkMail"
    data_dir.mkdir(parents=True, exist_ok=True)

    # First run: install the clean default config.
    # We ship config.default.json (no accounts) — the personal dev config.json
    # must never end up in the bundle.
    config_dest = data_dir / "config.json"
    if not config_dest.exists():
        for candidate in ("config.default.json", "config.json"):
            default_config = bundle_dir / candidate
            if default_config.exists():
                shutil.copy2(default_config, config_dest)
                break

    # Ensure subdirectories exist
    for sub in ("data/attachments", "credentials", "static", "templates"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    # Copy static assets and templates from bundle
    for subdir in ("static", "templates"):
        src = bundle_dir / subdir
        dst = data_dir / subdir
        if src.exists():
            for f in src.iterdir():
                if f.is_file():
                    shutil.copy2(f, dst / f.name)

    # Copy Python modules from bundle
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
        log_handle.write(f"\n=== DarkMail started at {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
        log_handle.flush()

        # Only redirect if NOT running from a terminal (GUI launch)
        if not sys.stdout or not sys.stdout.isatty():
            sys.stdout = log_handle
            sys.stderr = log_handle

        return log_handle
    except Exception:
        return None


def pick_port(preferred=DEFAULT_PORT, tries=20):
    """Return `preferred` if free, otherwise the next free port.

    This is what used to make the app die instantly on launch: the dev
    server (launchd agent) was already bound to 8025, uvicorn failed to
    bind, and the process exited — which looks exactly like a crash.
    """
    for port in range(preferred, preferred + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(
        f"No free port found in range {preferred}-{preferred + tries - 1}"
    )


def open_browser(port, delay=3):
    """Open browser after a short delay to let server fully start."""
    time.sleep(delay)
    try:
        webbrowser.open(f"http://localhost:{port}")
    except Exception:
        pass


def main():
    app_dir = None
    try:
        app_dir = get_app_dir()

        # Set up logging FIRST so any later failure is captured
        setup_logging(app_dir)

        port = pick_port()
        if port != DEFAULT_PORT:
            print(f"Port {DEFAULT_PORT} busy (another DarkMail/dev server running?) — using port {port}.")

        # Load credentials from saved files
        creds_dir = app_dir / "credentials"
        if creds_dir.exists():
            for cred_file in creds_dir.glob("*.txt"):
                account_id = cred_file.stem
                env_var = f"EMAIL_PASS_{account_id.upper().replace('-', '_')}"
                if env_var not in os.environ:
                    os.environ[env_var] = cred_file.read_text().strip()

        # Open browser in background thread
        threading.Thread(target=open_browser, args=(port,), daemon=True).start()

        # Start the server
        os.chdir(str(app_dir))
        sys.path.insert(0, str(app_dir))

        import uvicorn

        # Bind localhost only — this is a personal mail UI with no auth;
        # 0.0.0.0 exposed it to the whole LAN.
        config = uvicorn.Config(
            "app:app",
            host="127.0.0.1",
            port=port,
            log_level="info",
            access_log=True,
        )
        server = uvicorn.Server(config)

        # Handle shutdown signals gracefully
        def handle_signal(sig, frame):
            server.should_exit = True

        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)

        # This blocks until the server is stopped
        server.run()

    except KeyboardInterrupt:
        pass
    except BaseException as e:
        # BaseException so we also catch SystemExit from uvicorn startup
        # failures — previously those vanished without a trace.
        error_msg = f"DarkMail crashed: {e!r}\n{traceback.format_exc()}\n"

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
