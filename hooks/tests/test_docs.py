#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты документации: ссылки, якоря и числа, которые в ней названы.

Почему это лежит рядом с тестами хуков, а не отдельно: сюда смотрит
`unittest discover`, то есть и локальный прогон, и CI. Отдельный шаг в
CI пришлось бы не забыть добавить, а забытая проверка — это ровно то,
против чего написан принцип 09.

Проверяется то, что ломается тихо. Битая ссылка не роняет сборку и не
видна автору, который её и поставил: он-то знает, куда хотел сослаться.
Число, названное в README, устаревает молча и через выпуск начинает
врать — за одну сессию так разошлись счётчик тестов и число ролей.

Запуск:
    python -X utf8 hooks/tests/test_docs.py
"""

import io
import os
import re
import subprocess
import unittest

REPO = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir)
)

# Ссылка на markdown-файл или каталог: то, что можно проверить на диске.
LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
SKIP_DIRS = {".git", "node_modules", ".maintainer"}


def markdown_files():
    for base, dirs, names in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in names:
            if name.endswith(".md"):
                yield os.path.join(base, name)


def read(path):
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def anchor(title):
    """
    Якорь GitHub: нижний регистр, пунктуация выброшена, каждый пробел в дефис.

    Именно каждый, без склейки: из «встала — это» после удаления тире остаются
    два пробела, и GitHub даёт «встала--это». Со склейкой проверка признала бы
    такую ссылку битой и подтолкнула бы «чинить» правильную.
    """
    slug = re.sub(r"[^\w\s-]", "", title.strip().lower(), flags=re.U)
    return slug.replace(" ", "-")


class TestPlanFormatCopies(unittest.TestCase):
    def test_tier3_plan_format_is_the_same_in_both_places(self):
        # Формат плана Tier 3 живёт в двух местах намеренно: роль оркестратора копируется
        # в проект и файлов плагина не видит. Тест не даёт копиям разойтись
        pattern = re.compile(r"```markdown\n## План: <название>.*?```", re.S)
        blocks = [pattern.search(read(os.path.join(REPO, rel))).group(0)
                  for rel in ("checklists/planning-checklist.md", "templates/pm-orchestrator.md")]
        self.assertEqual(blocks[0], blocks[1])


class TestFailClosed(unittest.TestCase):
    """
    Хук, не уложившийся в свой таймаут, пропускает вызов, если у него нет
    "onFailure": "block" (Claude Code с 2.1.295). Проверено пробой 03.12.2026:
    хук, спящий дольше таймаута, без поля пропустил команду, с полем - остановил.
    Защитные хуки до вызова должны отказывать закрыто, подсказчик branch_hint - нет.
    """

    PROTECTIVE = ("guard.py", "review_gate.py", "retry_guard.py")

    def test_protective_pre_hooks_block_on_failure(self):
        import json
        for name in ("hooks.json", "settings.example.json"):
            config = json.loads(read(os.path.join(REPO, "hooks", name)))
            for group in config["hooks"]["PreToolUse"]:
                for hook in group["hooks"]:
                    script = " ".join(hook.get("args", []) + [hook.get("command", "")])
                    if any(p in script for p in self.PROTECTIVE):
                        with self.subTest(config=name, hook=script):
                            self.assertEqual(hook.get("onFailure"), "block")

    def test_guard_checks_commands_injected_by_skills(self):
        # Claude Code 2.1.332: строки !`cmd` в скиллах не проходят PreToolUse.
        # Без этого события rm -rf из стороннего скилла шёл мимо guard.py.
        import json
        for name in ("hooks.json", "settings.example.json"):
            config = json.loads(read(os.path.join(REPO, "hooks", name)))
            groups = config["hooks"].get("PreSkillShellCommand", [])
            guards = [h for g in groups if "Bash" in g.get("matcher", "") for h in g["hooks"]
                      if "guard.py" in " ".join(h.get("args", []) + [h.get("command", "")])]
            with self.subTest(config=name):
                self.assertEqual(len(guards), 1)
                self.assertEqual(guards[0].get("onFailure"), "block")

    def test_env_block_does_not_suggest_printing_secrets(self):
        # Всё, что агент прочитал, уходит модели: совет «cat .env» в тексте запрета
        # обходит то, ради чего запрет стоит
        sys_path = os.path.join(REPO, "hooks")
        import sys
        sys.path.insert(0, sys_path)
        import messages
        for key in ("env.write", "env.shell"):
            for lang in ("ru", "en"):
                with self.subTest(key=key, lang=lang):
                    text = messages.MESSAGES[key][lang]
                    self.assertIsNone(re.search(r"(?i)cat \.env|grep KEY \.env|прочитать \.env можно|"
                                                r"чтение не ограничено|reading \.env is fine|reading is not restricted",
                                                text))


class TestMemoryMatrixCoversReadOnlyRoles(unittest.TestCase):
    """
    Поле memory включает роли Read/Write/Edit в обход tools. Роль, которой tools
    запись не дают, держит без записи только MEMORY_MATRIX хука. Новая роль-
    ревьюер без строки в матрице молча получила бы Edit любого файла.
    """

    def test_every_read_only_role_with_memory_is_in_the_matrix(self):
        import sys
        sys.path.insert(0, os.path.join(REPO, "hooks"))
        import guard
        folder = os.path.join(REPO, "templates")
        for name in sorted(os.listdir(folder)):
            text = read(os.path.join(folder, name)) if name.endswith(".md") else ""
            tools = re.search(r"(?m)^tools:(.*)$", text)
            if not tools or not re.search(r"(?m)^memory:\s*\w", text):
                continue
            listed = {t.strip() for t in tools.group(1).split(",")}
            if not listed & {"Edit", "Write", "MultiEdit"}:
                with self.subTest(role=name):
                    self.assertIn(name[:-3], guard.MEMORY_MATRIX)


class TestReadOnlyCountInOrchestrator(unittest.TestCase):
    def test_number_word_matches_the_map(self):
        # Число словом под картой агентов разошлось с таблицей молча: стояло «Восемь»
        # при девяти читающих ролях (найдено 03.12.2026)
        words = {9: "Девять", 10: "Десять", 11: "Одиннадцать", 12: "Двенадцать", 13: "Тринадцать"}
        text = read(os.path.join(REPO, "templates", "pm-orchestrator.md"))
        table = text.split("## Карта агентов", 1)[1].split("Третья колонка", 1)[0]
        count = table.count("ничем — только читает")
        self.assertIn(count, words, "добавь слово для числа {}".format(count))
        self.assertIn("**{} ролей не владеют ничем и только читают.**".format(words[count]), text)


class TestSkillSize(unittest.TestCase):
    """
    После сжатия контекста Claude Code заново вкладывает скилл, оставляя первые
    5 000 токенов (code.claude.com/docs/en/skills), - хвост пропадает до конца
    сессии молча. У obra/superpowers так одна задача потеряла лимит в пять раундов
    и сделала восемнадцать.

    Тест считает символы: токенизатора Claude в стандартной библиотеке нет.
    Замер 20.12.2026: setup-agent-team - 11 102 символа и 4 430 токенов, около
    2,5 символа на токен кириллицы. 12 000 символов - около 4 800 токенов, с
    запасом под 5 000. Прежний предел в 20 000 символов был в символах вместо
    токенов и пропускал скилл почти в 8 000 токенов.
    """

    LIMIT = 12000

    def test_every_skill_fits_after_compaction(self):
        skills = os.path.join(REPO, "skills")
        for name in sorted(os.listdir(skills)):
            path = os.path.join(skills, name, "SKILL.md")
            if not os.path.isfile(path):
                continue
            # Символы, а не байты: кириллица в UTF-8 занимает два байта
            size = len(read(path))
            with self.subTest(skill=name, chars=size):
                self.assertLess(size, self.LIMIT,
                                "вынеси длинные части в отдельные файлы рядом и читай их по шагу")


class TestLinks(unittest.TestCase):
    def test_local_links_point_at_existing_files(self):
        for path in markdown_files():
            base = os.path.dirname(path)
            for target in LINK.findall(read(path)):
                target = target.split("#")[0].strip()
                if not target or target.startswith(("http://", "https://", "mailto:")):
                    continue
                with self.subTest(doc=os.path.relpath(path, REPO), link=target):
                    self.assertTrue(
                        os.path.exists(os.path.join(base, target)),
                        "ссылка ведёт в никуда",
                    )


class TestReadmeAnchors(unittest.TestCase):
    """
    Якоря навигации в шапке. Ломаются при переименовании раздела, и это
    единственное место, где переименование не оставляет других следов.
    """

    def test_navigation_anchors_resolve(self):
        for name in ("README.md", "README.ru.md"):
            text = read(os.path.join(REPO, name))
            headings = {anchor(t) for t in re.findall(r"^#{2,4}\s+(.+)$", text, re.M)}
            links = set(re.findall(r'href="#([^"]+)"', text))
            links |= set(re.findall(r"\]\(#([^)]+)\)", text))
            for link in sorted(links):
                with self.subTest(readme=name, anchor=link):
                    self.assertIn(link, headings, "нет раздела с таким якорем")


class TestNothingPrivateLeaked(unittest.TestCase):
    """
    Репозиторий публичный, и утечка в нём необратима: коммит остаётся в
    истории и в форках даже после правки. Поэтому проверяется не «нет ли
    сейчас», а «не появилось ли» — на каждом прогоне.

    Проверяются только отслеживаемые файлы: то, что лежит рядом, но не в git,
    в публичный доступ не попадает.
    """

    def setUp(self):
        out = subprocess.run(["git", "ls-files"], cwd=REPO, stdout=subprocess.PIPE,
                             text=True, encoding="utf-8").stdout
        self.tracked = [f for f in out.split("\n") if f.strip()]
        self.assertTrue(self.tracked, "git ls-files ничего не вернул")

    def _lines(self):
        for name in self.tracked:
            path = os.path.join(REPO, name)
            if not os.path.exists(path):
                continue
            try:
                # errors="replace", а не strict: в репозитории есть бинарные
                # файлы (иконка), и падать на них проверка не должна —
                # незапустившаяся проверка хуже отсутствующей.
                with io.open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            if "\x00" in text[:4096]:
                continue   # бинарный файл, искать в нём строки бессмысленно
            for number, line in enumerate(text.splitlines(), 1):
                yield name, number, line

    def test_no_credentials(self):
        secret = re.compile(
            r"(sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}"
            r"|-----BEGIN [A-Z ]*PRIVATE KEY-----)")
        for name, number, line in self._lines():
            with self.subTest(where="{}:{}".format(name, number)):
                self.assertIsNone(secret.search(line), "похоже на ключ или токен")

    def test_no_personal_paths(self):
        # Обобщённые имена из примеров — это документация, а не утечка.
        placeholder = {"user", "you", "username", "youruser", "someone", "name", "me", "dev"}
        home = re.compile(r"(?:C:[\\/]{1,2}Users[\\/]{1,2}|/home/|/Users/)([A-Za-z0-9_.-]+)")
        for name, number, line in self._lines():
            for match in home.finditer(line):
                if match.group(1).lower() in placeholder:
                    continue
                self.fail("личный путь в {}:{} — {}".format(name, number, match.group(0)))


class TestCountsMatchReality(unittest.TestCase):
    """
    Числа, названные в README, против того, что лежит на диске.

    Называть точные числа полезно — они говорят о масштабе. Опасно другое:
    что число названо один раз и живёт своей жизнью. Здесь оно перестаёт
    жить своей жизнью.
    """

    def setUp(self):
        self.actual = {
            "принципы": len([n for n in os.listdir(os.path.join(REPO, "principles"))
                             if n.endswith(".md")]),
            "шаблоны": len([n for n in os.listdir(os.path.join(REPO, "templates"))
                            if n.endswith(".md") and n != "README.md"]),
            "чек-листы": len([n for n in os.listdir(os.path.join(REPO, "checklists"))
                              if n.endswith(".md")]),
        }

    def test_python_occurrence_count_is_current(self):
        # Число вхождений `python` в конфигурации названо словом в трёх местах:
        # человек на macOS и Linux меняет их все, и устаревшее число оставит
        # часть хуков молчать. Каждый новый хук это число меняет.
        words = {12: ("twelve", "двенадцать"), 15: ("fifteen", "пятнадцать"), 16: ("sixteen", "шестнадцать"),
                 18: ("eighteen", "восемнадцать"), 19: ("nineteen", "девятнадцать"),
                 20: ("twenty", "двадцать"), 21: ("twenty-one", "двадцать один"), 22: ("twenty-two", "двадцать два"),
                 23: ("twenty-three", "двадцать три")}
        counts = {read(os.path.join(REPO, "hooks", name)).count('"command": "python"')
                  for name in ("hooks.json", "settings.example.json")}
        self.assertEqual(len(counts), 1, "конфигурации расходятся по числу хуков")
        count = counts.pop()
        self.assertIn(count, words, "добавь слово для числа {}".format(count))
        en, ru = words[count]
        for name, pattern in (("README.md", en + " of them per configuration file"),
                              ("README.ru.md", "их " + ru + " на файл конфигурации"),
                              (os.path.join("hooks", "README.md"), "их " + ru + ", и они")):
            with self.subTest(file=name):
                self.assertIn(pattern, read(os.path.join(REPO, name)))

    def test_install_names_the_number_of_hook_scripts(self):
        # Инструкция ручной установки называет число скриптов-хуков словом: человек сверяет
        # по нему, всё ли скопировал. Каждый новый хук это число меняет
        words = {8: "восемь", 9: "девять", 10: "десять", 11: "одиннадцать"}
        scripts = set(re.findall(r"([a-z_]+\.py)", read(os.path.join(REPO, "hooks", "settings.example.json"))))
        self.assertIn(len(scripts), words, "добавь слово для числа {}".format(len(scripts)))
        self.assertIn("settings.example.json объявляет {} хуков".format(words[len(scripts)]),
                      read(os.path.join(REPO, "docs", "install.md")))

    def test_readme_numbers(self):
        cases = [
            ("README.md", r"(\d+)\s+principles", "принципы"),
            ("README.md", r"(\d+)\s+role templates", "шаблоны"),
            ("README.md", r"(\d+)\s+checklists", "чек-листы"),
            ("README.ru.md", r"(\d+)\s+принцип", "принципы"),
            ("README.ru.md", r"(\d+)\s+шаблонов ролей", "шаблоны"),
            ("README.ru.md", r"(\d+)\s+чек-листов", "чек-листы"),
        ]
        for name, pattern, key in cases:
            text = read(os.path.join(REPO, name))
            found = {int(m) for m in re.findall(pattern, text)}
            with self.subTest(readme=name, what=key):
                self.assertTrue(found, "число не найдено — изменилась формулировка?")
                self.assertEqual(
                    found, {self.actual[key]},
                    "в тексте {}, на диске {}".format(sorted(found), self.actual[key]),
                )

    def test_role_index_lists_every_template(self):
        index = read(os.path.join(REPO, "templates", "README.md"))
        for name in sorted(os.listdir(os.path.join(REPO, "templates"))):
            if not name.endswith(".md") or name == "README.md":
                continue
            with self.subTest(role=name):
                self.assertIn(name, index, "роли нет в индексе templates/README.md")

class TestOnlyRolesGetInstalledAsRoles(unittest.TestCase):
    """
    В templates/ лежат не только роли, и инструкция установки обязана это знать.

    Маска cp -r templates/* клала в .claude/agents/ ещё и external-llm-reviewer -
    паттерн вызова внешней модели без единого инструмента, но с полем name.
    Он регистрировался как роль, которую оркестратору некуда позвать.
    Тест ловит следующий такой файл, а не этот: этот уже исправлен.
    """

    # Файлы каталога, которые ролями не являются. Список закрытый: новый
    # не-роль обязан попасть и сюда, и в инструкцию установки.
    NOT_ROLES = {"README.md", "external-llm-reviewer.md"}

    def templates(self):
        base = os.path.join(REPO, "templates")
        return [n for n in sorted(os.listdir(base)) if n.endswith(".md")]

    def test_every_role_declares_tools(self):
        # Опознавательный признак роли - поле tools. Без него агент получает
        # инструменты по умолчанию, то есть матрица разрешений не действует.
        for name in self.templates():
            if name in self.NOT_ROLES:
                continue
            with self.subTest(template=name):
                text = read(os.path.join(REPO, "templates", name))
                self.assertRegex(text, r"(?m)^tools:",
                                 "шаблон без поля tools - это не роль")

    def test_non_roles_are_excluded_from_the_install_command(self):
        install = read(os.path.join(REPO, "docs", "install.md"))
        for name in self.NOT_ROLES:
            with self.subTest(template=name):
                self.assertIn(name, install,
                              "не-роль обязана быть исключена из установки явно")

    def test_the_list_of_non_roles_is_current(self):
        # Обратная сторона: файл из списка мог стать ролью или исчезнуть,
        # и тогда исключение в инструкции установки лишнее.
        present = set(self.templates())
        for name in self.NOT_ROLES:
            with self.subTest(template=name):
                self.assertIn(name, present, "файла нет - исключение устарело")
                if name == "README.md":
                    continue
                text = read(os.path.join(REPO, "templates", name))
                self.assertNotRegex(text, r"(?m)^tools:",
                                    "у файла появились tools - он стал ролью")


if __name__ == "__main__":
    unittest.main(verbosity=2)
