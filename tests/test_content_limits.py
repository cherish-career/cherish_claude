"""限制注入量，并保证未展示的内容不会被登记成已读。"""
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image
from pydantic_ai.messages import ModelRequest, UserPromptPart
import images
import mentions
import skills

with patch.dict(os.environ, API_KEY="offline-test"):
    from agent.file_state import ReadFileState
    from agent.tools.file import read_and_register


class LimitsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.state = ReadFileState()

    def test_large_single_line_and_resume(self):
        Path("a").write_text("甲" * 500000, encoding="utf-8")
        page = read_and_register(self.state, "a")
        self.assertLess(len(page), 33000)
        saved = self.state.get("a")
        self.assertFalse(saved["complete"])
        column = len(saved["content"])
        self.assertIn(f"char_offset={column}", page)
        read_and_register(self.state, "a", char_offset=column)
        self.assertEqual(self.state.get("a")["start_char"], column)

    def test_candidates_and_combined_limit(self):
        Path(".gitignore").write_text("*.tmp\n")
        for name in (".env", "a.tmp", "b", "c"):
            Path(name).write_text("z" * 20)
        with patch("mentions.subprocess.run", side_effect=OSError):
            self.assertNotIn("a.tmp", mentions.list_candidate_files())
        with patch.dict(os.environ, CODING_AGENT_MENTION_CHARS="30"):
            result = mentions.build_mention_messages([".env", "b", "c"], self.state)
        self.assertEqual(len(result), 2)
        self.assertIsNone(self.state.get(".env"))
        self.assertIsNone(self.state.get("c"))

    def test_thumbnail_and_duplicate_in_copy(self):
        Image.new("RGB", (200, 80)).save("a.png")
        with patch.dict(os.environ, CODING_AGENT_IMAGE_EDGE="100"):
            img = images.load_image("a.png")
        from io import BytesIO
        with Image.open(BytesIO(img.data)) as im:
            self.assertEqual(im.size, (100, 40))
        msg = ModelRequest([UserPromptPart([img])])
        reduced = images.deduplicate([msg, msg])
        self.assertIsInstance(reduced[0].parts[0].content[0], str)
        self.assertIs(msg.parts[0].content[0], img)
        with patch.dict(os.environ, CODING_AGENT_IMAGE_PIXELS="3"), self.assertRaises(ValueError):
            images.load_image("a.png")

    def test_skill_cache_invalidates(self):
        root = Path("custom/scan")
        root.mkdir(parents=True)
        f = root / "SKILL.md"
        f.write_text("---\nname: scan\ndescription: first\n---\nbody")
        self.assertEqual(skills.discover_skills(user_skills_dir=Path("custom"))[0].description, "first")
        f.write_text("---\nname: scan\ndescription: second\n---\nbody")
        self.assertEqual(skills.discover_skills(user_skills_dir=Path("custom"))[0].description, "second")
