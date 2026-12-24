"""Livestream signals: chat replay, mediashare/donation detection, and when the pipeline reads them.

No network: chat pages, yt-dlp and OCR results are all faked.
"""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from luna.clipper import chat_replay, pipeline, signals
from luna.clipper.highlights import get_highlights
from luna.clipper.local_scorer import score_segments_locally
from luna.clipper.signals import ChatMessage, StreamEvent, StreamSignals


def _yt_line(offset_ms, renderer, body):
    return json.dumps({
        "replayChatItemAction": {
            "actions": [{"addChatItemAction": {"item": {renderer: body}}}],
            "videoOffsetTimeMsec": str(offset_ms),
        }
    })


def _transcript(n, seconds=5.0, text="kita lanjut main lagi ya"):
    segs = [{"start": i * seconds, "end": i * seconds + seconds - 0.5, "text": f"{text} {i}."} for i in range(n)]
    return {"duration": n * seconds, "segments": segs}


def _busy_chat(duration, spike_at, spike_len=10, base_every=4.0, spike_per_s=6):
    """Quiet chat with one burst of laughing right after ``spike_at``."""
    msgs = []
    t = 0.0
    while t < duration:
        msgs.append(ChatMessage(t=t, text="halo bang", author="viewer"))
        t += base_every
    for s in range(spike_len):
        for k in range(spike_per_s):
            msgs.append(ChatMessage(t=spike_at + s + k / 10.0, text="WKWKWK KEKW", author=f"v{k}"))
    return sorted(msgs, key=lambda m: m.t)


class TestChatParsing(unittest.TestCase):
    def test_youtube_live_chat_lines_become_timed_messages(self):
        lines = [
            _yt_line(12_500, "liveChatTextMessageRenderer", {
                "authorName": {"simpleText": "andi"},
                "message": {"runs": [{"text": "ngakak "}, {"emoji": {"shortcuts": [":face-with-tears-of-joy:"]}}]},
            }),
            _yt_line(30_000, "liveChatPaidMessageRenderer", {
                "authorName": {"simpleText": "budi"},
                "purchaseAmountText": {"simpleText": "IDR 50.000"},
                "message": {"runs": [{"text": "bang baca dong"}]},
            }),
            "not json",
            json.dumps({"something": "else"}),
        ]
        msgs = signals.parse_youtube_live_chat(lines)
        self.assertEqual([(m.t, m.kind) for m in msgs], [(12.5, "msg"), (30.0, "paid")])
        self.assertEqual(msgs[0].text, "ngakak :face-with-tears-of-joy:")
        self.assertEqual(msgs[1].amount, "IDR 50.000")
        events = signals.chat_events(msgs)
        self.assertEqual([(e.kind, e.who, e.amount) for e in events], [("superchat", "budi", "IDR 50.000")])

    def test_donation_bot_announcing_a_mediashare_is_a_mediashare_event(self):
        msgs = [
            ChatMessage(t=100.0, text="Rina mengirim Rp20.000 via Saweria (mediashare): tonton ini bang", author="SaweriaBot"),
            ChatMessage(t=101.0, text="rp 20 rb doang wkwk", author="viewer"),  # viewers, not alerts
            ChatMessage(t=300.0, text="DONATE & MEDIASHARE MATI", author="viewer"),
        ]
        events = signals.chat_events(msgs)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "mediashare")
        self.assertEqual(events[0].who, "")  # the bot is not the donor
        self.assertIn("Rp20.000", events[0].amount)

    def test_kick_history_pages_are_deduplicated_and_timed_from_vod_start(self):
        start = 1_700_000_000.0
        page = {"data": {"messages": [
            {"id": "a", "created_at": "2023-11-14T22:13:30Z", "content": "LUL", "sender": {"username": "x"}, "type": "message"},
            {"id": "b", "created_at": "2023-11-14T22:13:40Z", "content": "", "sender": {"username": "y"},
             "type": "gift", "metadata": json.dumps({"amount": 100})},
        ]}}
        msgs = signals.parse_kick_messages([page, page], start)
        self.assertEqual([round(m.t) for m in msgs], [10, 20])
        self.assertEqual(msgs[1].kind, "paid")
        self.assertEqual(msgs[1].amount, "100 KICKS")

    def test_kick_fetch_samples_history_and_stops_when_every_call_fails(self):
        ok = MagicMock()
        ok.status_code = 200
        ok.json.return_value = {"data": {"messages": [
            {"id": 1, "created_at": "2023-11-14T22:13:30Z", "content": "hi", "sender": {"username": "x"}},
        ]}}
        sess = MagicMock()
        sess.get.return_value = ok
        msgs = chat_replay.fetch_kick_chat("668", 1_700_000_000.0, 60.0, session=sess)
        self.assertEqual(len(msgs), 1)  # same id on every page
        self.assertGreaterEqual(sess.get.call_count, 10)
        url = sess.get.call_args[0][0]
        self.assertEqual(url, "https://kick.com/api/v2/channels/668/messages")
        self.assertIn("start_time", sess.get.call_args[1]["params"])

        bad = MagicMock()
        bad.status_code = 403
        dead = MagicMock()
        dead.get.return_value = bad
        self.assertEqual(chat_replay.fetch_kick_chat("668", 1_700_000_000.0, 7200.0, session=dead), [])
        self.assertLess(dead.get.call_count, 60)

    def test_youtube_live_chat_fetch_reads_the_file_yt_dlp_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fake_ydl(opts, ytdlp_mod=None):
                self.assertEqual(opts["subtitleslangs"], ["live_chat"])
                self.assertTrue(opts["skip_download"])
                ydl = MagicMock()
                ydl.__enter__.return_value = ydl

                def extract(url, download):
                    with open(os.path.join(tmp, "chat_vid123.live_chat.json"), "w", encoding="utf-8") as fh:
                        fh.write(_yt_line(5000, "liveChatTextMessageRenderer", {
                            "authorName": {"simpleText": "a"}, "message": {"runs": [{"text": "wkwk"}]},
                        }) + "\n")
                    return {"id": "vid123"}

                ydl.extract_info.side_effect = extract
                return ydl

            with patch.object(chat_replay, "create_youtube_dl", side_effect=fake_ydl), \
                    patch.object(chat_replay, "_import_ytdlp", return_value=MagicMock()):
                msgs = chat_replay.fetch_youtube_live_chat("https://www.youtube.com/watch?v=vid123", tmp)
            self.assertEqual([(m.t, m.text) for m in msgs], [(5.0, "wkwk")])


