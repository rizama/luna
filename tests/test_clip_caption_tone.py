import unittest

from luna.clipper.highlights import GLOBAL_RANK_PROMPT, clip_language_instruction


class TestClipCaptionTone(unittest.TestCase):
    def test_id_instruction_uses_casual_hook_tone(self):
        text = clip_language_instruction("id")
        self.assertNotIn("plain sentences", text.lower())
        self.assertIn("at most 8 words", text)
        self.assertIn("no hashtags, no emoji", text)
        self.assertIn("conversational", text)
        self.assertIn("casual, natural", text)
        self.assertIn("TikTok/Reels/Shorts", text)
        self.assertIn("Video ini membahas...", text)
        self.assertIn("Pembicara menjelaskan...", text)
        self.assertIn("Berikut adalah momen...", text)
        self.assertIn("Di klip ini ia mengatakan...", text)
        self.assertIn("Hal ini menunjukkan...", text)
        self.assertIn("100% factual", text)

    def test_en_instruction_uses_punchy_hook_tone(self):
        text = clip_language_instruction("en")
        self.assertNotIn("plain sentences", text.lower())
        self.assertIn("at most 8 words", text)
        self.assertIn("no hashtags, no emoji", text)
        self.assertIn("punchy", text)
        self.assertIn("conversational", text)
        self.assertIn("In this clip, the speaker explains...", text)
        self.assertIn("This video discusses...", text)
        self.assertIn("100% factual", text)

    def test_global_rank_prompt_hook_rule_and_format(self):
        self.assertIn("punchy social hooks", GLOBAL_RANK_PROMPT)
        self.assertIn("never stiff news-style summaries", GLOBAL_RANK_PROMPT)
        self.assertIn("100% factual", GLOBAL_RANK_PROMPT)
        formatted = GLOBAL_RANK_PROMPT.format(
            content_type="podcast",
            video_hint="",
            num_clips=3,
            focus_rule="",
            language_instruction=clip_language_instruction("id"),
            candidates_json="[]",
        )
        self.assertIn("Candidates:\n[]", formatted)


if __name__ == "__main__":
    unittest.main()
