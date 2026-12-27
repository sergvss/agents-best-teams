#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты SessionStart-хука, предлагающего развернуть команду.

Главное, что здесь проверяется, — молчание. Подсказка, повторяющаяся каждую
сессию, тратит контекст и приучает себя игнорировать, поэтому «не сработал»
здесь такой же полноценный результат, как «сработал».

Запуск:
    python -X utf8 hooks/tests/test_session_start.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "session_start.py")

# Язык закреплён явно и заодно снимает вопрос о выборе языка: с заданным
# ABT_LANG хук про язык не спрашивает, и тесты проверяют именно подсказку
# про сборку команды. Отдельный тест ниже снимает переменную намеренно.
os.environ.setdefault("ABT_LANG", "en")

ROLE = """---
name: {name}
description: роль
tools: Read, Edit
---

# Роль
"""


def run_hook(cwd, source="startup", extra_env=None):
    """Возвращает текст подсказки или None, если хук промолчал."""
    payload = {"hook_event_name": "SessionStart", "source": source, "cwd": cwd}
    # Внутри сессии Claude Code её CLAUDE_PROJECT_DIR указал бы хуку этот
    # репозиторий вместо временного каталога теста. Переменные Orca - тоже:
    # тесты, запущенные из сессии в Orca, иначе увидели бы подсказку про Orca
    env = {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
    env.pop("CLAUDE_PROJECT_DIR", None)
    env.update(extra_env or {})
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", HOOK],
        input=json.dumps(payload).encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    out = proc.stdout.decode("utf-8").strip()
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else None


class SessionStartTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cwd = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def add_role(self, name, filename=None):
        agents = os.path.join(self.cwd, ".claude", "agents")
        os.makedirs(agents, exist_ok=True)
        with open(os.path.join(agents, filename or (name + ".md")), "w", encoding="utf-8") as fh:
            fh.write(ROLE.format(name=name))


class TestPromptAppears(SessionStartTestCase):
    def test_offers_setup_in_a_project_without_team(self):
        prompt = run_hook(self.cwd)
        self.assertIsNotNone(prompt, "в проекте без ролей подсказка обязана появиться")
        self.assertIn("setup-agent-team", prompt)
        # Подсказка должна называть и то, что уже работает, иначе выглядит
        # так, будто не заработало ничего.
        self.assertIn("hooks", prompt)

    def test_offers_setup_when_agents_dir_has_foreign_roles_only(self):
        # Чужие роли в проекте — не наша команда.
        self.add_role("my-custom-helper")
        self.assertIsNotNone(run_hook(self.cwd))

    def test_prompt_tells_how_to_turn_itself_off(self):
        prompt = run_hook(self.cwd)
        self.assertIn(".no-team-setup-prompt", prompt)


class TestSilence(SessionStartTestCase):
    def test_silent_when_team_is_set_up(self):
        self.add_role("pm-orchestrator")
        self.assertIsNone(run_hook(self.cwd), "в настроенном проекте хук обязан молчать")

    def test_one_role_is_enough_to_consider_team_present(self):
        for role in ("dev-backend", "code-reviewer", "qa-tester"):
            with self.subTest(role=role):
                # tearDown перед setUp: иначе прошлый временный каталог течёт.
                self.tearDown()
                self.setUp()
                self.add_role(role)
                self.assertIsNone(run_hook(self.cwd))

    def test_team_of_non_code_roles_counts_as_present(self):
        # Сайт с одними текстами ставит copywriter и legal-reviewer. Раньше хук
        # их не знал и в каждой сессии предлагал собрать команду заново.
        self.add_role("copywriter")
        self.add_role("legal-reviewer")
        self.assertIsNone(run_hook(self.cwd))

    def test_every_template_role_is_known(self):
        # Список имён живёт в хуке: при установке копированием templates/ рядом
        # с хуком нет. Новый шаблон без строки здесь - та же ошибка заново.
        import re
        templates = os.path.join(os.path.dirname(HOOK), os.pardir, "templates")
        names = set()
        for name in os.listdir(templates):
            if name.endswith(".md"):
                with open(os.path.join(templates, name), encoding="utf-8") as fh:
                    match = re.search(r"^name:\s*([\w-]+)\s*$", fh.read(2048), re.M)
                if match:
                    names.add(match.group(1))
        sys.path.insert(0, os.path.dirname(HOOK))
        try:
            import session_start
        finally:
            sys.path.pop(0)
        self.assertEqual(sorted(names - session_start.ROLE_NAMES), [])
        self.assertEqual(sorted(session_start.ROLE_NAMES - names), [])

    def test_role_recognised_by_frontmatter_not_filename(self):
        # Файл могли переименовать при адаптации; зовут роль по полю name.
        self.add_role("devops", filename="release-manager.md")
        self.assertIsNone(run_hook(self.cwd))

    def test_opt_out_marker_silences_the_prompt(self):
        os.makedirs(os.path.join(self.cwd, ".claude"), exist_ok=True)
        open(os.path.join(self.cwd, ".claude", ".no-team-setup-prompt"), "w").close()
        self.assertIsNone(run_hook(self.cwd))


class TestContract(SessionStartTestCase):
    def test_malformed_input_does_not_break_the_session(self):
        for raw in [b"", b"   ", b"not json"]:
            with self.subTest(raw=raw):
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", HOOK],
                    input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.cwd,
                )
                self.assertEqual(proc.returncode, 0)

    def test_unreadable_agents_dir_does_not_break_the_session(self):
        # На месте каталога ролей оказался файл — не повод падать.
        os.makedirs(os.path.join(self.cwd, ".claude"), exist_ok=True)
        with open(os.path.join(self.cwd, ".claude", "agents"), "w", encoding="utf-8") as fh:
            fh.write("не каталог")
        self.assertIsNotNone(run_hook(self.cwd))


