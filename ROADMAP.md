# Roadmap

Release status, planned work, and full release history for Luna. See [README.md](README.md) for setup and usage, and [MCP.md](MCP.md) for AI agent integration.

## Current release

Latest version: [v3.3.1](https://github.com/miqdadbadjuber/luna/releases/tag/v3.3.1) (local media downloader, Full Video Studio, and AI Short Clips workspace). See the [release notes](https://github.com/miqdadbadjuber/luna/releases/tag/v3.3.1) for changes.

## Planned

Items below are listed by priority rather than tied to fixed version numbers, so maintenance and community fixes can ship at any time.

### Near term

- **Saved Studio presets.** Save and apply reusable look, subtitle style, and export settings from one local JSON file across Studio projects ([#75](https://github.com/miqdadbadjuber/luna/issues/75)).
- **Long-VOD audio scoring and boundary polish.** Add ranged audio scoring on shortlisted candidates for streams over 2 hours and refine clip start and end boundaries, verified against the `eval/` recall suite.

### Later

- **Full Video Studio captions.** Bring inline subtitle editing and caption styles into Full Video Studio and Video Trimmer workspaces.
- **Local video file import.** Load local recordings from OBS, cameras, or offline podcasts directly into AI Clipper and Full Video Studio without uploading to a platform first.
- **Batch clip export and job queue.** Export multiple clips from one workspace in a single pass and queue multiple URLs without waiting for each job to finish manually.

## Release history

All 17 releases, newest first, linked to their [GitHub release notes](https://github.com/miqdadbadjuber/luna/releases).

| Version | Summary |
|---------|---------|
| [v3.3.1](https://github.com/miqdadbadjuber/luna/releases/tag/v3.3.1) | Shared per-folder RLock for Vault and Studio `meta.json` mutations (#81), inline Workspace and clip title rename, neutral Light Mode text selection, download vs transcript progress label sync, and 4 subtitle style docs alignment (#83). |
| [v3.3.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.3.0) | Optional `LUNA_PROXY` (#70), Kick downloads and VOD clipping (#71), livestream signals and Local Whisper device selection (#80), Video Trimmer in Studio (#77), Docker `WITH_MCP` (#73), job concurrency guards (#69), and ZIP cleanup (#79). |
| [v3.2.1](https://github.com/miqdadbadjuber/luna/releases/tag/v3.2.1) | Preserve `video_lang` across cached fast-mode runs (#63), deterministic `*-orig` subtitle tie-breaking, atomic MCP clip downloads (#65), and Studio temp cleanup (#56). |
| [v3.2.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.2.0) | Highlight recall overhaul: peak-preserving boundaries, soft ranking penalties, adaptive Gemini 40k-100k windows with free-tier pacing and 30-day resume cache, local `<= 2h` audio scoring, MP4 stream verification, and `eval_clips recall`. |
| [v3.1.2](https://github.com/miqdadbadjuber/luna/releases/tag/v3.1.2) | Windowed local Whisper for multi-hour audio, CTranslate2 CUDA detection with CPU fallback (#62), and Windows superscript device-name escaping (#58). |
| [v3.1.1](https://github.com/miqdadbadjuber/luna/releases/tag/v3.1.1) | Cap PyAV below 19 for `faster-whisper` compatibility (#61), relax `yt-dlp-ejs` pin (#60), and add `SECURITY.md` and community templates. |
| [v3.1.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.1.0) | Free & Fast Mode, highlight scoring updates for LLM and Zero-API local modes, unified workflow progress pills, and job stall guards. |
| [v3.0.2](https://github.com/miqdadbadjuber/luna/releases/tag/v3.0.2) | FFmpeg filter path escaping fixes, active livestream rejection guards, and duration-aware clip count validation. |
| [v3.0.1](https://github.com/miqdadbadjuber/luna/releases/tag/v3.0.1) | YouTube login cookie validation, automatic fallback when cookies fail, and clearer cookie status UI. |
| [v3.0.0](https://github.com/miqdadbadjuber/luna/releases/tag/v3.0.0) | Zero-API local highlight engine, Full Light and Dark themes, Side Navigation drawer, 4 subtitle styles, Multi-Ratio batch export, Check Frame preview, Face/Dual/Gaming/Screencast framing, and partial section fetching. |
| [v2.0.3](https://github.com/miqdadbadjuber/luna/releases/tag/v2.0.3) | Prevent overlapping subtitle cues, tighten Studio preview and export sync, and validate `LUNA_PORT` before probing sockets (#55). |
| [v2.0.2](https://github.com/miqdadbadjuber/luna/releases/tag/v2.0.2) | Fix Studio blank video exports, in-app updater stalls, Groq subtitle sync, and YuNet face tracking. |
| [v2.0.1](https://github.com/miqdadbadjuber/luna/releases/tag/v2.0.1) | Align native FPS preservation tests with Full Video Studio exports and refresh the release build. |
| [v2.0.0](https://github.com/miqdadbadjuber/luna/releases/tag/v2.0.0) | Full Video Studio NLE (multi-block cuts, Auto Cut Silence, 2D Speed Curve, reframing, color looks, Smart Audio, multi-layer audio, GPU export), strict Workspace type isolation, and `ROADMAP.md`. |
| [v1.2.0](https://github.com/miqdadbadjuber/luna/releases/tag/v1.2.0) | ElevenLabs Scribe (`scribe_v3`) transcription support, scoped API key validation, settings UI row, and MCP `check_setup` reporting (#46). |
| [v1.1.0](https://github.com/miqdadbadjuber/luna/releases/tag/v1.1.0) | Release-based in-app updater with ETag caching, expandable GitHub release notes, and startup update toast. |
| [v1.0.0](https://github.com/miqdadbadjuber/luna/releases/tag/v1.0.0) | First public release: local downloads for YouTube, Reels, and TikTok, Media Vault workspaces, AI Short Clips, and AI Clipper Studio with Selene subtitles and music export. |
