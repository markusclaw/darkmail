#!/usr/bin/env python3
"""Headless DarkMail server for the native Swift shell.

Picks a free loopback port, reuses the same runtime setup as the pywebview
launcher (copies bundle files into ~/Library/Application Support/DarkMail,
loads saved credentials), announces the port on stdout as
    DARKMAIL_PORT=<port>
then runs uvicorn. No window, no menu bar — the Swift shell owns those.
"""
import os
import sys
import socket
from pathlib import Path

HERE = Path(__file__).resolve().parent
# server files live either alongside (bundled into Resources/server) or in the
# parent markus-mail dir during dev.
for cand in (HERE, HERE.parent):
    if (cand / "app.py").exists():
        ROOT = cand
        break
else:
    ROOT = HERE.parent
sys.path.insert(0, str(ROOT))


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    # Reuse the launcher's app-dir setup (copies templates/static/py into
    # Application Support and ensures data dirs) without importing the GUI bits.
    try:
        from launcher import get_app_dir
        app_dir = get_app_dir()
    except Exception as e:
        print(f"[server] get_app_dir failed ({e}); running from source dir", flush=True)
        app_dir = ROOT

    # Load saved credentials into the environment
    creds = Path(app_dir) / "credentials"
    if creds.exists():
        for cf in creds.glob("*.txt"):
            aid = cf.stem
            ev = f"EMAIL_PASS_{aid.upper().replace('-', '_')}"
            os.environ.setdefault(ev, cf.read_text().strip())

    os.chdir(str(app_dir))
    sys.path.insert(0, str(app_dir))

    port = int(os.environ.get("DARKMAIL_PORT") or free_port())
    print(f"DARKMAIL_PORT={port}", flush=True)

    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