class TestDuplicateInstallation(SessionStartTestCase):
    """
    Плагин и ручная копия одновременно.

    Замерено на живой установке: одна команда даёт две записи в журнале, одно
    падение поднимает счётчик повторов на два — то есть правило трёх попыток
    превращается в правило двух. Обе установки по отдельности исправны, и
    никаких других признаков поломка не подаёт, поэтому предупреждение должно
    быть громким и повторяться, пока дубль не убран.
    """

    def add_project_copy(self):
        hooks = os.path.join(self.cwd, ".claude", "hooks")
        os.makedirs(hooks, exist_ok=True)
        with open(os.path.join(hooks, "guard.py"), "w", encoding="utf-8") as fh:
            fh.write("# копия хука в проекте\n")

    def test_warns_when_both_installations_present(self):
        self.add_project_copy()
        prompt = run_hook(self.cwd)
        self.assertIsNotNone(prompt)
        self.assertIn("agents-best-teams", prompt)
        self.assertIn(".claude/hooks/", prompt)

    def test_warning_survives_the_opt_out(self):
        # Опт-аут гасит подсказки, но не сообщение об испорченном поведении:
        # выключать предупреждение флагом от другой темы неправильно.
        self.add_project_copy()
        os.makedirs(os.path.join(self.cwd, ".claude"), exist_ok=True)
        with open(os.path.join(self.cwd, ".claude", ".no-team-setup-prompt"), "w") as fh:
            fh.write("")
        prompt = run_hook(self.cwd)
        self.assertIsNotNone(prompt, "предупреждение о дубле погашено опт-аутом")
        self.assertNotIn("setup-agent-team", prompt, "подсказки опт-аут гасить обязан")

    def test_no_warning_for_a_plain_manual_install(self):
        # Ручная установка — это и есть копия в проекте. Дубля нет.
        import shutil
        hooks = os.path.join(self.cwd, ".claude", "hooks")
        os.makedirs(hooks, exist_ok=True)
        src = os.path.normpath(os.path.join(os.path.dirname(HOOK)))
        for name in ("session_start.py", "messages.py", "guard.py"):
            shutil.copy(os.path.join(src, name), hooks)
        payload = {"hook_event_name": "SessionStart", "source": "startup", "cwd": self.cwd}
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", os.path.join(hooks, "session_start.py")],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        out = proc.stdout.decode("utf-8").strip()
        prompt = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""
        self.assertNotIn("установлена дважды", prompt)
        self.assertNotIn("installed twice", prompt)

    def test_no_warning_without_a_project_copy(self):
        prompt = run_hook(self.cwd) or ""
        self.assertNotIn("installed twice", prompt)


