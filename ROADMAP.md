# Roadmap

How Luna grows from a local media downloader into a complete local-first clipping and editing workspace. New to Luna? Read [README.md](README.md) first for setup and usage.

## Where we are

The latest release is [v3.3.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.3.0). Luna now includes local video/audio downloading (YouTube, Kick, Instagram, and TikTok), Kick VOD clipping, an optional `LUNA_PROXY` setting, livestream signals (chat replay spikes, donation cues, and optional RapidOCR overlay reading), shared audio/video/chat cache reuse, Full Video Studio (including Video Trimmer workspaces), AI Clipper Studio, Local Whisper speech-sample language detection and device selection, optional Docker `WITH_MCP` builds, job concurrency and ZIP archive cleanup fixes, Light and Dark themes, and MCP server integration. See the [release notes](https://github.com/miqdadbadjuber/luna/releases/tag/v3.3.0) for the latest changes.

## What's next

> **Note:** This roadmap is tentative. Features, priorities, and version numbers may change at any time.

| Version | Item | What it means |
|---------|------|---------------|
| v3.x | Saved Studio presets | Save and apply reusable look and export settings presets across Studio projects. |

## Release history

Every version below links to its notes on [GitHub](https://github.com/miqdadbadjuber/luna/releases).

| Version | What shipped |
|---------|--------------|
| [v1.0.0](https://github.com/miqdadbadjuber/luna/releases/tag/v1.0.0) | First public release: local downloads for YouTube, Reels, and TikTok, Media Vault workspaces, AI Short Clips, and AI Clipper Studio with Selene subtitles and background music export. |
| [v1.1.0](https://github.com/miqdadbadjuber/luna/releases/tag/v1.1.0) | Release-based in-app updater with ETag caching, expandable release notes, and startup toast notifications. |
| [v1.2.0](https://github.com/miqdadbadjuber/luna/releases/tag/v1.2.0) | ElevenLabs Scribe (`scribe_v3`) transcription support, word-to-segment grouping, scoped key validation, and MCP reporting. |
| [v2.0.0](https://github.com/miqdadbadjuber/luna/releases/tag/v2.0.0) | Full Video Studio (multi-block timeline cuts, Auto Cut Silence, 2D Speed Curve, reframing, color looks, Smart Audio, multi-layer audio, lossless/GPU exports), strict Workspace type isolation, and updated in-app Guide. |
| [v2.0.1](https://github.com/miqdadbadjuber/luna/releases/tag/v2.0.1) – [v2.0.3](https://github.com/miqdadbadjuber/luna/releases/tag/v2.0.3) | Studio filmstrip/preview stability, in-app updater hardening, real-time task/download tracking, and non-overlapping subtitle cue sync. |
| [v3.0.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.0.0) | Zero-API local highlight engine, Full Light & Dark themes, Side Navigation drawer, 6 subtitle styles, Multi-Ratio batch export, Check Frame preview, Face/Dual/Gaming/Screencast framing, and partial section fetching. |
| [v3.0.1](https://github.com/miqdadbadjuber/luna/releases/tag/v3.0.1) – [v3.0.2](https://github.com/miqdadbadjuber/luna/releases/tag/v3.0.2) | Cookie fallback and validation checks, FFmpeg filter path escaping fixes, active livestream guards, and duration-aware clip count validation. |
| [v3.1.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.1.0) – [v3.1.2](https://github.com/miqdadbadjuber/luna/releases/tag/v3.1.2) | Free & Fast Mode, windowed local Whisper for multi-hour audio, CTranslate2 CUDA detection + CPU fallback, and Windows superscript device-name sanitization. |
| [v3.2.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.2.0) | Highlight recall overhaul: peak-preserving boundaries, soft ranking penalties, adaptive Gemini 40k–100k windows with free-tier pacing & 30-day resume cache, Local `<= 2h` audio scoring, video-stream MP4 validation, audio 403 retry fallback, and `eval_clips recall` benchmark harness. |
| [v3.2.1](https://github.com/miqdadbadjuber/luna/releases/tag/v3.2.1) | Preserved `video_lang` across cached fast-mode runs (#63), deterministic `*-orig` subtitle tie-breaking, atomic MCP downloads (#65), and Studio export/filmstrip temp cleanup (#56). |
| [v3.3.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.3.0) | Optional `LUNA_PROXY` support with `socks5h://` DNS handling (#70), Kick downloads and VOD clipping with shared cache reuse (#71), livestream signals with bounded background chat fetching (#80), Video Trimmer in Full Video Studio (#77), Docker `WITH_MCP` build arg (#73), Local Whisper language detection and device selector (#80), job retry/status concurrency guards (#69), and download ZIP cleanup and deduplication fixes (#79). |
