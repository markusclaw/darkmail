# DarkMail

**Email for humans and their bots.** A native macOS email client with local
IMAP/SMTP and AI triage — your mail never leaves your machine.

- Local-first: mail is stored in a SQLite database under
  `~/Library/Application Support/DarkMail`. No cloud, no third parties.
- AI triage: importance scoring, categorization, and summaries via a local
  [Ollama](https://ollama.com) model. Nothing is sent to remote AI services.
- Works with any IMAP/SMTP provider (presets for Gmail, iCloud, Fastmail,
  Titan, and custom servers).

## Install (macOS)

1. Download the latest `DarkMail-x.y.z.dmg` from
   [Releases](https://github.com/markusclaw/darkmail/releases).
2. Open the DMG and drag **DarkMail.app** to **Applications**.
3. **First launch:** this build is not notarized by Apple, so right-click
   (Control-click) DarkMail.app → **Open** → **Open**. Only needed once.
4. Your browser opens the setup wizard at `http://localhost:8025` —
   connect your email account there.

If port 8025 is taken, DarkMail automatically uses the next free port.

## AI triage (optional)

Install [Ollama](https://ollama.com) and pull a model
(e.g. `ollama pull qwen2.5:14b-instruct-q4_K_M`). Point DarkMail at it during
setup. Without Ollama, DarkMail still works as a mail client — triage is
simply skipped.

## Build from source

Requires macOS with Python 3 and pip.

```bash
git clone https://github.com/markusclaw/darkmail.git
cd darkmail
./build.sh
```

This produces `dist/DarkMail.app` and `dist/DarkMail-<version>.dmg`,
ad-hoc code-signed. The build fails intentionally if any personal
configuration is detected in the bundle.

## Run in dev mode

```bash
pip3 install -r requirements.txt
cp config.default.json config.json   # then edit: add your account
export EMAIL_PASS_<ACCOUNT_ID>='your-password'
python3 app.py
```

Open http://localhost:8025.

`config.json` is git-ignored — it holds your personal account settings and
must never be committed.

## Architecture

| Piece | Role |
|---|---|
| `launcher.py` | App entry point: sets up `~/Library/Application Support/DarkMail`, picks a free port, starts the server, opens the browser |
| `app.py` | FastAPI web app (inbox UI + JSON API) |
| `fetcher.py` | IMAP sync |
| `sender.py` | SMTP send |
| `triager.py` | Ollama-based triage |
| `database.py` | SQLite storage |
| `darkmail.spec` / `build.sh` | PyInstaller packaging + DMG build |

The server binds to `127.0.0.1` only.

## License

TBD.
