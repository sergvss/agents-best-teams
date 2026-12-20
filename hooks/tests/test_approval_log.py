#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты PostToolUse-хука журнала привилегированных действий.

Запуск:
    python -X utf8 hooks/tests/test_approval_log.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "approval_log.py")


def run_hook(payload, cwd, project_dir=None):
    # Тесты могут идти внутри сессии Claude Code: её CLAUDE_PROJECT_DIR
    # увёл бы записи в настоящий журнал репозитория.
    env = dict(os.environ)
    env.pop("CLAUDE_PROJECT_DIR", None)
    if project_dir:
        env["CLAUDE_PROJECT_DIR"] = project_dir
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", HOOK],
        input=json.dumps(payload).encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env,
    )
    return proc


def entries(cwd):
    path = os.path.join(cwd, ".claude", "approval-log.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


class ApprovalLogTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cwd = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def log(self, tool, payload, agent="", event="PostToolUse", response=None):
        data = {"hook_event_name": event, "tool_name": tool,
                "tool_input": payload, "cwd": self.cwd, "session_id": "abcdef1234"}
        if response is not None:
            data["tool_response"] = response
        if agent:
            data["agent_type"] = agent
        proc = run_hook(data, self.cwd)
        self.assertEqual(proc.returncode, 0, "PostToolUse-хук не имеет права падать")
        return entries(self.cwd)


class TestWhatGetsLogged(ApprovalLogTestCase):
    def test_privileged_bash_actions_are_recorded(self):
        for command, risk in [
            ("git commit -m 'fix'", "W"),
            ("git push origin main", "W"),
            ("alembic upgrade head", "W"),
            ("pip install requests", "W"),
            # Класс даёт команда внутри клиента, а не запуск клиента:
            # чтение это R, изменение данных - P. Раньше журнал метил P
            # и обычный SELECT, то есть завышал там и занижал в другом месте.
            ("psql -c 'SELECT 1'", "R"),
            ("psql -c 'DELETE FROM runs'", "P"),
            ("sqlite3 db.sqlite 'DROP TABLE runs'", "P"),
            # Force-push переписывает историю: P, а не W как обычный push.
            ("git push --force origin main", "P"),
            ("git push origin +main", "P"),
            ("git push origin --delete feature", "P"),
            ("git push origin :feature", "P"),
            # Хук сам предлагает --force-with-lease как безопасную замену
            # и пропускает её. Метить рекомендованную альтернативу классом
            # запрещённого действия - самопротиворечивость из principles/09.
            ("git push --force-with-lease origin main", "W"),
            ("git push origin main:main", "W"),
            ("chmod 600 key.pem", "P"),
            ("cat .env", "P"),
        ]:
            with self.subTest(command=command):
                self.tearDown()   # иначе прошлый временный каталог течёт
                self.setUp()
                found = self.log("Bash", {"command": command})
                self.assertEqual(len(found), 1, "действие не попало в журнал: " + command)
                self.assertEqual(found[0]["risk"], risk)
                self.assertIn(command.split()[0], found[0]["detail"])

    def test_sensitive_file_edits_are_recorded(self):
        found = self.log("Write", {"file_path": "config/.env"})
        self.assertEqual(len(found), 1)

    def test_protection_settings_edit_is_recorded(self):
        # Файл настроек расширяет зоны ролей; его правку подтверждает человек,
        # и журнал обязан её сохранить - это изменение самой защиты.
        found = self.log("Edit", {"file_path": ".claude/agents-best-teams.json"})
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["risk"], "P")
        self.assertEqual(found[0]["risk"], "P")

    def test_permission_mode_is_recorded(self):
        # Режим показывает, мог ли человек увидеть действие: в bypassPermissions окна
        # не было, в default подтверждение шло через человека. Идея - ARTEX: у каждого
        # одобрения записано, кто решил
        data = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"}, "cwd": self.cwd,
                "session_id": "abcdef1234", "permission_mode": "bypassPermissions"}
        self.assertEqual(run_hook(data, self.cwd).returncode, 0)
        self.assertEqual(entries(self.cwd)[0]["mode"], "bypassPermissions")

    def test_role_is_recorded_when_action_came_from_one(self):
        found = self.log("Bash", {"command": "git commit -m x"}, agent="devops")
        self.assertEqual(found[0]["agent"], "devops")
        # Пустая роль означает главный поток, а не потерянные данные.
        self.tearDown()
        self.setUp()
        found = self.log("Bash", {"command": "git commit -m x"})
        self.assertEqual(found[0]["agent"], "")