class TestLanguagePrompt(SessionStartTestCase):
    """
    Вопрос о языке. Он нужен ровно один раз и не должен превращаться
    в ещё одну подсказку, которую учатся пролистывать.
    """

    def run_without_lang(self, cwd, lang_file=None):
        """Прогон с намеренно снятым ABT_LANG — иначе язык уже задан."""
        if lang_file is not None:
            os.makedirs(os.path.join(cwd, ".claude"), exist_ok=True)
            with open(os.path.join(cwd, ".claude", ".abt-lang"), "w", encoding="utf-8") as fh:
                fh.write(lang_file)
        payload = {"hook_event_name": "SessionStart", "source": "startup", "cwd": cwd}
        env = {k: v for k, v in os.environ.items() if k != "ABT_LANG" and not k.startswith("ORCA_")}
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", HOOK],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        out = proc.stdout.decode("utf-8").strip()
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else None

    def test_asks_when_language_is_not_chosen(self):
        prompt = self.run_without_lang(self.cwd)
        self.assertIsNotNone(prompt)
        self.assertIn(".abt-lang", prompt)

    def test_silent_about_language_once_the_file_exists(self):
        # Команда развёрнута и язык выбран — сказать нечего.
        self.add_role("dev-backend")
        self.assertIsNone(self.run_without_lang(self.cwd, lang_file="ru\n"))

    def test_garbage_in_the_file_counts_as_not_chosen(self):
        # Файл с мусором хуже отсутствующего: он выглядит настроенным.
        self.add_role("dev-backend")
        prompt = self.run_without_lang(self.cwd, lang_file="deutsch\n")
        self.assertIsNotNone(prompt)
        self.assertIn(".abt-lang", prompt)

    def test_language_question_does_not_replace_the_team_offer(self):
        # В новом проекте поводов два, и оба должны дойти до агента.
        prompt = self.run_without_lang(self.cwd)
        self.assertIn(".abt-lang", prompt)
        self.assertIn("setup-agent-team", prompt)


class TestOptOutSilencesOnlyWhatItPromises(SessionStartTestCase):
    """
    Файл называется .no-team-setup-prompt и обещает выключить предложение
    собрать команду. Он же гасил заодно вопрос о языке - ранний return стоял
    выше языкового блока, - и человек оставался на умолчании, которого не
    выбирал, не узнав, что выбор вообще был.
    """

    def run_without_lang(self, cwd):
        """Прогон с намеренно снятым ABT_LANG - иначе язык уже задан."""
        payload = {"hook_event_name": "SessionStart", "source": "startup", "cwd": cwd}
        env = {k: v for k, v in os.environ.items() if k != "ABT_LANG" and not k.startswith("ORCA_")}
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", HOOK],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        out = proc.stdout.decode("utf-8").strip()
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else None

    def opt_out(self):
        os.makedirs(os.path.join(self.cwd, ".claude"), exist_ok=True)
        open(os.path.join(self.cwd, ".claude", ".no-team-setup-prompt"), "w").close()

    def test_language_question_survives_the_opt_out(self):
        self.opt_out()
        prompt = self.run_without_lang(self.cwd)
        self.assertIsNotNone(prompt, "опт-аут не должен гасить вопрос о языке")
        self.assertIn(".abt-lang", prompt)

    def test_team_prompt_is_the_one_that_goes_silent(self):
        self.opt_out()
        prompt = self.run_without_lang(self.cwd) or ""
        self.assertNotIn("setup-agent-team", prompt)

    def test_opt_out_is_fully_silent_once_language_is_chosen(self):
        # Оба повода одноразовые: когда язык задан, опт-аут молчит целиком.
        self.opt_out()
        os.makedirs(os.path.join(self.cwd, ".claude"), exist_ok=True)
        with open(os.path.join(self.cwd, ".claude", ".abt-lang"), "w", encoding="utf-8") as fh:
            fh.write("ru")
        self.assertIsNone(self.run_without_lang(self.cwd))


