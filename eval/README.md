# Clip quality evaluation

Luna includes two evaluation workflows under `python -m luna.eval_clips`: an automated recall benchmark against curated viral-moment timestamps, and a manual human grading harness.

## 1. Automated recall benchmark (`v3.2.0+`)

Measure how well Local mode (`zero_api=True`) and Gemini mode find curated ground-truth moments without downloading full videos or rendering MP4s:

- **`eval/recall.json`:** 4 curated benchmark videos (41 moments across education, comedy podcast, and gaming).
- **`eval/recall_long.json`:** Multi-hour gaming VOD benchmark (14 sampled moments). It is marked `"stream": true`, so its chat replay is downloaded once (a few minutes) and scored too. Add `--no-signals` to measure without it.
- **`eval/baselines/`:** Recorded baseline and comparison reports (`v3.1.2.md`, `v3.1.2.json`, `fix_recall_final.md`).

Run recall locally or against Gemini:

```bash
python -m luna.eval_clips recall --truth eval/recall.json --mode local
python -m luna.eval_clips recall --truth eval/recall.json --mode gemini --pin-model --llm-cache record
```

Key flags:

- `--mode local|gemini` picks Local scoring or LLM highlighting.
- `--llm-cache record|replay|off` caches Gemini responses under `eval/cache/` (gitignored) to avoid burning daily quota on repeated runs.
- `--only <video_id ...>` filters specific videos for fast iteration, and `--out <dir>` writes custom reports instead of the default `eval/runs/` output (`eval/cache/` and `eval/runs/` are ignored by git).

## 2. Manual human grading (`run` / `report`)

A fixed set of videos, rendered and graded by a person, so prompt or model changes can be compared end to end instead of judged on a single clip.

1. Copy `videos.example.json` to `videos.json` and list 10 to 20 videos: podcast, tutorial, vlog, news and non-English speech, with and without YouTube subtitles.
2. Run them with the provider and model you want to measure:

   ```bash
   python -m luna.eval_clips run --videos eval/videos.json --out eval/runs/2026-11-gpt-4o-mini
   ```

   This calls the configured providers and downloads every video, so it costs API quota. `runs/` is ignored by git because it holds the clips.
3. Watch each clip and fill `grades.csv` with `y` or `n`:

   | Column | Question |
   | --- | --- |
   | `complete_thought` | Does it start and end on a complete thought, without cutting mid-sentence? |
   | `stands_alone` | Does it make sense without the rest of the video? |
   | `caption_true` | Is the caption true to what was said? |
   | `would_post` | Would you post it? |

4. Summarize, and check against the minimum:

   ```bash
   python -m luna.eval_clips report eval/runs/2026-11-gpt-4o-mini --minimum eval/minimum.json
   ```

`report` prints the pass rate per question and the mean model score for clips graded `would_post=y` and `n`. If those two means are close, the score does not tell users which clip is better, and the UI should stop calling it a virality score.

`minimum.json` is a starting proposal, not a measured bar. Set it from the first graded run. Keep `grades.csv` from each run you want to compare against, since the clips themselves are not committed.
