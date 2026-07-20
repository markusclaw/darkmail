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

    for pyfile in ("database.py", "fetcher.py", "triager.py", "sender.py", "app.py", "notifications.py", "mailops.py"):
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

    # Lightweight logging for the window child process
    try:
        log_dir = Path.home() / "Library" / "Application Support" / APP_NAME
        log_dir.mkdir(parents=True, exist_ok=True)
        lh = open(log_dir / "darkmail.log", "a", buffering=1)
        if not sys.stdout or not sys.stdout.isatty():
            sys.stdout = lh
            sys.stderr = lh
        print(f"[window] pywebview {getattr(webview, '__version__', 'unknown')}, pid {os.getpid()}")
    except Exception:
        pass

    wait_for_server(port, timeout=15)
    url = f"http://127.0.0.1:{port}"
    kwargs = dict(width=1280, height=860, min_size=(900, 600),
                  background_color="#F4F4F1")
    window = webview.create_window(APP_NAME, url, **kwargs)
    print("[window] window created (flat, hidden title bar)")

    def mark_native():
        try:
            window.evaluate_js("document.documentElement.classList.add('native')")
        except Exception as e:
            print(f"[window] evaluate_js failed: {e}")

    def configure_window(tag=""):
        """Target DarkMail's own NSWindow (via pywebview window.native), log the
        real view hierarchy + Auto Layout status, then make the renderer fill the
        full content view (frame-based, with an Auto Layout fallback)."""
        try:
            import AppKit
            from Foundation import NSOperationQueue
            from AppKit import (NSWindowStyleMaskFullSizeContentView,
                                NSWindowTitleHidden, NSViewWidthSizable,
                                NSViewHeightSizable, NSLayoutConstraint)
            try:
                import WebKit
                WK = WebKit.WKWebView
            except Exception:
                WK = None
            sep_none = getattr(AppKit, "NSWindowTitlebarSeparatorStyleNone",
                               getattr(AppKit, "NSTitlebarSeparatorStyleNone", 1))

            def objc_cls(o):
                try:
                    return str(o.className())
                except Exception:
                    return o.__class__.__name__

            def resolve_windows():
                # Prefer pywebview's own native handle for THIS window.
                ns = getattr(window, "native", None)
                if ns is not None:
                    try:
                        if hasattr(ns, "contentView") and ns.contentView() is not None:
                            return [ns]
                        if hasattr(ns, "window") and ns.window() is not None:
                            return [ns.window()]
                    except Exception:
                        pass
                # Fallback: the wide (main) window only, never the 500x500 helper.
                out = []
                for w in AppKit.NSApplication.sharedApplication().windows():
                    cv = w.contentView()
                    if cv is not None and cv.frame().size.width >= 700:
                        out.append(w)
                return out

            def apply():
                try:
                    cream = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
                        0xF4/255.0, 0xF4/255.0, 0xF1/255.0, 1.0)
                    for w in resolve_windows():
                        cv = w.contentView()
                        if cv is None:
                            continue
                        w.setStyleMask_(w.styleMask() | NSWindowStyleMaskFullSizeContentView)
                        w.setTitlebarAppearsTransparent_(True)
                        w.setTitleVisibility_(NSWindowTitleHidden)
                        try: w.setTitle_("")
                        except Exception: pass
                        try: w.setTitlebarSeparatorStyle_(sep_none)
                        except Exception: pass
                        w.setMovableByWindowBackground_(True)
                        try:
                            w.setBackgroundColor_(cream); w.setOpaque_(True)
                        except Exception: pass
                        try:
                            cv.setWantsLayer_(True)
                            cv.layer().setBackgroundColor_(cream.CGColor())
                        except Exception: pass

                        if tag in ("loaded", "start"):
                            try:
                                print(f"[win {tag}] title={w.title()!r} visible={w.isVisible()} "
                                      f"frame={tuple(w.frame().size)} "
                                      f"contentView={tuple(cv.frame().size)} "
                                      f"layoutRect_h={w.contentLayoutRect().size.height}")
                            except Exception:
                                pass
                            def dump(v, d=0):
                                try:
                                    f = v.frame()
                                    al = "AL" if not v.translatesAutoresizingMaskIntoConstraints() else "frame"
                                    print(f"[view {tag}] {'  '*d}{objc_cls(v)} "
                                          f"x={f.origin.x:.0f} y={f.origin.y:.0f} "
                                          f"w={f.size.width:.0f} h={f.size.height:.0f} "
                                          f"hidden={v.isHidden()} {al}")
                                except Exception as ex:
                                    print(f"[view {tag}] {'  '*d} ERR {ex!r}")
                                for s in (v.subviews() or []):
                                    dump(s, d+1)
                            dump(cv)

                        # find renderer: WKWebView by class, else biggest subview
                        def find_web(v):
                            try:
                                if WK is not None and v.isKindOfClass_(WK):
                                    return v
                            except Exception:
                                pass
                            if "WebView" in objc_cls(v):
                                return v
                            for s in (v.subviews() or []):
                                r = find_web(s)
                                if r:
                                    return r
                            return None
                        web = find_web(cv)
                        if web is None:
                            best = None
                            for s in (cv.subviews() or []):
                                if best is None or s.frame().size.height > best.frame().size.height:
                                    best = s
                            web = best
                        if web is None:
                            print(f"[geom {tag}] no renderer found")
                            continue

                        try:
                            fb = web.frame()
                            print(f"[geom {tag}] renderer={objc_cls(web)} "
                                  f"before x={fb.origin.x:.0f} y={fb.origin.y:.0f} "
                                  f"w={fb.size.width:.0f} h={fb.size.height:.0f} "
                                  f"AL={not web.translatesAutoresizingMaskIntoConstraints()}")
                        except Exception:
                            pass

                        # Fill renderer + ancestors to their superview (frame-based)
                        v = web
                        while v is not None and v is not cv:
                            sup = v.superview()
                            if sup is None:
                                break
                            try:
                                v.setTranslatesAutoresizingMaskIntoConstraints_(True)
                                v.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
                                v.setFrame_(sup.bounds())
                            except Exception:
                                pass
                            v = sup

                        # If still Auto Layout (frame ignored), pin edges to contentView
                        try:
                            if not web.translatesAutoresizingMaskIntoConstraints():
                                web.setTranslatesAutoresizingMaskIntoConstraints_(False)
                                NSLayoutConstraint.activateConstraints_([
                                    web.topAnchor().constraintEqualToAnchor_(cv.topAnchor()),
                                    web.bottomAnchor().constraintEqualToAnchor_(cv.bottomAnchor()),
                                    web.leadingAnchor().constraintEqualToAnchor_(cv.leadingAnchor()),
                                    web.trailingAnchor().constraintEqualToAnchor_(cv.trailingAnchor()),
                                ])
                        except Exception as ex:
                            print(f"[geom {tag}] constraint pin failed: {ex!r}")

                        try:
                            fa = web.frame()
                            print(f"[geom {tag}] renderer after x={fa.origin.x:.0f} "
                                  f"y={fa.origin.y:.0f} w={fa.size.width:.0f} h={fa.size.height:.0f}")
                        except Exception:
                            pass
                except Exception as e:
                    print(f"[window] apply failed: {e!r}")
            NSOperationQueue.mainQueue().addOperationWithBlock_(apply)
        except Exception as e:
            print(f"[window] configure unavailable: {e!r}")

    def on_loaded():
        mark_native()
        configure_window("loaded")

    try:
        window.events.loaded += on_loaded
    except Exception as e:
        print(f"[window] loaded-event hook failed: {e}")

    def bootstrap():
        configure_window("start")
        # backstop re-applies while pywebview finishes laying out the webview
        for delay in (0.5, 1.5, 3.0):
            threading.Timer(delay, lambda: configure_window("timer")).start()

    webview.start(bootstrap)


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

        @rumps.clicked("Notifications")
        def toggle_notifications(self, sender):
            sender.state = 0 if sender.state else 1
            try:
                import notifications as N
                N.set_enabled(bool(sender.state))
            except Exception:
                pass

        @rumps.clicked("Quit DarkMail")
        def quit_app(self, _):
            do_quit()

    def flush_notifications(_timer):
        """Drain queued events from the sync thread and post them natively."""
        try:
            import notifications as N
            for item in N.drain():
                rumps.notification(item.get("title", APP_NAME),
                                   item.get("subtitle", ""),
                                   item.get("message", ""))
        except Exception:
            pass

    # Open the window on launch so the app doesn't feel invisible
    # (and so first-run setup is impossible to miss).
    def open_initial_window():
        wait_for_server(port, timeout=15)
        spawn_window(port)
    threading.Thread(target=open_initial_window, daemon=True).start()

    # Also handle plain TERM signals from the main thread
    signal.signal(signal.SIGTERM, lambda s, f: do_quit())

    # Menu-bar icon: template PNG (auto-adapts to light/dark, crisp on Retina).
    icon_path = None
    cand = get_bundle_dir() / "assets" / "menubar-icon.png"
    if cand.exists():
        icon_path = str(cand)

    if icon_path:
        # icon + wordmark side by side in the menu bar
        app = DarkMailApp(APP_NAME, title="DarkMail", icon=icon_path,
                          template=True, quit_button=None)
    else:
        # fallback to a text glyph if the icon asset is missing
        app = DarkMailApp(APP_NAME, title="✉ DarkMail", quit_button=None)
    app.menu = ["Open DarkMail", "Sync Now", None, "Notifications", None, "Quit DarkMail"]
    try:
        app.menu["Notifications"].state = 1  # on by default
    except Exception:
        pass

    # Poll the notification queue every 4s and post on the main thread.
    rumps.Timer(flush_notifications, 4).start()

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
