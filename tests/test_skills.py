"""在临时项目里测试技能发现、按需加载和目录边界。"""
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic_ai.exceptions import ModelRetry

import skills


class SkillTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.work = root / "测试项目"
        self.work.mkdir()
        self.user = root / "个人技能"
        self.project = self.work / skills.PROJECT_SKILLS_SUBDIR
        self.enterContext(chdir(self.work))
        self.enterContext(patch.object(skills, "USER_SKILLS_DIR", self.user))

    def write_skill(self, root, name, description="技能摘要", body="完整指令"):
        path = root / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = f"---\nname: {name}\ndescription: {description}\n---\n{body}"
        path.write_text(text, encoding="utf-8")
        return path

    def test_project_overrides_user_and_listing_stays_sorted(self):
        self.assertEqual(skills.format_skill_listing(skills.discover_skills()), "")
        self.write_skill(self.user, "review", "个人说明", "个人规则")
        self.write_skill(self.user, "z-last")
        local = self.write_skill(self.project, "review", "项目说明", "项目规则")
        self.write_skill(self.project, "a-first")
        found = skills.discover_skills(self.work, self.user)
        self.assertEqual([(s.name, s.source) for s in found], [
            ("a-first", "project"), ("review", "project"), ("z-last", "user"),
        ])
        self.assertEqual(found[1].path, local)
        self.assertEqual(found[1].description, "项目说明")
        self.assertIn("项目规则", skills.load_skill("review"))
        self.write_skill(self.project, "review", body="更新后的规则")
        self.assertIn("更新后的规则", skills.load_skill("review"))
        self.write_skill(self.project, "review", description="")
        self.assertIn("个人规则", skills.load_skill("review"))

    def test_header_accepts_bom_comments_colons_and_quotes(self):
        path = self.write_skill(self.project, "inspect")
        path.write_text(
            "---\n# 头部注释\nname: 'inspect'\ndescription: \"审查: \\\"模块\\\"\"\n---\n正文",
            encoding="utf-8-sig",
        )
        self.write_skill(self.user, "notes", "'it''s useful'")
        found = skills.discover_skills()
        self.assertEqual([s.description for s in found], ['审查: "模块"', "it's useful"])
        self.assertNotIn("description:", skills.read_skill("inspect"))

    def test_malformed_or_oversized_metadata_is_ignored(self):
        self.write_skill(self.project, "a" * 64, "好" * 1024)
        for name in ("Upper", "a--b", "-start", "end-", "no_words", "b" * 65):
            self.write_skill(self.project, name)
        for index, invalid in enumerate(("", '""', r'"第一行\n第二行"', "<tag>", "a>b", "大" * 1025)):
            self.write_skill(self.project, f"bad-{index}", invalid)
        path = self.write_skill(self.project, "other")
        for text in (
            "name: other\ndescription: 缺少起始标记\n---",
            "---\nname: other\ndescription: 缺少结束标记",
            "---\nname: changed\ndescription: 名字不匹配\n---",
            "---\n" + "# 注释\n" * 100 + "name: other\ndescription: 超长文件头\n---",
        ):
            with self.subTest(header=text[:50]):
                path.write_text(text, encoding="utf-8")
                self.assertEqual([s.name for s in skills.discover_skills()], ["a" * 64])

    def test_discovery_only_lists_metadata_and_loading_only_reads_main_instructions(self):
        path = self.write_skill(self.project, "review", "审核变更", "请查阅 references/db.md")
        nested = self.write_skill(path.parent, "references", "不应被发现")
        (nested.parent / "db.md").write_text("独立参考资料", encoding="utf-8")
        found = skills.discover_skills()
        self.assertEqual([s.name for s in found], ["review"])
        listing = skills.format_skill_listing(found)
        for text in ("review", "审核变更", "load_skill"):
            self.assertIn(text, listing)
        for text in ("references/db.md", "独立参考资料", str(path.parent)):
            self.assertNotIn(text, listing)
        instructions = skills.read_skill("review", self.work, self.user)
        self.assertIn(str(path.parent), instructions)
        self.assertIn("请查阅 references/db.md", instructions)
        self.assertNotIn("审核变更", instructions)
        self.assertNotIn("独立参考资料", instructions)

    def test_invalid_utf8_in_body_is_only_reported_on_load(self):
        path = self.write_skill(self.project, "review", body="")
        with path.open("ab") as file:
            file.write(b"\xff")
        self.assertEqual([s.name for s in skills.discover_skills()], ["review"])
        with self.assertRaises(ModelRetry):
            skills.read_skill("review")

    def test_unknown_name_path_and_blank_body_ask_model_to_retry(self):
        path = self.write_skill(self.user, "blank", body=" \t\n")
        for name in ("missing", "../blank", str(path), "blank"):
            with self.subTest(name=name), self.assertRaises(ModelRetry):
                skills.load_skill(name)

    def test_skill_directory_cannot_redirect_outside_root(self):
        target = self.write_skill(self.work, "outside").parent
        self.project.mkdir(parents=True)
        link = self.project / "outside"
        try:
            if os.name == "nt":
                # 普通 Windows 用户也可创建目录联接，不依赖管理员符号链接权限。
                from _winapi import CreateJunction
                CreateJunction(str(target), str(link))
            else:
                link.symlink_to(target, target_is_directory=True)
        except (ImportError, NotImplementedError, OSError) as exc:
            self.skipTest(f"当前环境不支持目录链接：{exc}")
        self.assertFalse(skills.discover_skills())
        with self.assertRaises(ModelRetry):
            skills.load_skill("outside")