class TestProjectConfigProblems(SessionStartTestCase):
    """
    Ошибки в .claude/agents-best-teams.json.

    Хук при ошибке молча откатывается на умолчания, чтобы не запереть работу.
    Молча - только для хука: человек обязан узнать, что его настройка не
    действует, иначе он будет считать зону расширенной, а она нет.
    """

    def configure(self, content):
        os.makedirs(os.path.join(self.cwd, ".claude"), exist_ok=True)
        with open(os.path.join(self.cwd, ".claude", "agents-best-teams.json"), "w",
                  encoding="utf-8") as fh:
            fh.write(content if isinstance(content, str) else json.dumps(content))

    def test_problems_are_reported_at_session_start(self):
        self.configure({"memory_matrix": {"code-reviewer": "create"}, "qa_tester_dirs": ["x"]})
        prompt = run_hook(self.cwd) or ""
        self.assertIn("agents-best-teams.json", prompt)
        self.assertIn("code-reviewer", prompt)
        self.assertIn("qa_tester_dirs", prompt)

    def test_unreadable_file_is_reported(self):
        self.configure("{not json")
        self.assertIn("agents-best-teams.json", run_hook(self.cwd) or "")

    def test_valid_file_adds_nothing_to_say(self):
        self.configure({"qa_tester_write_segments": ["integration"]})
        self.assertNotIn("agents-best-teams.json", run_hook(self.cwd) or "")


class TestNoVerifyReminder(SessionStartTestCase):
    """
    Напоминания включить verify.py нет - и не должно появиться снова.

    Оно было в 1.20-1.22 по задаче #6 и раздражало: агент в каждой сессии
    предлагал включить хук, упирался в защиту файла команд и просил человека
    скопировать файл руками. Включить хук без человека нельзя по
    безопасности, а подсказка, которую нельзя выполнить, - шум.
    """

    def test_tests_without_verify_produce_no_reminder(self):
        os.makedirs(os.path.join(self.cwd, "tests"))
        with open(os.path.join(self.cwd, "tests", "test_app.py"), "w", encoding="utf-8") as fh:
            fh.write("")
        self.assertNotIn("verify.py", run_hook(self.cwd) or "")


class TestAfterCompaction(SessionStartTestCase):
    """
    После сжатия контекста память разговора неполна: счёт раундов ревью и то, что
    уже сделано, живут только в ledger. Хук напоминает его прочитать - и молчит
    о сборке команды и языке: это вопросы начала сессии, а не её середины.
    """

    def setUp(self):
        super().setUp()
        self.add_role("pm-orchestrator")

    def add_ledger(self, name, text="# Ledger\n"):
        folder = os.path.join(self.cwd, ".agent-ledger")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_reminds_to_read_the_ledger(self):
        self.add_ledger("achievements.md")
        self.add_ledger("calls.md")
        hint = run_hook(self.cwd, source="compact") or ""
        self.assertIn(".agent-ledger/achievements.md", hint)
        self.assertIn("calls.md", hint)

    def test_silent_without_a_ledger(self):
        self.assertIsNone(run_hook(self.cwd, source="compact"))

    def test_calls_log_alone_is_not_a_ledger(self):
        self.add_ledger("calls.md")
        self.assertIsNone(run_hook(self.cwd, source="compact"))

    def test_no_start_questions_after_compaction(self):
        # Команды нет и язык не выбран - но после сжатия об этом не спрашивают
        os.remove(os.path.join(self.cwd, ".claude", "agents", "pm-orchestrator.md"))
        self.add_ledger("task.md")
        hint = run_hook(self.cwd, source="compact", extra_env={"ABT_LANG": ""}) or ""
        self.assertIn("task.md", hint)
        self.assertNotIn("setup-agent-team", hint)


