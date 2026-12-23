#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты пакета для Codex: codex/agents-best-teams/ и .agents/plugins/marketplace.json.

Пакет лежит в репозитории сгенерированным, чтобы Codex ставил его прямо из
GitHub. Сгенерированная копия устаревает молча: правка скилла в skills/ не
меняет пакет, пока сборщик не запущен. Тест ловит именно это - пакет на
диске обязан совпадать с тем, что сборщик даёт сейчас.

Запуск:
    python -X utf8 hooks/tests/test_codex_package.py
Пересборка:
    python -X utf8 scripts/build_codex_plugin.py
"""

import importlib.util
import io
import json
import os
import re
import unittest

REPO = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir)
)
BUILDER = os.path.join(REPO, "scripts", "build_codex_plugin.py")
PACKAGE = os.path.join(REPO, "codex", "agents-best-teams")
MARKETPLACE = os.path.join(REPO, ".agents", "plugins", "marketplace.json")

# Процессные скиллы, которые не зависят от механики Claude Code. Список закрытый:
# новый скилл в пакете - осознанное решение, а не побочный эффект сборки
EXPECTED_SKILLS = {
    "clarify-task", "test-first", "debug-root-cause", "start-branch", "finish-branch",
    "implementation-path", "planning-checklist", "context-checklist", "tool-checklist",
}

# То, что в Codex не сработает или означает другое
CLAUDE_ONLY = [
    r"\$\{CLAUDE_PLUGIN_ROOT\}",
    r"Если методология установлена",
    r"EnterWorktree",
    r"isolation: \"worktree\"",
    r"review_gate\.py",
    r"\.claude/",
    r"Grep вместо",
    r"хук откроет окно",
]


def load_builder():
    spec = importlib.util.spec_from_file_location("build_codex_plugin", BUILDER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(path):
    # Перевод строк не сравнивается: git с autocrlf отдаёт на Windows CRLF
    with io.open(path, encoding="utf-8", newline="") as fh:
        return fh.read().replace("\r\n", "\n")


def package_files():
    found = set()
    for base, _dirs, names in os.walk(PACKAGE):
        for name in names:
            found.add(os.path.relpath(os.path.join(base, name), REPO).replace(os.sep, "/"))
    return found


def frontmatter(text):
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not match:
        return {}
    return dict(line.split(":", 1) for line in match.group(1).splitlines() if ":" in line)


class TestPackageIsCurrent(unittest.TestCase):
    def setUp(self):
        self.built = load_builder().build()

    def test_build_is_deterministic(self):
        self.assertEqual(self.built, load_builder().build())

    def test_every_built_file_is_on_disk_and_equal(self):
        for rel, content in sorted(self.built.items()):
            with self.subTest(file=rel):
                path = os.path.join(REPO, rel)
                self.assertTrue(os.path.isfile(path), "нет в пакете - запусти сборщик")
                self.assertEqual(read(path), content, "пакет устарел - запусти сборщик")

    def test_package_has_no_stale_files(self):
        stale = package_files() - set(self.built)
        self.assertEqual(stale, set(), "лишние файлы в пакете - запусти сборщик")


class TestPackageContent(unittest.TestCase):
    def test_skills_are_exactly_the_process_layer(self):
        skills = {n for n in os.listdir(os.path.join(PACKAGE, "skills"))
                  if os.path.isfile(os.path.join(PACKAGE, "skills", n, "SKILL.md"))}
        self.assertEqual(skills, EXPECTED_SKILLS)

    def test_every_skill_has_name_and_description(self):
        for name in sorted(EXPECTED_SKILLS):
            with self.subTest(skill=name):
                meta = frontmatter(read(os.path.join(PACKAGE, "skills", name, "SKILL.md")))
                self.assertEqual(meta.get("name", "").strip(), name)
                self.assertTrue(meta.get("description", "").strip(), "Codex выбирает скилл по description")

    def test_nothing_claude_only_is_left(self):
        for rel in sorted(package_files()):
            text = read(os.path.join(REPO, rel))
            for pattern in CLAUDE_ONLY:
                with self.subTest(file=rel, pattern=pattern):
                    self.assertIsNone(re.search(pattern, text))

    def test_relative_paths_resolve(self):
        # Чек-лист рядом со скиллом и ссылки между чек-листами разных скиллов:
        # битый путь модель не найдёт и молча пойдёт без полного текста
        ref = re.compile(r"(?:\]\(|`)((?:\.\./)*(?:references/|[\w-]+/references/)[\w.-]+\.md)")
        for rel in sorted(package_files()):
            if not rel.endswith(".md"):
                continue
            base = os.path.dirname(os.path.join(REPO, rel))
            for target in ref.findall(read(os.path.join(REPO, rel))):
                with self.subTest(file=rel, target=target):
                    self.assertTrue(os.path.isfile(os.path.join(base, target)), "путь ведёт в никуда")


class TestManifests(unittest.TestCase):
    def test_plugin_manifest(self):
        manifest = json.loads(read(os.path.join(PACKAGE, ".codex-plugin", "plugin.json")))
        self.assertEqual(manifest["name"], "agents-best-teams")
        self.assertEqual(manifest["version"], read(os.path.join(REPO, "VERSION")).strip())
        self.assertTrue(manifest["description"])
        self.assertTrue(os.path.isdir(os.path.join(PACKAGE, manifest["skills"])))
        for field in ("displayName", "shortDescription", "longDescription", "category"):
            with self.subTest(field=field):
                self.assertTrue(manifest["interface"].get(field))

    def test_start_hook_names_every_skill(self):
        # Codex с 0.176 показывает модели только имена скиллов: без подсказки они не
        # открывались ни разу - 0 из 5 живых прогонов 23.12.2026
        builder = load_builder()
        files = builder.build()
        hooks = json.loads(files[builder.PACKAGE_REL + "/hooks/hooks.json"])["hooks"]
        self.assertEqual(list(hooks), ["SessionStart"])
        handler = hooks["SessionStart"][0]["hooks"][0]
        for key in ("command", "commandWindows"):
            self.assertIn("process.md", handler[key])
            # В Windows хук выполняет PowerShell: %PLUGIN_ROOT% там не раскрывается, и хук падал.
            # ${PLUGIN_ROOT} Codex подставляет сам (проверено на 0.179.0)
            self.assertIn("${PLUGIN_ROOT}", handler[key])
        hint = files[builder.PACKAGE_REL + "/hooks/process.md"]
        for skill in builder.SKILLS:
            self.assertIn("`{}`".format(skill), hint)
        # type в консоли Windows портит всё, кроме ASCII
        hint.encode("ascii")

    def test_marketplace_points_at_the_package(self):
        market = json.loads(read(MARKETPLACE))
        self.assertTrue(market["name"])
        (entry,) = market["plugins"]
        self.assertEqual(entry["name"], "agents-best-teams")
        self.assertEqual(entry["source"]["source"], "local")
        # Путь в каталоге - от корня репозитория, а не от каталога .agents/plugins/
        target = os.path.normpath(os.path.join(REPO, entry["source"]["path"]))
        self.assertEqual(target, os.path.normpath(PACKAGE))


if __name__ == "__main__":
    unittest.main(verbosity=2)
