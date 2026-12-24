# Security Policy

Luna is a local-first web application designed to run on your own machine (`127.0.0.1`). Because any local application runs with your user account's permissions, this document explains what protections are built in, what network connections Luna makes, and how to run it with stricter isolation if you prefer.

## Built-in Protections

Luna includes the following controls, covered by automated tests in [`tests/test_security.py`](tests/test_security.py):

- **Localhost-only by default:** Luna binds to `127.0.0.1` in native launches (`luna/start.py`, `luna/__main__.py`) and publishes only `127.0.0.1:8000` in `compose.yaml`.
- **DNS rebinding protection:** `TrustedHostMiddleware` in `luna/app.py` rejects requests whose `Host` header is not `localhost`, `127.0.0.1`, `[::1]`, or an entry you explicitly add to `LUNA_ALLOWED_HOSTS`.
- **Cross-origin CSRF protection:** State-changing requests (`POST`, `PUT`, `PATCH`, `DELETE`) with a foreign `Origin` or `Sec-Fetch-Site: cross-site` header are rejected with HTTP 403.
- **URL and redirect SSRF filtering:** Download and metadata routes only accept supported platforms (YouTube, Kick, Instagram, TikTok) and reject private, loopback, and link-local IP addresses, including across HTTP redirects.
- **Secret handling:** API keys stored in `.env` are masked (`_mask_key`) and never returned in plaintext by `/api/settings`. Passwords in `LUNA_PROXY` are likewise masked (`mask_proxy_url`) and never returned in plaintext. Saved OpenAI-compatible keys are only sent to the saved `OPENAI_BASE_URL`, preventing accidental redirection to another host. `.env` writes reject newline injection.
- **Path and archive safety:** File serving, Workspace downloads, Studio exports/cache, and folder actions validate paths against the configured storage or output directories. The in-app updater (`luna/updater.py`) validates release tags, blocks Zip Slip path traversal and symlinks inside update archives, and preserves `.env`, `cookies.txt`, `.venv`, and user media.
- **Subprocess safety:** Luna does not use `shell=True`, `eval()`, `exec()`, or `pickle` on user input; external tools (`ffmpeg`, `ffprobe`, `git`) are invoked with argument lists.
- **Non-root Docker container:** The `Dockerfile` runs Luna as an unprivileged `luna` user (UID 1000).

## Privacy and Outbound Network Connections

Luna collects **zero telemetry, analytics, or crash reports** and does not phone home to any developer server. Outbound requests occur only for these purposes:

1. **Media downloads & captions:** Requests to the video platform URLs you paste (YouTube, Kick, Instagram, TikTok) via `yt-dlp`, `youtube-transcript-api`, and `requests`, chat replays of finished YouTube and Kick livestreams for AI clips (off with `LUNA_STREAM_SIGNALS=off`), plus an optional fallback to `tikwm.com` only if `yt-dlp` fails to download a TikTok link. Even in Local (No API Key) mode, an internet connection is required to fetch videos, metadata, and captions from these platforms. If you set `LUNA_PROXY`, these requests go through that proxy; the other connections in this list do not.
2. **Optional AI providers:** Requests to Gemini, Groq, ElevenLabs, or your configured OpenAI-compatible `base_url` **only** if you enter an API key and select a cloud provider. Free & Fast Mode and Zero-API clipping run without any cloud AI keys.
3. **Optional update checks:** Calls to `api.github.com` / `github.com` for `miqdadbadjuber/luna` when checking or applying updates.
4. **Installation dependencies:** The quick installers download `uv` from `astral.sh`, Python packages from PyPI, the Deno JS runtime (`deno`) required by `yt-dlp` for YouTube extraction, and a private FFmpeg binary via `static-ffmpeg` if FFmpeg is not already installed.
5. **Browser UI assets:** The local web interface (`luna/templates/index.html`, `luna/templates/studio.html`) loads Tailwind CSS, Google Fonts, Lucide icons, and the Sutro video player style from public CDNs (`cdn.tailwindcss.com`, `fonts.googleapis.com`, `unpkg.com`, `cdn.jsdelivr.net`).

## API Keys and Cookies

- Both API keys and `cookies.txt` are **completely optional**. Video downloads, trimming, Full Video Studio, and Zero-API / Free & Fast AI Clipping work without them.
- If you choose to configure them, they are stored locally in `.env` and `cookies.txt` in the Luna directory. Both files are listed in `.gitignore` so they are never committed by accident.
- Never share `.env` or `cookies.txt`.

## Running with Stricter Isolation

If you prefer not to pipe a remote install script directly into your shell:

- **Inspect first:** Download `install.ps1` or `install.sh`, read it locally, and run it manually, or follow the **Manual install** steps in [README.md](README.md#manual-install).
- **Pin to a release tag:** Clone a specific tagged release (`git clone --branch vX.Y.Z https://github.com/miqdadbadjuber/luna.git`) instead of tracking `main`.
- **Run in Docker:** Use `docker compose up -d --build` (see [README.md](README.md#docker)) so Luna only has access to its mounted project folders rather than your host filesystem.

## Authentication and Exposure Warning

Luna has **no built-in user authentication**. Any process or browser session that can reach Luna's API can change settings, choose a storage folder, or manage Workspace files.

- Keep Luna bound to `127.0.0.1` for personal use.
- Do not expose Luna directly to a LAN or the public internet. If you self-host it remotely, place an authenticating reverse proxy (such as Caddy, Nginx, or Authelia/Cloudflare Access) in front of it and list only that proxy hostname in `LUNA_ALLOWED_HOSTS`.

## Reporting a Vulnerability

If you find a security issue, please report it privately through GitHub's **Security > Advisories > Report a vulnerability** page on this repository (or contact `@miqdadbadjuber` via GitHub before opening a public issue).

Please include:
- Affected file(s) or endpoint(s)
- Steps to reproduce or a minimal proof of concept
- Potential impact

Valid reports will be acknowledged and prioritized for a patch release.
