# Readwise Saver

Save articles from an authorized Telegram account to Readwise Reader on your Linux machine. The worker accepts HTTPS links from configured hosts, records requests in a local SQLite queue and checks whether Reader saved the article. Set up a dedicated browser profile through the Readwise extension.

## Local setup

1. Install Python 3.11 or newer, Node.js 22 or newer and a Chromium build with extension support. Run `npm ci` in this checkout. Set `READWISE_BROWSER` to the browser’s absolute path if it differs from `/usr/bin/chromium`.
2. Obtain the official Readwise Highlighter extension in your browser. Run `python3 worker.py prepare --extension-dir /path/to/installed/extension-version`, pointing to the directory that contains its manifest. Run `python3 worker.py connect` from a desktop session, follow the extension’s sign-in prompt and confirm with `python3 worker.py status`.
3. Edit `~/.local/state/readwise-saver/config.json` (or the corresponding directory under `XDG_STATE_HOME`). Set `bot_username` to your bot's username and `allowed_hosts` to the exact HTTPS hosts you want to permit. Run `python3 worker.py sync-config`.
4. Provide `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` through your local service environment. The ID must be the positive ID of your own private Telegram account. Then run `python3 worker.py serve` with that environment loaded. For systemd, the example unit expects the installed sources and Node dependencies under `~/.local/lib/readwise-saver` and a user-owned `0600` environment file at `~/.config/readwise-saver/telegram.env`. Keep one worker per bot and browser profile.

Keep the environment file, database, extension profile, cookies, queue and article content outside Git. Use only a bot and Reader account you control and articles you may access and save. If a browser operation is interrupted after triggering a save, check Reader before retrying.

GitHub Actions runs Python queue and configuration tests and Node.js URL and content comparison tests. Those tests use fixtures. Browser onboarding and saving through the live extension require a local account.