class TestOrca(SessionStartTestCase):
    """
    В Orca второе мнение на ревью даёт Codex-воркер по подписке, без OpenRouter.
    Подсказка нужна только там: вне Orca команды orchestration не существует.
    """

    def setUp(self):
        # Команда собрана и язык задан: без Orca хуку сказать нечего
        super().setUp()
        self.add_role("pm-orchestrator")

    def test_hint_in_orca(self):
        hint = run_hook(self.cwd, extra_env={"ORCA_CLI_COMMAND": "orca.exe"}) or ""
        self.assertIn("orca.exe skills get orchestration", hint)
        self.assertIn("worker-read", hint)

    def test_models_from_agents_config_win_over_codex(self):
        # Живой случай 27.12.2026: в проекте настроены модели OpenRouter, подписки Codex у
        # владельца нет, а подсказка отправила агента к Codex-воркеру - тот упал на старте
        with open(os.path.join(self.cwd, "agents.config"), "w", encoding="utf-8") as fh:
            fh.write("[side_a]\nmodel = x\n")
        for source in ("startup", "compact"):
            for lang in ("ru", "en"):
                with self.subTest(source=source, lang=lang):
                    hint = run_hook(self.cwd, source=source,
                                    extra_env={"ORCA_CLI_COMMAND": "orca.exe", "ABT_LANG": lang}) or ""
                    self.assertIn("agents.config", hint)
                    self.assertNotIn("skills get orchestration", hint)
                    # Письма другим сессиям от моделей не зависят
                    self.assertIn("orchestration send", hint)

    def test_codex_needs_a_confirmed_subscription(self):
        for lang, words in (("ru", "спроси пользователя, есть ли подписка"),
                            ("en", "ask the user whether they have a Codex subscription")):
            hint = run_hook(self.cwd, extra_env={"ORCA_CLI_COMMAND": "orca.exe", "ABT_LANG": lang}) or ""
            self.assertIn(words, hint)

    def test_no_hint_outside_orca(self):
        self.assertNotIn("Orca", run_hook(self.cwd) or "")

    def test_hint_says_how_to_reach_a_sleeping_session(self):
        # Без подсказки агент смотрит в ListAgents, спящего чата там нет, и он отвечает
        # «сессия закрыта» - 0 из 5 живых прогонов 23.12.2026
        for lang in ("ru", "en"):
            hint = run_hook(self.cwd, extra_env={"ORCA_CLI_COMMAND": "orca.exe", "ABT_LANG": lang}) or ""
            # Без последних ответов чатов: с ними и с --json список занял 50 000 символов, и в нём чужая работа
            self.assertIn("orca.exe agent list | grep -v 'last reply:'", hint)
            self.assertIn({"ru": "по просьбе пользователя", "en": "when the user asks"}[lang], hint)
            self.assertIn("orca.exe orchestration send --to orca_session_id:<id> --type question", hint)

    def test_visuals_only_with_chat_scratch_dir(self):
        plain = run_hook(self.cwd, extra_env={"ORCA_CLI_COMMAND": "orca.exe"}) or ""
        chat = run_hook(self.cwd, extra_env={"ORCA_CLI_COMMAND": "orca.exe", "ORCA_CHAT_SCRATCH_DIR": "x"}) or ""
        self.assertNotIn("orca-chat-visuals", plain)
        self.assertIn("orca-chat-visuals", chat)


if __name__ == "__main__":
    unittest.main(verbosity=2)
