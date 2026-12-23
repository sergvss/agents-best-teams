# -*- coding: utf-8 -*-
"""Описание релиза на GitHub собирается из раздела CHANGELOG."""
import importlib.util
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load():
    path = os.path.join(ROOT, "scripts", "github_release.py")
    spec = importlib.util.spec_from_file_location("github_release", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHANGELOG = """# История изменений

---

## [1.10.0] — 2026-02-01

Вторая. См. [обновление](docs/update.md#v) и [сайт](https://example.com/a).

---

## [1.1.0] — 2026-01-01

Первая.
"""


class TestReleaseNotes(unittest.TestCase):
    def setUp(self):
        self.release = load()

    def test_notes_hold_only_own_section(self):
        self.assertEqual(self.release.notes(CHANGELOG, "1.1.0"), "Первая.")

    def test_separator_and_next_version_do_not_leak(self):
        notes = self.release.notes(CHANGELOG, "1.10.0")
        self.assertTrue(notes.startswith("Вторая."))
        self.assertNotIn("Первая", notes)
        self.assertFalse(notes.endswith("---"))

    def test_relative_link_points_to_the_file_of_that_version(self):
        notes = self.release.notes(CHANGELOG, "1.10.0")
        self.assertIn("(https://github.com/sergvss/agents-best-teams/blob/v1.10.0/docs/update.md#v)", notes)
        self.assertIn("(https://example.com/a)", notes)

    def test_unknown_version_gives_nothing(self):
        self.assertIsNone(self.release.notes(CHANGELOG, "1.2.0"))

    def test_missing_are_tags_with_section_and_without_release_oldest_first(self):
        tags = ["v1.10.0", "v1.1.0", "v1.6.0", "test"]
        self.assertEqual(self.release.missing(CHANGELOG, tags, []), ["1.1.0", "1.10.0"])
        self.assertEqual(self.release.missing(CHANGELOG, tags, ["v1.1.0"]), ["1.10.0"])

    def test_refusal_names_the_reason(self):
        # Код 0 и общая фраза прятали выпуск, у которого забыли тег или раздел
        self.assertIn("тег", self.release.refusal(CHANGELOG, ["v1.1.0"], "1.10.0"))
        self.assertIn("CHANGELOG", self.release.refusal(CHANGELOG, ["v1.6.0"], "1.6.0"))
        self.assertIsNone(self.release.refusal(CHANGELOG, ["v1.1.0"], "1.1.0"))

    def test_current_version_has_notes(self):
        with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as fh:
            version = fh.read().strip()
        with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as fh:
            self.assertTrue(self.release.notes(fh.read(), version))


if __name__ == "__main__":
    unittest.main()