class TestSignalDetection(unittest.TestCase):
    def test_chat_spike_is_tagged_on_the_line_before_viewers_react(self):
        chat = _busy_chat(600.0, spike_at=305.0)
        sig = signals.build_stream_signals(duration=600.0, chat_messages=chat)
        self.assertIn("[CHAT x", sig.line_tags(298.0, 302.0))
        self.assertIn("LOL", sig.line_tags(298.0, 302.0))
        self.assertEqual(sig.line_tags(100.0, 104.0), "")

    def test_spoken_donation_cues_in_the_transcript(self):
        segs = [
            {"start": 10.0, "end": 14.0, "text": "oke makasih bang Rizky saweria nya 50 ribu"},
            {"start": 40.0, "end": 44.0, "text": "kita lanjut main"},
            {"start": 80.0, "end": 84.0, "text": "wih ada mediashare nih, coba kita lihat"},
        ]
        events = signals.transcript_events(segs)
        self.assertEqual([(e.start, e.kind) for e in events], [(10.0, "donation"), (80.0, "mediashare")])

    def test_overlay_text_classifier(self):
        ev = signals.classify_overlay_text(["Budi baru saja memberikan Rp50.000", "MEDIASHARE via Saweria", "bang reaksi video ini dong"])
        self.assertEqual((ev.kind, ev.who, ev.amount, ev.text), ("mediashare", "Budi", "Rp50.000", "bang reaksi video ini dong"))
        self.assertIsNone(signals.classify_overlay_text(["GG WP", "Round 3", "Score 12-4"]))

    def test_overlay_alert_with_amount_dari_name_is_a_donation(self):
        # Real alert text from a stream overlay: no platform name, just "<amount> dari <name>".
        ev = signals.classify_overlay_text(["Banyakin kebaikan di dunia ya guys", "IDR 30.000 dari DanzAuliaSiJawa"])
        self.assertEqual(
            (ev.kind, ev.who, ev.amount, ev.text),
            ("donation", "DanzAuliaSiJawa", "IDR 30.000", "Banyakin kebaikan di dunia ya guys"),
        )
        self.assertIsNone(signals.classify_overlay_text(["Rank 1,688,055", "Kills 12 from 20 rounds"]))

    def test_long_ocr_alert_becomes_mediashare(self):
        step = 9.5
        short = StreamEvent(start=100.0, end=100.0 + step * 1.5, kind="donation", source="ocr")
        long_ = StreamEvent(start=300.0, end=300.0 + step * 2.5, kind="donation", source="ocr")
        chat = StreamEvent(start=500.0, end=530.0, kind="donation", source="chat")
        out = signals.label_long_alerts([short, long_, chat], step)
        self.assertEqual([e.kind for e in out], ["donation", "mediashare", "donation"])

    def test_missing_ocr_engine_logs_a_hint_instead_of_failing(self):
        with patch.object(signals, "ocr_available", return_value=False), \
                patch("builtins.print") as fake_print:
            sig = signals.build_stream_signals(duration=60.0, video_path="/nope.mp4", use_ocr=True)
        self.assertNotIn("ocr", sig.sources)
        self.assertTrue(any("RapidOCR is not installed" in str(c) for c in fake_print.call_args_list))

    def test_ocr_is_skipped_quietly_without_a_video(self):
        self.assertEqual(signals.ocr_overlay_events(None, 100.0), [])

    def test_events_from_several_sources_merge_into_one(self):
        sig = StreamSignals(duration=200.0, events=signals._merge_events([
            StreamEvent(start=50.0, end=80.0, kind="mediashare", source="ocr", who="Budi", text="lihat ini"),
            StreamEvent(start=52.0, end=64.0, kind="donation", source="chat", amount="Rp10.000"),
        ]))
        self.assertEqual(len(sig.events), 1)
        self.assertEqual(sig.events[0].source, "ocr+chat")
        self.assertEqual(sig.events[0].amount, "Rp10.000")
        self.assertIn("[MEDIASHARE Rp10.000 from Budi: \"lihat ini\"]", sig.line_tags(55.0, 58.0))