class TestWhatStaysOut(ApprovalLogTestCase):
    def test_routine_actions_do_not_pollute_the_log(self):
        # Журнал, куда пишется всё подряд, читать никто не станет.
        for command in [
            "ls -la", "git status", "git diff", "cat README.md",
            "python -m unittest discover", "grep -rn TODO src/", "npm test",
        ]:
            with self.subTest(command=command):
                self.tearDown()   # иначе прошлый временный каталог течёт
                self.setUp()
                self.assertEqual(self.log("Bash", {"command": command}), [])

    def test_ordinary_file_edits_stay_out(self):
        for path in ["src/app.py", "README.md", "client/game/step.js"]:
            with self.subTest(path=path):
                self.tearDown()
                self.setUp()
                self.assertEqual(self.log("Edit", {"file_path": path}), [])

    def test_reads_are_not_actions(self):
        self.assertEqual(self.log("Read", {"file_path": "src/app.py"}), [])


class TestContract(ApprovalLogTestCase):
    def test_appends_rather_than_overwrites(self):
        self.log("Bash", {"command": "git commit -m first"})
        self.log("Bash", {"command": "git push"})
        self.assertEqual(len(entries(self.cwd)), 2, "журнал обязан дописываться")

    def test_malformed_input_does_not_break_anything(self):
        for raw in [b"", b"   ", b"not json"]:
            with self.subTest(raw=raw):
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", HOOK],
                    input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.cwd,
                )
                self.assertEqual(proc.returncode, 0)

    def test_unwritable_log_does_not_break_the_session(self):
        # Журнал — удобство, а не корректность: сломать работу он не вправе.
        data = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {"command": "git commit -m x"}, "cwd": self.cwd}
        # Файл на месте каталога: makedirs упрётся в него и бросит OSError.
        blocker = os.path.join(self.cwd, "blocker")
        with open(blocker, "w", encoding="utf-8") as fh:
            fh.write("не каталог")
        env = dict(os.environ)
        env["AGENTS_APPROVAL_LOG"] = os.path.join(blocker, "log.jsonl")
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", HOOK],
            input=json.dumps(data).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.cwd, env=env,
        )
        self.assertEqual(proc.returncode, 0)


class TestFailedActionsAreRecordedToo(ApprovalLogTestCase):
    """
    Неудавшееся привилегированное действие обязано оставлять след.

    Проверено на живой установке: падающая команда порождает
    `PostToolUseFailure`, а `PostToolUse` при этом **не приходит**. Пока хук
    висел только на успехе, журнал видел половину картины — заблокированный
    force-push и упавшая на середине миграция не оставляли следа вообще,
    хотя для аудита «попытался и не смог» обычно важнее, чем «сделал».
    """

    def test_success_is_marked_ok(self):
        found = self.log("Bash", {"command": "git push origin main"})
        self.assertEqual(len(found), 1)
        self.assertIs(found[0]["ok"], True)

    def test_command_moved_to_background_is_not_a_success(self):
        # Claude Code уводит долгую команду в фон (таймаут, а с 2.1.349 и
        # сообщение субагента): PostToolUse приходит с пустым выводом и
        # backgroundTaskId, исход ещё неизвестен. Записать «удалось» - ложь.
        found = self.log("Bash", {"command": "git push --force origin main"},
                         response={"stdout": "", "stderr": "", "backgroundTaskId": "bx6bam5xf"})
        self.assertEqual(len(found), 1)
        self.assertIsNone(found[0]["ok"])
        self.assertEqual(found[0]["background"], "bx6bam5xf")

    def test_failure_is_recorded_and_marked(self):
        found = self.log("Bash", {"command": "git push --force origin main"},
                         event="PostToolUseFailure")
        self.assertEqual(len(found), 1, "неудавшееся действие не попало в журнал")
        self.assertIs(found[0]["ok"], False)
        # Заблокированная попытка попадает в журнал именно этим путём, и
        # записать её мягким классом значит занизить риск там, где точность
        # и нужна: в журнале того, что агент пытался сделать.
        self.assertEqual(found[0]["what"], "git-push-destructive")
        self.assertEqual(found[0]["risk"], "P")

    def test_routine_stays_out_even_when_it_fails(self):
        # Фильтр рутины не должен зависеть от исхода: журнал, куда пишется
        # всё подряд, читать никто не станет.
        found = self.log("Bash", {"command": "ls -la"}, event="PostToolUseFailure")
        self.assertEqual(found, [])


