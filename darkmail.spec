# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for DarkMail

import os
from pathlib import Path

block_cipher = None
base_dir = os.path.dirname(os.path.abspath(SPEC))

# Read version from VERSION file
version_file = Path(base_dir) / "VERSION"
version = version_file.read_text().strip() if version_file.exists() else "1.0.0"

a = Analysis(
    ['launcher.py'],
    pathex=[base_dir],
    binaries=[],
    datas=[
        ('config.default.json', '.'),
        ('app.py', '.'),
        ('notifications.py', '.'),
        ('darkmail_mcp.py', '.'),
        ('database.py', '.'),
        ('fetcher.py', '.'),
        ('triager.py', '.'),
        ('sender.py', '.'),
        ('mailops.py', '.'),
        ('static/*', 'static'),
        ('assets/*', 'assets'),
        ('templates/*', 'templates'),
    ],
    hiddenimports=[
        # uvicorn (ASGI server)
        'uvicorn',
        'uvicorn.logging',
        'uvicorn.loops',
        'uvicorn.loops.auto',
        'uvicorn.protocols',
        'uvicorn.protocols.http',
        'uvicorn.protocols.http.auto',
        'uvicorn.protocols.websockets',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.lifespan',
        'uvicorn.lifespan.on',
        # fastapi + starlette
        'fastapi',
        'fastapi.staticfiles',
        'fastapi.templating',
        'fastapi.responses',
        'fastapi.middleware',
        'fastapi.middleware.cors',
        'starlette',
        'starlette.routing',
        'starlette.responses',
        'starlette.middleware',
        'starlette.middleware.cors',
        'starlette.templating',
        'starlette.staticfiles',
        # templating
        'jinja2',
        'jinja2.ext',
        # http / async
        'multipart',
        'aiohttp',
        'aiofiles',
        # email (stdlib — all submodules used by fetcher.py + sender.py)
        'email',
        'email.mime',
        'email.mime.text',
        'email.mime.multipart',
        'email.mime.base',
        'email.mime.application',
        'email.mime.image',
        'email.mime.audio',
        'email.mime.message',
        'email.mime.nonmultipart',
        'email.header',
        'email.utils',
        'email.encoders',
        'email.message',
        'email.policy',
        'email.contentmanager',
        'email.parser',
        'email.feedparser',
        # smtp
        'smtplib',
        'ssl',
        # imap
        'imapclient',
        # html parsing
        'bs4',
        'bleach',
        # data
        'sqlite3',
        'json',
        'csv',
        'contextlib',
        # dates
        'dateutil',
        'dateutil.parser',
        'dateutil.tz',
        # system
        'logging',
        'asyncio',
        're',
        'os',
        'sys',
        'signal',
        'subprocess',
        'webbrowser',
        # native shell: menu bar + WKWebView window
        'webview',
        'webview.platforms',
        'webview.platforms.cocoa',
        'rumps',
        'objc',
        'AppKit',
        'Foundation',
        'WebKit',
        'CoreFoundation',
        'threading',
        'shutil',
        'pathlib',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='DarkMail',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # No terminal window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='DarkMail',
)

app = BUNDLE(
    coll,
    name='DarkMail.app',
    icon=os.path.join(base_dir, 'assets', 'darkmail.icns'),
    bundle_identifier='com.darkmatter.darkmail',
    info_plist={
        'CFBundleName': 'DarkMail',
        'CFBundleDisplayName': 'DarkMail',
        'CFBundleShortVersionString': version,
        'CFBundleVersion': version,
        'LSMinimumSystemVersion': '10.15',
        'NSHighResolutionCapable': True,
        'LSBackgroundOnly': False,
        'LSUIElement': True,
        'NSAppTransportSecurity': {'NSAllowsLocalNetworking': True},
        'CFBundleDocumentTypes': [],
        'NSHumanReadableCopyright': 'Dark Matter Technologies',
    },
)