class TestHighlightsUseSignals(unittest.TestCase):
    def _signals(self):
        return StreamSignals(
            duration=400.0,
            events=[StreamEvent(start=100.0, end=130.0, kind="mediashare", source="ocr", who="Budi", text="bang lihat")],
        )

    def test_llm_sees_signal_rule_and_tags_and_clip_is_pulled_back_to_the_mediashare(self):
        seen = {}

        def llm(prompt):
            seen["prompt"] = prompt
            # The model picks the reaction (segment 22 = 110s) and misses the setup.
            return json.dumps({"clips": [{"first": 22, "last": 30, "score": 80, "title": "T", "caption": "C"}]})

        out = get_highlights(_transcript(80), llm_fn=llm, signals=self._signals())
        self.assertIn("LIVESTREAM SIGNALS", seen["prompt"])
        self.assertIn('20 [01:40.0] [MEDIASHARE from Budi: "bang lihat"]', seen["prompt"])
        h = out["highlights"][0]
        self.assertLess(h["start_time"], 100.0)
        self.assertGreaterEqual(h["start_time"], 100.0 - signals.MEDIASHARE_LEAD_IN_S - 5.0)
        self.assertIn("Mediashare", h["signal_tags"])

    def test_without_signals_prompt_is_unchanged(self):
        seen = {}

        def llm(prompt):
            seen["prompt"] = prompt
            return json.dumps({"clips": []})

        get_highlights(_transcript(20), llm_fn=llm, signals=StreamSignals(duration=100.0))
        self.assertNotIn("LIVESTREAM SIGNALS", seen["prompt"])

    def test_zero_api_ranks_the_mediashare_reaction_first(self):
        t = _transcript(120)
        sig = StreamSignals(
            duration=600.0,
            events=[StreamEvent(start=400.0, end=430.0, kind="mediashare", source="chat")],
        )
        picks = score_segments_locally(t["segments"], duration=600.0, num_clips=1, signals=sig)
        self.assertTrue(picks)
        top = picks[0]
        self.assertLessEqual(top["start_time"], 405.0)
        self.assertGreater(top["end_time"], 400.0)
        self.assertIn("Mediashare", top["signal_tags"])


KICK_URL = "https://kick.com/xqc/videos/01a0251f-ef48-702d-9289-d66922da0e84"
YT_URL = "https://www.youtube.com/watch?v=abcdefghijk"