class TestWordsInTextAreNotActions(ApprovalLogTestCase):
    """
    Журнал судит о действии по команде, а не по словам где-то в её тексте.

    Живые записи 1.26: `grep -v alembic` - как db-migration, `grep "git push"` -
    как git-push, правка роли через python-heredoc со словом Alembic в тексте -
    как миграция.
    """

    def test_search_patterns_paths_and_heredoc_bodies_are_not_logged(self):
        for command in [
            'grep -rn "ImageScanResult" . | grep -v "venv\\|alembic"',
            "ls migrations alembic 2>/dev/null | head",
            'grep -n "git push\\|Alembic" principles/08-approval-log.md',
            "echo 'alembic upgrade head'",
            "python -X utf8 - <<'EOF'\nt = 'Alembic, flyway, git push --force'\nEOF",
            "git diff --name-only a b | grep -E '^(alembic/versions|requirements)'",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.log("Bash", {"command": command}), [])

    def test_real_actions_are_still_logged_after_cd_and_wrappers(self):
        for command, risk, what in [
            ("cd backend && alembic upgrade head", "W", "db-migration"),
            ("sudo -u app psql -c 'DELETE FROM runs'", "P", "db-write"),
            ("docker exec db psql -c 'DROP TABLE runs'", "P", "db-write"),
            ("bash -c 'git push --force origin main'", "P", "git-push-destructive"),
            ("git push origin main && git push --force origin dev", "P", "git-push-destructive"),
            ("cat .env | grep KEY", "P", "secret-read"),
        ]:
            with self.subTest(command=command):
                found = self.log("Bash", {"command": command})
                self.assertEqual((found[-1]["risk"], found[-1]["what"]), (risk, what))


class TestLogLivesAtProjectRoot(ApprovalLogTestCase):
    def test_log_goes_to_project_root_when_cwd_is_a_subfolder(self):
        # Агент сделал cd .claude/agents - журнал всё равно в корне проекта
        sub = os.path.join(self.cwd, ".claude", "agents")
        os.makedirs(sub)
        data = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {"command": "git push origin main"}, "cwd": sub,
                "session_id": "abcdef1234"}
        proc = run_hook(data, sub, project_dir=self.cwd)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(entries(self.cwd)), 1)
        self.assertFalse(os.path.exists(os.path.join(sub, ".claude")))


class TestJournalAgreesWithTheHook(unittest.TestCase):
    """
    По формам git push журнал и хук обязаны говорить одно и то же.

    Расходились они дважды и в обе стороны: сначала журнал метил
    force-push мягким W, потом - после починки - метил жёстким P и
    `--force-with-lease`, который хук сам предлагает как безопасную замену.
    Инвариант проверяет обе стороны сразу, а не ту, что вспомнилась.
    """

    GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "guard.py")

    # Что хук останавливает - отказом или окном подтверждения, - то журнал
    # обязан писать классом P; что пропускает - классом ниже. Окно тоже
    # остановка: вызов не выполнится, пока человек не нажмёт «да». Формы взяты по смыслу: +ветка это force, :ветка - удаление.
    FORMS = [
        "git push --force origin main",
        "git push -f",
        # Аудит 1.26.0: короткие флаги журнал разбирал иначе, чем guard.
        "git push -fu origin feature",
        "git push -uf origin feature",
        "git push origin -d feature",
        "git push origin +main",
        "git push --mirror origin",
        "git push origin --delete feature",
        "git push origin :feature",
        "git push --force-with-lease origin main",
        "git push origin main",
        "git push origin main:main",
        "git push -u origin feature",
        "git push --follow-tags",
    ]

    def hook_stops(self, command):
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "."}
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", self.GUARD],
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        if proc.returncode == 2:
            return True
        out = proc.stdout.decode("utf-8").strip()
        if not out:
            return False
        decision = json.loads(out)["hookSpecificOutput"].get("permissionDecision")
        return decision in ("deny", "ask")

    def journal_risk(self, command):
        sys.path.insert(0, os.path.normpath(os.path.dirname(self.GUARD)))
        import approval_log
        found = approval_log.classify({"tool_name": "Bash",
                                       "tool_input": {"command": command}})
        return found[0] if found else None

    def test_blocked_pushes_are_privileged_and_allowed_ones_are_not(self):
        for command in self.FORMS:
            stopped = self.hook_stops(command)
            risk = self.journal_risk(command)
            with self.subTest(command=command, stopped=stopped):
                if stopped:
                    self.assertEqual(risk, "P",
                                     "хук останавливает, журнал обязан писать P")
                else:
                    self.assertNotEqual(risk, "P",
                                        "хук пропускает - P завышает риск и "
                                        "обесценивает метку там, где она нужна")


if __name__ == "__main__":
    unittest.main(verbosity=2)
