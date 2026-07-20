# DarkMail — Native Shell (proof of concept)

A native Swift/AppKit macOS app that **owns the NSWindow and WKWebView** and
hosts the existing DarkMail web UI + Python backend unchanged. This exists to
fix the title-bar problem for good (pywebview never gave us window ownership)
and to open a path to native features later.

**Nothing here touches the working pywebview build.** That still lives in the
parent folder and builds with `./build.sh` as before.

## Architecture

```
DarkMail.app (native)
├── Swift/AppKit shell      ← owns NSWindow, traffic lights, WKWebView, lifecycle
└── Resources/server/       ← the existing Python app (FastAPI, Jinja, IMAP, triage, Markus)
```

The shell launches `server_main.py`, which picks a free 127.0.0.1 port, prints
`DARKMAIL_PORT=<port>`, and runs uvicorn. The shell reads that port, waits for
`/health`, then loads `http://127.0.0.1:<port>/` in a WKWebView that **is** the
window's content view — so content fills under the traffic lights natively.

## Build & run (on the Mac)

Requires Xcode (or Command Line Tools with `swiftc`) and the same python3 deps
as the pywebview build.

```bash
cd ~/Documents/markus-mail/native-shell
./build-native.sh
open build/DarkMail.app
```

## Acceptance test

- Cream sidebar reaches the top rounded window edge
- No dark/white title-bar band
- Traffic lights float over the sidebar
- Existing dashboard renders unchanged; IMAP + triage still work

## Known PoC limitations / next steps

- Uses the machine's `python3` (not a bundled runtime). Bundling Python is a
  later step for distribution.
- No per-launch session token on the UI yet (bound to 127.0.0.1 only). Add a
  token check before public distribution.
- Menus/keyboard shortcuts are minimal — to be added natively next.
- The menu-bar background agent (rumps) is not part of this shell yet; the
  window-based flow is the PoC focus.