class TestKickChatCache(unittest.TestCase):
    def test_kick_chat_is_cached_between_jobs(self):
        info = {"channel_id": "668", "timestamp": 1_700_000_000, "duration": 60}
        msgs = [ChatMessage(t=1.0, text="LUL", author="a"), ChatMessage(t=2.0, text="", author="b", kind="paid", amount="5 KICKS")]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(chat_replay, "fetch_kick_chat", return_value=msgs) as first:
                self.assertEqual(chat_replay.ChatFetch(KICK_URL, info, True, tmp).result(), msgs)
            first.assert_called_once()
            with patch.object(chat_replay, "fetch_kick_chat") as second:
                self.assertEqual(chat_replay.ChatFetch(KICK_URL, info, True, tmp).result(), msgs)
            second.assert_not_called()

    def test_waiting_for_chat_stops_on_timeout_and_cancel(self):
        release, cancel = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        with patch.object(chat_replay, "fetch_youtube_live_chat", side_effect=lambda *a, **k: release.wait(20) and []):
            fetch = chat_replay.ChatFetch(YT_URL, {"id": "abcdefghijk"}, False, "unused", cancel)
            started = time.monotonic()
            self.assertEqual(fetch.result(timeout=0.3), [])
            cancel.set()
            self.assertEqual(fetch.result(timeout=20), [])
            self.assertLess(time.monotonic() - started, 5)

    def test_timeout_signals_background_fetch_to_stop(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        seen = {}

        def slow_fetch(_url, _out_dir, video_id=None, cancel_event=None):
            seen["cancel_event"] = cancel_event
            started.set()
            release.wait(20)
            return []

        with patch.object(chat_replay, "fetch_youtube_live_chat", side_effect=slow_fetch):
            fetch = chat_replay.ChatFetch(YT_URL, {"id": "abcdefghijk"}, False, "unused")
            self.assertTrue(started.wait(2.0))
            self.assertEqual(fetch.result(timeout=0.1), [])
        self.assertIsNotNone(seen.get("cancel_event"))
        self.assertTrue(seen["cancel_event"].is_set())


class TestPipelineReadsSignalsOnlyForStreams(unittest.TestCase):
    def _run(self, *, live_status="was_live", duration=1000, zero_api=True, env=None, fast_mode=True):
        segments = [{"start": i * 5.0, "end": i * 5.0 + 4.5, "text": f"makasih donasi 50 ribu {i}."} for i in range(200)]
        meta = {"id": "abcdefghijk", "duration": duration, "live_status": live_status}
        chat = [ChatMessage(t=400.0, text="Rp50.000 via Saweria", author="SaweriaBot")]
        stages = []
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "source.mp4")
            with open(media, "wb") as fh:
                fh.write(b"x")
            mocks = {
                "shared_video_cache_dir": MagicMock(return_value=os.path.join(tmp, "_cache")),
                "probe_youtube_metadata": MagicMock(return_value=meta),
                "get_last_download_info": MagicMock(return_value=meta),
                "fetch_native_transcript_only": MagicMock(return_value={"segments": segments, "duration": 1000.0}),
                "transcribe_local": MagicMock(return_value={"segments": segments, "duration": 1000.0}),
                "download_audio_only": MagicMock(return_value=None),
                "download_clip_sections": MagicMock(side_effect=RuntimeError("no sections")),
                "download_youtube_local": MagicMock(return_value=media),
                "get_highlights": MagicMock(return_value={"highlights": [
                    {"start_time": 390.0, "end_time": 430.0, "score": 80, "title": "T", "caption": "C"}]}),
                "crop_highlights_local": MagicMock(side_effect=lambda s, top, **kw: [{**h, "clip_url": "/x.mp4"} for h in top]),
            }
            with patch.multiple(pipeline, **mocks), patch.dict(os.environ, env or {}), \
                    patch.object(chat_replay, "fetch_youtube_live_chat", return_value=chat) as fetch:
                pipeline.generate_shorts(YT_URL, num_clips=1, fast_mode=fast_mode, zero_api=zero_api,
                                         out_dir=os.path.join(tmp, "job"), on_status=stages.append)
        return mocks, stages, fetch

    def test_a_finished_stream_passes_signals_to_the_ranker(self):
        for fast_mode in (True, False):
            mocks, stages, fetch = self._run(fast_mode=fast_mode)
            fetch.assert_called_once()
            self.assertIn("reading_stream_signals", stages)
            self.assertIn("chat", mocks["get_highlights"].call_args.kwargs["signals"].sources)

    def test_a_regular_upload_is_untouched(self):
        for live_status in ("not_live", ""):
            mocks, stages, fetch = self._run(live_status=live_status)
            fetch.assert_not_called()
            self.assertNotIn("reading_stream_signals", stages)
            self.assertNotIn("signals", mocks["get_highlights"].call_args.kwargs)

    def test_signals_can_be_turned_off(self):
        mocks, stages, fetch = self._run(env={"LUNA_STREAM_SIGNALS": "off"})
        fetch.assert_not_called()
        self.assertNotIn("reading_stream_signals", stages)

    def test_streams_follow_the_same_audio_guard_as_uploads(self):
        for live_status in ("was_live", "not_live"):
            short, _, _ = self._run(live_status=live_status, duration=7200)
            self.assertTrue(short["download_audio_only"].call_args.kwargs["low_bitrate"])
            long_vod, _, _ = self._run(live_status=live_status, duration=7201)
            long_vod["download_audio_only"].assert_not_called()
            llm, _, _ = self._run(live_status=live_status, zero_api=False)
            llm["download_audio_only"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
