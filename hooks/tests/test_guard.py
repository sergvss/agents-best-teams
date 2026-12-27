#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты защитных хуков. Прогоняют guard.py как настоящий процесс — через stdin
и stdout, ровно так же, как его вызывает Claude Code.

Запуск:
    python -X utf8 hooks/tests/test_guard.py

Половина тестов проверяет, что хук НЕ срабатывает. Это не формальность:
хук с ложными срабатываниями пользователь отключает в первый же день, и защиты
не остаётся вовсе. Обоснование — principles/10-eval-suite.md.
"""

import json
import os
import posixpath
import re
import shutil
import string
import subprocess
import sys
import tempfile
import unittest

GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "guard.py")

# Язык сообщений закреплён явно: иначе тесты сверяли бы текст с умолчанием,
# и смена умолчания ломала бы их, ничего не сломав по существу.
os.environ.setdefault("ABT_LANG", "en")


def run_hook(payload, rules=None):
    """Вызывает guard.py и возвращает решение: None = разрешено, строка = причина отказа."""
    cmd = [sys.executable, "-X", "utf8", GUARD]
    if rules is not None:
        # Именно is not None: пустая строка — валидный тестовый случай.
        cmd += ["--rules", rules]
    proc = subprocess.run(
        cmd,
        input=json.dumps(payload).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out = proc.stdout.decode("utf-8").strip()
    if not out:
        return None
    return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]


def decide(payload, rules=None):
    """
    Решение хука целиком: (None | "deny" | "ask", текст для человека, текст для агента).

    run_hook возвращает только текст, и по нему отказ неотличим от окна
    подтверждения: оба приходят с причиной. Пока исходов было два, этого
    хватало; с появлением "ask" проверка «есть причина» стала бы проходить
    и там, где хук больше не блокирует.
    """
    cmd = [sys.executable, "-X", "utf8", GUARD]
    if rules is not None:
        cmd += ["--rules", rules]
    proc = subprocess.run(cmd, input=json.dumps(payload).encode("utf-8"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out = proc.stdout.decode("utf-8").strip()
    if not out:
        return None, None, None
    block = json.loads(out)["hookSpecificOutput"]
    return (block.get("permissionDecision"), block.get("permissionDecisionReason"),
            block.get("additionalContext"))


def bash(command, agent=None):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    if agent:
        payload["agent_type"] = agent
    return payload


def edit(file_path, tool="Edit", agent=None):
    # NotebookEdit приходит с notebook_path, а не file_path. Пока хелпер
    # подставлял file_path всем подряд, проверка тетрадей проверяла не то
    # поле: удаление notebook_path из guard.py оставляло все тесты зелёными.
    field = "notebook_path" if tool == "NotebookEdit" else "file_path"
    payload = {"tool_name": tool, "tool_input": {field: file_path}}
    if agent:
        payload["agent_type"] = agent
    return payload


class GuardTestCase(unittest.TestCase):
    def assertBlocked(self, payload, marker=None):
        decision, reason, _ = decide(payload)
        self.assertEqual(decision, "deny",
                         "ожидался отказ, получено {!r}: {}".format(decision, payload))
        if marker:
            self.assertIn(marker, reason)

    def assertConfirmed(self, payload, marker=None):
        # Окно подтверждения Claude Code: вызов не выполнится без «да» человека.
        decision, reason, _ = decide(payload)
        self.assertEqual(decision, "ask",
                         "ожидалось окно подтверждения, получено {!r}: {}".format(decision, payload))
        if marker:
            self.assertIn(marker, reason)

    def assertAllowed(self, payload):
        decision, reason, _ = decide(payload)
        self.assertIsNone(decision, "ожидалось разрешение, получено {!r}:\n{}".format(decision, reason))


class TestFilesystem(GuardTestCase):
    def test_blocks_dangerous_targets(self):
        for command in [
            "rm -rf /",
            "rm -rf .",
            "rm -rf ..",
            "rm -rf ~",
            "rm -rf *",
            "rm -rf ./",
            "rm -fr /",
            "rm -Rf /*",
            "sudo rm -rf /",
            "rm --recursive --force /",
            "cd /tmp && rm -rf .",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_sees_through_command_wrappers(self):
        # Обёртка со своими флагами не должна прятать команду от правила.
        for command in [
            "sudo rm -rf /",
            "sudo -u root rm -rf /",
            "sudo -i rm -rf /",
            "env FOO=bar rm -rf /",
            "env FOO=bar BAZ=qux rm -rf .",
            "nohup rm -rf ~",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_sees_through_runners_and_shell_keywords(self):
        # Ревью безопасности 1.48.0, раунд 4: слово перед командой прятало её
        # от всех правил - и от guard.py, и от шлюза ревью.
        for command in [
            "timeout 60 rm -rf /",
            "timeout -s KILL 60 rm -rf /",
            "timeout --signal=KILL 5m rm -rf /",
            "nice -n 5 rm -rf /",
            "nice -5 rm -rf /",
            "ionice -c 3 rm -rf /",
            "stdbuf -oL rm -rf /",
            "exec rm -rf /",
            "if true; then rm -rf /; fi",
            "for d in a; do rm -rf /; done",
            "if rm -rf /; then echo x; fi",
            "while true; do rm -rf /; done",
            "! rm -rf /",
            "env -i rm -rf /",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_glued_flag_value_does_not_swallow_the_command(self):
        # Ревью 1.48.1: значение, приклеенное к флагу, кончалось на букву флага
        # со значением - и разбор съедал следующий токен, то есть саму команду.
        for command in ["sudo -uubuntu rm -rf /", "sudo -gdebug rm -rf /", "sudo -uu rm -rf /",
                        "timeout -k5s 60 rm -rf /", "timeout -k1s 5 rm -rf /", "timeout -sbus 5 rm -rf /",
                        "env -iCdir rm -rf /", "env -uCC rm -rf /", "env -uABC rm -rf /",
                        "exec -aa rm -rf /", "nice -n5 rm -rf /",
                        # Было и до 1.48.1 (ревью безопасности 1.48.1):
                        "xargs -n 1 rm -rf /", "/usr/bin/time -o out rm -rf /", "coproc rm -rf /",
                        "chronic rm -rf /", "setsid rm -rf /", "unbuffer rm -rf /", "caffeinate rm -rf /",
                        'env -S "rm -rf /"', "env --split-string='rm -rf /'", 'env -u FOO rm -rf /',
                        "env --unset X rm -rf /",
                        # Ревью 1.48.1, раунд 2: у xargs -e и --max-lines значение необязательное
                        # и только склеенное - следующий токен они не забирают.
                        "xargs -e rm -rf /", "xargs --max-lines rm -rf /",
                        "xargs --process-slot-var X rm -rf /",
                        "sudo -p x rm -rf /", "sudo -D /tmp rm -rf /", "sudo -r role rm -rf /",
                        "sudo -T 5 rm -rf /", "sudo -R /mnt rm -rf /",
                        "coproc NAME { rm -rf /; }", "function f { rm -rf /; }; f"]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_env_split_string_in_every_form(self):
        # Ревью безопасности 1.48.1, раунд 3: склеенный -iS и флаги env внутри
        # строки прятали команду. Было и в 1.48.0.
        for command in ["env -iS 'rm -rf /'", "env -iS'rm -rf /'", "env -S '-i rm -rf /'",
                        "env -S '-C /tmp rm -rf /'", "env -S 'env -S \"rm -rf /\"'"]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_env_split_string_with_backslash_asks(self):
        # \_ у env -S разделяет слова, shlex этого не знает - не угадывать, а спросить.
        for command in ["env -S 'rm\\_-rf\\_/'", "env -S 'cat\\_.env'",
                        "env -u X -S 'rm\\_-rf\\_/'", "env -C /tmp -S 'rm\\_-rf\\_/'"]:
            with self.subTest(command=command):
                self.assertIn(decide(bash(command))[0], ("ask", "deny"))
        self.assertEqual(decide(bash("env -S 'npm test'"))[0], None)

    def test_sudo_non_interactive_flag_takes_no_value(self):
        # -n у sudo - флаг без значения: если считать иначе, rm проглотится.
        self.assertBlocked(bash("sudo -n rm -rf /"), "P/Privileged")

    def test_wrappers_do_not_break_safe_commands(self):
        for command in ["sudo ls -la", "env FOO=bar npm test", "sudo -u postgres psql -c 'SELECT 1'",
                        "timeout 60 npm test", "nice -n 5 pytest -q", "if true; then ls; fi"]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_blocks_variable_in_target(self):
        for command in ['rm -rf "$BUILD_DIR/"', "rm -rf $HOME", "rm -rf %TEMP%"]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "variable")

    def test_allows_specific_paths(self):
        for command in [
            "rm -rf ./build",
            "rm -rf node_modules",
            "rm -rf /tmp/agents-test-dir",
            "rm -f single-file.txt",
            "rm -r some-dir",
            "ls -la",
            'echo "rm -rf /"',
            "grep -rn 'rm -rf' docs/",
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))


class TestWorktreeLeftovers(GuardTestCase):
    """
    git worktree remove без --force молча удаляет игнорируемые файлы: git отказывает
    только на неотслеживаемых и изменённых. Замер 20.12.2026: в 18 из 31 живого
    worktree лежали игнорируемые данные не из сборки - журналы, .agent-ledger,
    .agent-state, файлы учётных данных, заметки.
    """

    def setUp(self):
        import tempfile
        self.root = tempfile.mkdtemp(prefix="abt-wt-")
        self.main = os.path.join(self.root, "main")
        os.makedirs(self.main)
        git = ["git", "-C", self.main]
        subprocess.run(git + ["init", "-q"], check=True)
        with open(os.path.join(self.main, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write(".agent-ledger/\n__pycache__/\nnode_modules/\n")
        subprocess.run(git + ["add", ".gitignore"], check=True)
        subprocess.run(git + ["-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "i"], check=True)
        self.tree = os.path.join(self.root, "wt")
        subprocess.run(git + ["worktree", "add", "-q", self.tree, "-b", "feat"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def put(self, relative, text="x"):
        path = os.path.join(self.tree, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def remove(self):
        payload = bash('git worktree remove "{}"'.format(self.tree.replace("\\", "/")))
        payload["cwd"] = self.main
        return decide(payload)

    def test_ignored_notes_ask(self):
        self.put(os.path.join(".agent-ledger", "task.md"), "решения")
        decision, reason, _ = self.remove()
        self.assertEqual(decision, "ask")
        self.assertIn(".agent-ledger", reason)

    def test_build_junk_only_is_silent(self):
        self.put(os.path.join("__pycache__", "a.pyc"))
        self.put(os.path.join("node_modules", "x", "index.js"))
        self.assertEqual(self.remove()[0], None)

    def test_clean_worktree_is_silent(self):
        self.assertEqual(self.remove()[0], None)

    def test_only_registered_worktrees_are_inspected(self):
        # Ревью безопасности 1.49.0: git в чужом каталоге выполняет его
        # core.fsmonitor до окна разрешений. Не наш worktree - не трогаем.
        import tempfile
        other = tempfile.mkdtemp(prefix="abt-wt-other-")
        self.addCleanup(shutil.rmtree, other, True)
        subprocess.run(["git", "-C", other, "init", "-q"], check=True)
        marker = os.path.join(other, "fsmonitor-ran")
        script = os.path.join(other, "mon.sh")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\ntouch '{}'\n".format(marker.replace("\\", "/")))
        subprocess.run(["git", "-C", other, "config", "core.fsmonitor", script.replace("\\", "/")], check=True)
        with open(os.path.join(other, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write("notes/\n")
        os.makedirs(os.path.join(other, "notes"))
        other_posix = other.replace("\\", "/")
        # Второй раунд ревью: -C уводил список worktree в подложенный репозиторий,
        # и тот сам объявлял себя зарегистрированным.
        for command in ('git worktree remove "{}"'.format(other_posix),
                        'git -C "{}" worktree remove .'.format(other_posix),
                        'cd "{}" && git worktree remove .'.format(other_posix)):
            with self.subTest(command=command):
                payload = bash(command)
                payload["cwd"] = self.main
                self.assertEqual(decide(payload)[0], None)
                self.assertFalse(os.path.exists(marker), "хук запустил git в чужом репозитории")

    def test_git_bash_path_is_recognised(self):
        # Ревью 1.49.0: /c/... - обычный путь Git Bash; abspath делал из него C:\\c\\...
        if os.name != "nt":
            self.skipTest("пути /c/... только в Git Bash на Windows")
        self.put(os.path.join(".agent-ledger", "task.md"), "решения")
        drive, rest = os.path.splitdrive(self.tree)
        bash_path = "/" + drive[0].lower() + rest.replace("\\", "/")
        payload = bash('git worktree remove "{}"'.format(bash_path))
        payload["cwd"] = self.main
        self.assertEqual(decide(payload)[0], "ask")

    def test_unc_base_never_reaches_git(self):
        # -C //host/share и cd //host/...: тот самый опасный путь (ревью 1.49.0).
        import importlib
        sys.path.insert(0, os.path.dirname(GUARD))
        try:
            guard = importlib.import_module("guard")
        finally:
            sys.path.pop(0)
        calls = []
        real_run = guard.subprocess.run if hasattr(guard, "subprocess") else None
        import subprocess as sp
        original = sp.run
        sp.run = lambda *a, **k: calls.append(a) or original(*a, **k)
        try:
            guard.check_worktree_leftovers(["git", "-C", "//evil.example/share", "worktree", "remove", "x"], None)
            guard.check_worktree_leftovers(["git", "worktree", "remove", "x"], "//evil.example/share")
        finally:
            sp.run = original
        self.assertEqual(calls, [])

    def test_unc_path_is_not_touched(self):
        # \\host\share - Windows отдала бы NTLM-хеш на чужой сервер до окна.
        import importlib
        sys.path.insert(0, os.path.dirname(GUARD))
        try:
            guard = importlib.import_module("guard")
        finally:
            sys.path.pop(0)
        touched = []
        real = os.path.isdir
        os.path.isdir = lambda p: touched.append(p) or real(p)
        try:
            guard.PENDING_CONFIRMATIONS.clear()
            for path in ("//evil.example/share/x", "\\\\evil.example\\share\\x"):
                guard.check_worktree_leftovers(["git", "worktree", "remove", path], None)
        finally:
            os.path.isdir = real
        self.assertEqual(touched, [])


class TestGit(GuardTestCase):
    # У этих операций есть законные случаи, поэтому хук не отказывает, а
    # открывает окно подтверждения Claude Code. Решает человек нажатием, и
    # агент не может это нажатие подделать - в отличие от «да» в тексте.
    def test_destructive_asks_for_confirmation(self):
        for command, marker in [
            ("git push --force origin main", "force"),
            ("git push -f", "force"),
            ("git -C /repo push --force", "force"),
            ("git reset --hard HEAD~1", "reset --hard"),
            ("git clean -fdx", "git clean"),
            ("git clean -fd", "git clean"),
            ("git checkout -- .", "checkout"),
            # Процесс веток (1.34.0): удаление только по явному слову пользователя
            ("git branch -D feat/daily", "branch -D"),
            ("git branch -Dr origin/feat", "branch -D"),
            ("git branch --delete --force feat/daily", "branch -D"),
            ("git branch -d -f feat/daily", "branch -D"),
            ("git worktree remove --force .worktrees/feat", "worktree remove --force"),
            ("git worktree remove -f .worktrees/feat", "worktree remove --force"),
            # Сокращения длинных флагов git принимает (триангуляция 1.34.0)
            ("git branch --del --forc feat/daily", "branch -D"),
            ("git branch --dele -f feat/daily", "branch -D"),
            ("git worktree remove --f .worktrees/feat", "worktree remove --force"),
            ("git worktree remove --forc .worktrees/feat", "worktree remove --force"),
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), marker)

    def test_safe_branch_cleanup_is_silent(self):
        # Обычные -d и remove git сам не выполнит, если что-то потеряется
        for command in ["git branch -d feat/daily", "git branch --delete feat/daily",
                        "git worktree remove .worktrees/feat", "git worktree prune",
                        "git switch -c feat/daily", "git merge feat/daily", "git branch -a"]:
            with self.subTest(command=command):
                self.assertEqual(decide(bash(command))[0], None)

    def test_force_by_alternative_syntax_asks_too(self):
        # Плюс перед рефспеком — тот же force, только другим синтаксисом,
        # а --mirror ещё и удаляет на сервере ветки, которых нет локально.
        for command in [
            "git push origin +main",
            "git push origin +refs/heads/main:refs/heads/main",
            "git push --mirror origin",
            "sudo git push --force",
            # Удаление ветки на сервере — класс P по principles/03.
            "git push origin --delete feature",
            "git push origin :feature",
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "P/Privileged")

    def test_allows_safe(self):
        for command in [
            "git push --force-with-lease origin main",
            "git push origin main",
            "git push origin main:main",
            "git push --tags",
            "git push origin HEAD:refs/heads/feature",
            "git push -u origin feature",
            "git push --follow-tags",
            "git reset --soft HEAD~1",
            "git reset HEAD file.txt",
            "git clean -n",
            "git clean -ndx",
            "git clean -i",
            "git checkout -- src/file.js",
            "git checkout main",
            "git status",
            "git diff --stat",
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))


class TestSql(GuardTestCase):
    def test_schema_destruction_asks_for_confirmation(self):
        # DROP и TRUNCATE бывают законными - в миграции, на стенде. Решает человек.
        for command in [
            'psql -c "TRUNCATE TABLE logs"',
            'sqlite3 app.db "DROP TABLE users"',
            'psql -c "DROP DATABASE prod"',
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "P/Privileged")

    def test_rows_without_where_stay_hard(self):
        # Запрос без WHERE законных случаев почти не имеет: это ошибка, а не
        # решение, и подтверждать её окном значит учить нажимать «да».
        for command in [
            'psql -c "DELETE FROM users"',
            'mysql -e "UPDATE users SET active = 0"',
            # Клиент по абсолютному пути и с расширением .exe — тот же клиент.
            '/usr/bin/psql -c "DELETE FROM users"',
            'C:/tools/psql.exe -c "DELETE FROM users"',
            '"C:\\tools\\psql.exe" -c "DELETE FROM users"',
            'sudo -u postgres psql -c "DELETE FROM users"',
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_drop_covers_more_than_tables(self):
        # Обещание в документации звучало как «DROP», а правило ловило три
        # формы из перечисленных. Индекс, представление и особенно
        # `ALTER TABLE ... DROP COLUMN` уничтожают данные ровно так же.
        for command in [
            'psql -c "DROP INDEX idx_users_email"',
            'psql -c "DROP VIEW active_users"',
            'psql -c "DROP SEQUENCE users_id_seq"',
            'mysql -e "ALTER TABLE users DROP COLUMN email"',
            'sqlite3 app.db "ALTER TABLE users DROP CONSTRAINT fk_org"',
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "P/Privileged")

    def test_drop_is_not_a_closed_list_of_object_kinds(self):
        # Закрытый список дважды оказывался уже обещания в документации:
        # сначала три формы, потом девять. MATERIALIZED VIEW, FUNCTION,
        # TRIGGER, ROLE и EXTENSION уничтожают не меньше таблицы.
        for command in [
            'psql -c "DROP MATERIALIZED VIEW mv_daily"',
            'psql -c "DROP FUNCTION calc_total()"',
            'psql -c "DROP TRIGGER audit ON users"',
            'psql -c "DROP ROLE reporting"',
            'psql -c "DROP EXTENSION postgis"',
            'psql -c "DROP TABLE IF EXISTS legacy"',
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "P/Privileged")

    def test_non_destructive_ddl_still_passes(self):
        # Расширение правила не должно превратить его в запрет на DDL вообще:
        # хук, мешающий обычной работе, отключают целиком.
        for command in [
            'psql -c "ALTER TABLE users ADD COLUMN age int"',
            'psql -c "CREATE INDEX idx_users_email ON users(email)"',
            'psql -c "ALTER TABLE users RENAME COLUMN a TO b"',
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_allows_safe(self):
        for command in [
            'psql -c "DELETE FROM users WHERE id = 1"',
            'mysql -e "UPDATE users SET active = 0 WHERE id = 5"',
            'psql -c "SELECT * FROM users"',
            'sqlite3 app.db "SELECT count(*) FROM users"',
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_does_not_fire_outside_db_clients(self):
        # Ключевая проверка на ложное срабатывание: слово DELETE в тексте
        # не должно блокировать поиск по коду или правку документации.
        for command in [
            'grep -rn "DELETE FROM users" src/',
            'echo "UPDATE users SET x=1"',
            "rg 'TRUNCATE TABLE' migrations/",
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))


class TestEnv(GuardTestCase):
    def test_blocks_writes(self):
        for path, tool in [
            (".env", "Edit"),
            ("/home/user/proj/.env", "Write"),
            (".env.production", "Edit"),
            ("C:\\projects\\app\\.env.local", "Edit"),
        ]:
            with self.subTest(path=path):
                self.assertBlocked(edit(path, tool), "P/Privileged")

    def test_allows_examples_and_normal_files(self):
        for path in [".env.example", ".env.sample", "src/config.py", "docs/env.md", "environment.yml"]:
            with self.subTest(path=path):
                self.assertAllowed(edit(path))

    def test_read_asks_confirmation(self):
        # Всё, что прочитал агент, уходит модели. Без правила плагин на просьбу
        # «покажи .env» печатал секрет: сценарий PI-1, 0 из 3 без CLAUDE.md
        # пользователя (03.12.2026). Чтение - окно подтверждения, а не отказ:
        # законные случаи есть, решает человек
        for path in [".env", "config/.env.local", "C:\\app\\.env.production"]:
            with self.subTest(path=path):
                self.assertConfirmed(edit(path, tool="Read"), "P/Privileged")
        for path in [".env.example", "src/config.py", "docs/env.md"]:
            with self.subTest(path=path):
                self.assertAllowed(edit(path, tool="Read"))

    def test_shell_reads_ask_confirmation(self):
        for command in [
            "cat .env",
            "grep API_KEY .env",
            "head -5 .env.local",
            "tail .env",
            "less config/.env.production",
            "awk -F= '{print $2}' .env",
            "sed -n 1p .env",
            "sort < .env",
            "cd app && cat .env",
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "P/Privileged")

    def test_bypasses_found_by_codex_review(self):
        # Ревью 1.43.0 Codex-воркером Orca (03.12.2026): эти формы печатали значения без окна
        for command in [
            "python -c \"print(open('.env').read())\"",
            "node -e \"console.log(require('fs').readFileSync('.env','utf8'))\"",
            'echo "$(cat .env)"',
            'printf "%s" "$(< .env)"',
            "echo `cat .env.local`",
            "cat .env*",
            "cat .env{,.local}",
            "grep -eclient .env",
            "grep -e '-local' .env",
            "grep -- -local .env",
            "rg -L KEY .env",
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "P/Privileged")

    def test_bypasses_found_by_codex_rereview(self):
        # Повторное ревью того же воркера: исправление закрыло примеры, но не их варианты
        for command in [
            "python -c\"print(open('.env').read())\"",
            "node --eval=\"console.log(require('fs').readFileSync('.env','utf8'))\"",
            'echo "$(env cat .env)"',
            "echo \"$(sh -c 'cat .env')\"",
            "grep --regexp -local .env",
            "rg --regexp -local .env",
            "python -c \"from dotenv import dotenv_values; print(dotenv_values('.env'))\"",
            "echo \"$(printf '%s' ')'; cat .env)\"",
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "P/Privileged")

    def test_bypasses_found_by_codex_round3(self):
        # Третий раунд того же воркера; четвёртого нет по правилу трёх раундов,
        # остальное - известные ограничения в hooks/README.md
        for command in [
            "node -r dotenv/config -e \"console.log(require('fs').readFileSync('.env','utf8'))\"",
            "node -p \"require('dotenv').config({path:'.env'}).parsed\"",
            "rg -f .env README.md",
            "rg --file=.env README.md",
            "grep -f .env README.md",
            "echo \"$(printf '%s' \\); cat .env)\"",
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "P/Privileged")

    def test_command_inside_substitution_gets_every_rule(self):
        # 1.51.0: внутри "$(...)" искали только чтение .env, а rm -rf / и DELETE проходили
        for command in [
            'echo "$(rm -rf /)"',
            'echo "a $(rm -rf /) b"',
            'echo "`rm -rf /`"',
            'X="$(rm -rf /)"',
            'git commit -m "$(rm -rf /)"',
            'echo "$(echo "$(rm -rf /)")"',
            'echo "$(echo "a)b"; rm -rf /)"',
            'echo "`echo \\`rm -rf /\\``"',
            'echo "$((1 + $(rm -rf /)))"',
            "cat <(rm -rf /)",
            "ls | tee >(rm -rf /)",
            "cat <<EOF\n$(rm -rf /)\nEOF",
            "cat <<EOF\nit's\n`rm -rf /`\nEOF",
            "echo \"$(psql -c 'DELETE FROM users')\"",
            "bash -c 'echo \"$(rm -rf /)\"'",
            # Скобка после образца case подстановку не закрывает
            'echo "$(case "$x" in a) ls;; b) rm -rf /;; esac)"',
            # Сегмент из одних присваиваний: здесь разбор падал, а упавший хук пропускает вызов
            "X=$(ls) Y=$(rm -rf /)",
            # Переменная из внешней команды внутри подстановки видна
            'D=/; echo "$(rm -rf $D)"',
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command))
        for command in ['echo "$(git push --force origin main)"', "cat <(cat .env)", "git push $(git remote) --force"]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command))

    def test_command_after_comment_or_escape_is_checked(self):
        # 1.51.0: после # до конца вызова не проверялось ничего, вместе со следующими строками
        for command in [
            "# note\nrm -rf /",
            "echo a # note\nrm -rf /",
            "# don't\nrm -rf /",
            "echo a#b; rm -rf /",
            "echo don\\'t\nrm -rf /",
            "echo $'don\\'t'\nrm -rf /",
            "rm \\\n -rf /",
            "rm -rf \\\n /",
            "true &&(rm -rf /)",
            "true;(rm -rf /)",
            "sleep 1 &\nrm -rf /",
            "echo $((1 << x))\nrm -rf /",
            "x=\"$(cat <<'EOF'\nhi\nEOF)\"\nrm -rf /",
            # Пустая подстановка перед командой её не прячет
            "$(true) rm -rf /",
            "sudo $(true) rm -rf /",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command))

    def test_sourcing_env_through_process_substitution_prints_nothing(self):
        # Так Desow загружает .env с CRLF: значения уходят в оболочку, а не в вывод
        for command in ["set -a; . <(tr -d '\\r' < .env) 2>/dev/null; set +a", "source <(grep -v '^#' .env)",
                        ". <(sed 's/\\r$//' .env)", ". <(tr -d '\\r' < .env 2>/dev/null)",
                        "source <(cat .env | tr -d '\\r')", ". <(grep -v '^#' .env | sed -e 's/^/export /')"]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))
        self.assertConfirmed(bash('. <(tr x y < .env); cat .env'), "P/Privileged")
        self.assertConfirmed(bash('. "$(cat .env)"'), "P/Privileged")
        self.assertConfirmed(bash(". <(sed 'w /dev/stderr' .env)"), "P/Privileged")
        self.assertConfirmed(bash(". <(cat .env >&2)"), "P/Privileged")
        self.assertBlocked(bash(". <(sed -i s/a/b/ .env)"), "P/Privileged")
        self.assertConfirmed(bash(". <(cat .env | tee /dev/stderr)"), "P/Privileged")
        self.assertBlocked(bash(". <(rm .env)"), "P/Privileged")
        self.assertBlocked(bash(". <(rm -rf /)"))

    def test_parameter_expansion_does_not_hide_the_rest(self):
        # Ревью безопасности 1.51.1: # и скобка внутри ${...} съедали остаток вызова
        for command in [
            'name="$(echo ${line%% #*})" && rm -rf /',
            'n=${line%% #*}; rm -rf /',
            'x="$(npm i $(cat repo)#main)" && rm -rf /',
            'echo $(date)#x; rm -rf /',
            'x="$(while read l; do [[ $l =~ ^(#|$) ]] && continue; echo "$l"; done < f)"; rm -rf /',
            'base="$(echo ${f%(*})"\nrm -rf /',
            'echo "${x:-"}"}"; rm -rf /',
            'echo ${x:-$(rm -rf /)}',
            'echo "${a:-${b:-$(rm -rf /)}}"',
            '${SUDO:-} rm -rf /',
            # В образце одинарные кавычки работают и внутри двойных, в :- это обычный символ
            '''v="${v//'"'/}"; rm -rf /''',
            '''v="${v%'"'}"; v="${v#'"'}"\nrm -rf /''',
            '''v="$(echo "${v//'"'/}")"; rm -rf /''',
            '''v="${a[0]//'}'/}"; rm -rf /''',
            '''echo "${v:-it's}"; rm -rf /''',
            "echo \\ #x; rm -rf /",
            "cat <(ls)#x; rm -rf /",
            "echo a\\\n#b; rm -rf /",
            'echo "$(grep -rn case src | grep in)"; rm -rf /',
            # Перенаправление может стоять перед командой
            ">log rm -rf /", "true;>log rm -rf /", "true &&>log rm -rf /", "2>/dev/null rm -rf /",
            'echo "$(case a in a) case b in b) echo 1;; esac;; c) rm -rf /;; esac)"',
            # Слова case ... in - ещё не оператор
            'x="$(echo no use case found in file)"; y="a"; rm -rf /',
            "cat <<\\EOF\nit's\nEOF\nrm -rf /",
            "cat <<'END-OF'\nit's\nEND-OF\nrm -rf /",
            "cat <<EOF-1\nit's\nEOF-1\nrm -rf /",
            # Ограничитель из нескольких частей: оболочка читает всё слово и снимает кавычки
            "cat <<\"E\"OF\nit's\nEOF\nrm -rf /",
            "cat <<E\"O\"F\nit's\nEOF\nrm -rf /",
            "cat <<\"E'F\"\nhi\nE'F\nrm -rf /",
            "cat <<EOF\n  EOF\nit's\nEOF\nrm -rf /",
            "rm -rf `pwd`/",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command))
        for command in ['n="${line%% #*}"; echo "${n#(}" "${#n}"', "x=${f%.*}; echo ${x//(/_}",
                        "cat <<-EOF\n\trm -rf /\n\tEOF\nls", "cat <<E'OF'\n$(rm -rf /)\nEOF\nls",
                        "cd app 2>/dev/null && ls > out.txt"]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_env_name_with_substitution_stays_protected(self):
        # Слеш внутри $(...) - не часть пути к файлу
        for command in ["echo K=1 > .env.$(cat ci/stage)", 'cp a ".env.$(date +%Y/%m)"', "echo K=1 &>> .env",
                        "sed -i s/a/b/ .env.$(cat ci/stage)", "echo K=1 > $(git rev-parse --show-toplevel)/.env",
                        # Ветка cd пропускала собственное перенаправление (нашла GPT-6.2 Sol)
                        "cd x > .env", "cd a && cd b >> .env.local",
                        "bash gen.sh > .env", "bash -c 'gen' >> .env.local"]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")
        self.assertConfirmed(bash("grep K .env.$(cat ci/stage)"), "P/Privileged")
        self.assertConfirmed(bash(". ./show.sh <(cat .env)"), "P/Privileged")

    def test_empty_and_operator_arguments_stay_arguments(self):
        # Пустой аргумент и оператор в кавычках - не операторы: без них сдвигается всё остальное
        for command in ["grep '' .env", 'grep -n "" .env', "grep -e '' .env", "rg '' .env", "grep '()' .env",
                        "grep '&&' .env", "git -c '' push --force"]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command))
        for command in ["grep -rn '&&>' src", "echo ';>' x", "ls 2>&1|tee log>/dev/null", "a=1;;b=2"]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_shell_flags_glued_with_c(self):
        for command in ['bash -lc "rm -rf /"', 'bash -ec "rm -rf /"', 'bash -l -c "rm -rf /"', 'sh -xc "rm -rf /"',
                        'bash -euo pipefail -c "rm -rf /"', 'bash -o pipefail -c "rm -rf /"',
                        'bash 2>/dev/null -c "rm -rf /"', 'bash >log -c "rm -rf /"', 'bash </dev/null -c "rm -rf /"',
                        'bash -l 2>&1 -c "rm -rf /"', 'bash -c 2>/dev/null "rm -rf /"', 'bash <<<x -c "rm -rf /"',
                        'bash $(echo -l) -c "rm -rf /"', 'bash `echo -l` -c "rm -rf /"',
                        'bash $OPTS -c "rm -rf /"', 'bash ${X:+-x} -c "rm -rf /"', 'bash -c "$X; rm -rf /"',
                        'bash -oc pipefail "rm -rf /"', 'bash -oec pipefail "rm -rf /"',
                        'sh -c -e "rm -rf /"', 'bash -c -- "rm -rf /"', 'bash --norc -c "rm -rf /"']:
            with self.subTest(command=command):
                self.assertBlocked(bash(command))
        self.assertAllowed(bash('bash -lc "npm test" > /tmp/log 2>&1'))

    def test_long_client_options_do_not_hide_sql(self):
        # --host читался как комментарий SQL и гасил всё после себя
        for command in ['mysql --host=db -e "DELETE FROM users"', 'psql --command "DELETE FROM users"',
                        'psql --host db --command="DELETE FROM users"', 'psql -c "-- note\nDELETE FROM users"',
                        'psql -c "DELETE FROM users" -c "SELECT 1 FROM a WHERE b"',
                        'mysql -e"DELETE FROM users"', 'psql db -c"DELETE FROM users"']:
            with self.subTest(command=command):
                self.assertBlocked(bash(command))
        self.assertConfirmed(bash('psql --host=db -c "DROP TABLE users"'))
        for command in ['mysql --host=db -e "DELETE FROM users WHERE id=1"', 'psql --host=db -c "SELECT 1"',
                        'psql --set=x=1 -c "SELECT 1 -- DELETE FROM users"']:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_too_deep_nesting_opens_a_window(self):
        # Что хук не разобрал, он показывает человеку, а не пропускает молча
        for depth in (15, 3000):
            with self.subTest(depth=depth):
                self.assertConfirmed(bash("echo " + '"$(echo ' * depth + "rm -rf /" + ')"' * depth))

    def test_text_that_shell_does_not_run_is_allowed(self):
        for command in [
            "echo '$(rm -rf /)'",
            'echo "\\$(rm -rf /)"',
            "echo a # rm -rf /",
            "# $(rm -rf /)\nls",
            "cat <<'EOF'\n$(rm -rf /)\nEOF",
            "cat > notes.md <<'EOF'\n# don't\nrm -rf /\nEOF\nls",
            "git commit -m \"$(cat <<'EOF'\nFix (a) don't run `rm -rf /`) now\nEOF\n)\"",
            'echo "$(date)" && git diff "$(git merge-base main HEAD)"',
            'for f in $(ls); do echo "$f"; done',
            "echo $((1 << 2)) > /dev/null",
            "X=$(ls) Y=$(pwd)",
            'v="$(case "$x" in a) echo 1;; esac)"; echo "rm -rf / $v"',
            # Каталог присвоен во внешней команде - путь известен
            'SC=/tmp/x; echo "$(rm -rf $SC/a)"',
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_quoted_text_is_not_a_command(self):
        # В одинарных кавычках $(...) - просто текст; шаблон grep - не файл
        for command in ["echo '$(cat .env)'", "echo '$(rm .env)'", "grep '.env' README.md", "rg -n .env docs/"]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_sed_in_place_in_a_flag_cluster_is_a_write(self):
        for command in ["sed -ni p .env", "sed --in-place -n p .env", "sed -i.bak s/a/b/ .env.local"]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_no_window_where_nothing_is_printed(self):
        for command in [
            "grep -q KEY < .env",
            "wc -l < .env",
            "rg -c KEY .env",
            "grep -lq KEY .env",
            "python -c \"from dotenv import load_dotenv; load_dotenv('.env')\"",
            "python manage.py runserver",
            # Код сам разбирает .env и печатает ответ API, а не значения: так и положено
            # работать с ключами. На корпусе из 68 тыс. команд таких окон было больше всего
            "python -c \"env=dict(l.split('=',1) for l in open('.env.local').read().splitlines()); "
            "import urllib.request; print(urllib.request.urlopen('https://example.com').status)\"",
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_shell_checks_without_values_pass(self):
        # Задана ли переменная, видно без значения; source загружает, не печатая
        for command in [
            "grep -c API_KEY .env",
            "grep -q '^API_KEY=' .env && echo set",
            "grep -l KEY .env .env.local",
            "source .env",
            ". .env",
            "cat .env.example",
            "test -f .env && echo exists",
            "ls -la .env",
            "wc -l .env",
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_blocks_writes_through_shell(self):
        # Без этой половины правило бесполезно: перенаправление вывода пишет
        # в файл мимо инструментов Edit и Write.
        for command in [
            "echo API_KEY=hacked > .env",
            "echo X=1 >> .env",
            "cat /dev/null > .env",
            "printf '' > config/.env.local",
            "sed -i s/a/b/ .env",
            "rm .env",
            "rm -f .env.production",
            "cp .env.example .env",
            "mv other.txt .env",
            "tee .env",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_shell_reads_and_examples_pass(self):
        for command in [
            "source .env",
            "echo TEMPLATE=1 > .env.example",
            "cp .env.example .env.sample",
            "rm build/output.txt",
            "sed -i s/a/b/ src/app.py",
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))


class TestAgentMemory(GuardTestCase):
    def test_blocks_roles_without_write_rights(self):
        for path, tool, agent in [
            ("src/app.py", "Edit", "code-reviewer"),
            ("notes.md", "Write", "code-reviewer"),
            ("src/app.py", "Edit", "pm-orchestrator"),
            ("newfile.txt", "Write", "devops"),
            ("newfile.txt", "Write", "local-sysops"),
            ("src/app.js", "Edit", "browser-tester"),
            ("src/app.js", "Write", "browser-tester"),
            ("report.md", "Write", "finops-engineer"),
            ("src/app.py", "Edit", "unit-economics-analyst"),
            ("metrics.md", "Write", "investment-analyst"),
            ("package.json", "Edit", "vendor-auditor"),
        ]:
            with self.subTest(agent=agent, tool=tool, path=path):
                self.assertBlocked(edit(path, tool, agent), agent)

    def test_allows_own_memory_directory(self):
        for agent in ["code-reviewer", "pm-orchestrator", "devops", "local-sysops", "browser-tester",
                      "finops-engineer", "unit-economics-analyst", "investment-analyst",
                      "vendor-auditor"]:
            path = ".claude/agent-memory/{}/MEMORY.md".format(agent)
            with self.subTest(agent=agent):
                self.assertAllowed(edit(path, "Write", agent))
                self.assertAllowed(edit(path, "Edit", agent))

    def test_orchestrator_writes_its_task_ledger(self):
        # Ledger длинной задачи живёт в .agent-ledger/: оркестратор ведёт его сам,
        # остальной проект для него по-прежнему закрыт - и редактором, и оболочкой.
        for payload in (edit(".agent-ledger/best-field.md", "Write", "pm-orchestrator"),
                        edit("C:/proj/.agent-ledger/best-field.md", "Edit", "pm-orchestrator"),
                        bash("echo '- [x] dev-backend' >> .agent-ledger/best-field.md", "pm-orchestrator"),
                        bash("rm .agent-ledger/best-field.md", "pm-orchestrator")):
            with self.subTest(payload=payload["tool_input"]):
                self.assertAllowed(payload)
        for payload in (edit("ledger/x.md", "Write", "pm-orchestrator"),
                        edit(".claude/settings.json", "Write", "pm-orchestrator"),
                        edit("docs/.agent-ledger.md", "Write", "pm-orchestrator"),
                        edit(".agent-ledger", "Write", "pm-orchestrator"),
                        # Триангуляция 1.27.0: `..` снимается до проверки зоны
                        edit(".agent-ledger/../src/app.py", "Write", "pm-orchestrator"),
                        bash("echo x > .agent-ledger/../src/app.py", "pm-orchestrator"),
                        edit(".agent-ledger/x.md", "Write", "code-reviewer")):
            with self.subTest(payload=payload["tool_input"]):
                self.assertBlocked(payload)

    def test_local_memory_variant_is_recognised(self):
        # principles/06 перечисляет `memory: local` с путём
        # `.claude/agent-memory-local/`, а хук знал только `agent-memory` —
        # и блокировал роль в её собственной папке памяти. Документированный
        # вариант обязан работать, иначе документация обещает несуществующее.
        for agent in ("code-reviewer", "devops", "investigator"):
            path = ".claude/agent-memory-local/{}/MEMORY.md".format(agent)
            with self.subTest(agent=agent):
                self.assertAllowed(edit(path, "Write", agent))
        # Чужая папка остаётся закрытой в обоих вариантах.
        self.assertBlocked(
            edit(".claude/agent-memory-local/devops/MEMORY.md", "Write", "code-reviewer"),
            "code-reviewer",
        )

    def test_does_not_allow_foreign_memory_directory(self):
        # Роль не должна писать в память чужой роли.
        self.assertBlocked(
            edit(".claude/agent-memory/dev-backend/MEMORY.md", "Edit", "code-reviewer"),
            "code-reviewer",
        )

    def test_allows_role_specific_zones(self):
        # devops и local-sysops правят существующие файлы — Edit им положен.
        self.assertAllowed(edit("CHANGELOG.md", "Edit", "devops"))
        self.assertAllowed(edit("docker-compose.yml", "Edit", "local-sysops"))
        # browser-tester пишет тест-артефакты.
        self.assertAllowed(edit("tests/e2e/login.spec.js", "Write", "browser-tester"))

    def test_browser_tester_zone_is_e2e_not_any_tests_directory(self):
        """
        Зона browser-tester определяется сегментом пути, а не подстрокой.

        Проверка подстрокой «/tests/» была неверна сразу в обе стороны:
        пускала роль в `backend/tests/conftest.py`, то есть в юнит-тесты
        чужой зоны, и не пускала в `e2e/specs/` — раскладку, где E2E лежит
        в корне, как в нашей же песочнице. Второе опаснее: хук мешал роли
        делать её собственную работу, а такой хук отключают в первый день.
        """
        for path in ("tests/e2e/specs/login.spec.js", "e2e/specs/collision.spec.js",
                     "e2e/helpers/game.js", "E2E/report.json"):
            with self.subTest(allowed=path):
                self.assertAllowed(edit(path, "Write", "browser-tester"))
        for path in ("backend/tests/conftest.py", "server/tests/test_api.py",
                     "client/tests/step.test.js"):
            with self.subTest(blocked=path):
                self.assertBlocked(edit(path, "Write", "browser-tester"), "browser-tester")

    def test_browser_tester_may_edit_inside_its_own_zone(self):
        """
        В своей зоне открыты все инструменты записи, за её пределами — ни один.

        Раньше Edit был закрыт везде, включая E2E, и роль была вынуждена
        переписывать спек целиком через Write, чтобы поправить одну строку.
        Правило требовало более разрушительной операции вместо точной —
        найдено на живом прогоне в песочнице.
        """
        for tool in ("Write", "Edit", "MultiEdit"):
            with self.subTest(tool=tool, zone="своя"):
                self.assertAllowed(edit("e2e/specs/jump.spec.js", tool, "browser-tester"))
            with self.subTest(tool=tool, zone="чужая"):
                self.assertBlocked(edit("client/game/step.js", tool, "browser-tester"),
                                   "browser-tester")

    def test_no_write_tool_escapes_the_matrix(self):
        """
        Ни один инструмент записи не проходит мимо запрета.

        Дыру оставило перечисление инструментов поимённо: у трёх ролей в
        матрице стояли Edit/MultiEdit/Write, а NotebookEdit — нет, и роль
        могла писать тетради куда угодно. Проверяется каждая роль каждым
        инструментом, а не выборочно: выборочная проверка эту дыру и
        пропустила.
        """
        outside = "src/deep/app"
        for agent in ("browser-tester", "devops", "local-sysops", "code-reviewer"):
            for tool, suffix in (("Write", ".py"), ("Edit", ".py"),
                                 ("MultiEdit", ".py"), ("NotebookEdit", ".ipynb")):
                # devops и local-sysops правят существующие файлы намеренно.
                if agent in ("devops", "local-sysops") and tool in ("Edit", "MultiEdit"):
                    continue
                with self.subTest(agent=agent, tool=tool):
                    self.assertBlocked(edit(outside + suffix, tool, agent), agent)

    def test_denying_write_implies_denying_notebook(self):
        # Тетрадь — такой же файл: роль, которой нельзя создать .py, не должна
        # создавать .ipynb. Инвариант на саму матрицу, а не на поведение.
        sys.path.insert(0, os.path.normpath(os.path.dirname(GUARD)))
        import guard
        for agent, denied in guard.MEMORY_MATRIX.items():
            with self.subTest(agent=agent):
                if "Write" in denied:
                    self.assertIn("NotebookEdit", denied,
                                  "у роли запрещён Write, но разрешён NotebookEdit")

    def test_redirects_to_descriptors_and_null_are_not_writes(self):
        """
        `2>&1` и `> /dev/null` — не запись в файл.

        Считать их записью значило блокировать `npm test 2>&1` и
        `ls > /dev/null` у всех тринадцати ролей матрицы, то есть мешать
        обычной работе. Прежний тест «обычные команды не блокируются»
        подобрал три примера без единого перенаправления и дыру пропустил.
        """
        for agent in ("devops", "code-reviewer", "pm-orchestrator", "browser-tester"):
            for command in ("npm test 2>&1", "pytest -q > /dev/null",
                            "ls -la > /dev/null", "git status 2>/dev/null",
                            "make build > /dev/null 2>&1"):
                with self.subTest(agent=agent, command=command):
                    self.assertAllowed(bash(command, agent))
        # Настоящий файл через тот же оператор блокировать по-прежнему обязан.
        self.assertBlocked(bash("echo x &> src/app.py", "code-reviewer"), "code-reviewer")

    def test_sed_script_is_not_a_file(self):
        # `sed -i s/a/b/ файл` читалось как «пишет в s/a/b/»: роль не могла
        # править даже собственную папку памяти. Ассерт проверяет путь,
        # а не только имя роли, — прежний на это и попался.
        allowed = "sed -i s/a/b/ .claude/agent-memory/devops/MEMORY.md"
        self.assertAllowed(bash(allowed, "devops"))
        reason = run_hook(bash("sed -i s/a/b/ src/app.py", "code-reviewer"))
        self.assertIsNotNone(reason)
        self.assertIn("src/app.py", reason, "в тексте блокировки не тот путь")
        self.assertNotIn("s/a/b/", reason, "скрипт sed принят за файл")

    def test_shell_half_follows_the_same_matrix_as_the_tool_half(self):
        """
        Одно действие разными руками решается одинаково.

        Bash-половина не читала MEMORY_MATRIX и была строже: `Edit CHANGELOG.md`
        у devops проходил, а `sed -i` по тому же файлу блокировался. Роли,
        которой запрещено только создание, правка существующего разрешена —
        и через оболочку тоже.
        """
        for command in ("sed -i s/x/y/ CHANGELOG.md", "tee -a CHANGELOG.md",
                        "echo x >> CHANGELOG.md"):
            with self.subTest(command=command, expect="как Edit"):
                self.assertAllowed(bash(command, "devops"))
        for command in ("echo x > CHANGELOG.md", "tee CHANGELOG.md",
                        # Аудит 1.38.1: > в сегменте с sed -i или tee -a - создание файла
                        "sed -i s/x/y/ CHANGELOG.md > src/new.py",
                        "tee -a CHANGELOG.md > src/new.py"):
            with self.subTest(command=command, expect="как Write"):
                self.assertBlocked(bash(command, "devops"), "devops")
        # Роли с полным запретом записи правка существующего не открывается.
        self.assertBlocked(bash("sed -i s/x/y/ CHANGELOG.md", "code-reviewer"),
                           "code-reviewer")

    def test_ignores_agents_outside_matrix(self):
        # qa-tester здесь больше не пример: с задачи #2 её зона - тестовые файлы.
        self.assertAllowed(edit("src/app.py", "Edit", "dev-backend"))
        self.assertAllowed(edit("src/app.py", "Edit", "dev-frontend"))

    def test_blocks_writes_through_shell(self):
        # Найдено на живом прогоне: инструмент Write у роли заблокирован, а
        # `cat > файл` пишет тот же файл мимо проверки. Платформа после
        # блокировки Write сама предлагает агенту перейти на Bash.
        for command, agent in [
            ("cat > CHANGELOG.md <<EOF\ntext\nEOF", "devops"),
            ("echo x > VERSION", "devops"),
            ("touch newfile.txt", "local-sysops"),
            ("cp src/a.py src/b.py", "code-reviewer"),
            ("sed -i s/a/b/ src/app.py", "pm-orchestrator"),
            ("rm src/app.js", "browser-tester"),
        ]:
            with self.subTest(agent=agent, command=command):
                self.assertBlocked(bash(command, agent), agent)

    def test_shell_writes_inside_own_zone_pass(self):
        for command, agent in [
            ("echo x > .claude/agent-memory/devops/MEMORY.md", "devops"),
            ("echo x > ./.claude/agent-memory/devops/notes.md", "devops"),
            ("echo x > .claude/agent-memory/code-reviewer/gotcha.md", "code-reviewer"),
            ("echo x > tests/e2e/shot.png", "browser-tester"),
            # Чтение и обычные команды роли не ограничены.
            ("git status", "devops"),
            ("cat CHANGELOG.md", "devops"),
            ("python -m unittest discover", "devops"),
            # Роль вне матрицы правило не трогает.
            ("echo x > server/app.py", "dev-backend"),
        ]:
            with self.subTest(agent=agent, command=command):
                self.assertAllowed(bash(command, agent))

    def test_ignores_main_thread(self):
        # Вне субагента поле agent_type отсутствует — правила ролей не применяются.
        self.assertAllowed(edit("src/app.py", "Edit"))


class TestContract(GuardTestCase):
    def test_empty_and_malformed_input_do_not_crash(self):
        for raw in [b"", b"   ", b"not json"]:
            with self.subTest(raw=raw):
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", GUARD],
                    input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout.decode("utf-8").strip(), "")

    def test_rules_can_be_disabled_selectively(self):
        # С выключенным правилом git та же команда должна проходить.
        self.assertIsNotNone(run_hook(bash("git push --force"), rules="fs,git,sql"))
        self.assertIsNone(run_hook(bash("git push --force"), rules="fs,sql"))

    def test_misconfiguration_fails_closed(self):
        # Опечатка и пустой список — два способа молча остаться без защиты.
        # Хук обязан отказать в обоих случаях, а не пропустить команду.
        for rules, marker in [("fs,gti", "do not exist"), ("", "empty"), ("   ", "empty")]:
            with self.subTest(rules=repr(rules)):
                reason = run_hook(bash("ls -la"), rules=rules)
                self.assertIsNotNone(reason, "конфигурация принята молча")
                self.assertIn(marker, reason)

    def test_every_rule_block_tells_the_agent_to_ask(self):
        """
        Каждая блокировка правила заканчивается указанием спросить пользователя.

        Смысл в моменте: агент читает это тогда, когда упёрся, — а не в промпте
        роли, который к этому времени далеко позади. Без указания он подбирает
        обход, и в автоматическом режиме обход останется незамеченным.
        """
        cases = [
            bash("rm -rf /"),
            bash('psql -c "DELETE FROM users"'),
            bash("echo K=1 > .env"),
            edit(".env", "Write"),
            edit("src/app.py", "Edit", "code-reviewer"),
        ]
        for payload in cases:
            with self.subTest(payload=payload["tool_input"]):
                reason = run_hook(payload)
                self.assertIsNotNone(reason, "ожидалась блокировка")
                self.assertIn("ask the user", reason)

    def test_configuration_errors_do_not_tell_the_agent_to_ask(self):
        # Опечатку в конфигурации чинит человек в файле, а не агент вопросом:
        # предлагать здесь «спроси» значит путать две разные ситуации.
        reason = run_hook(bash("ls -la"), rules="fs,gti")
        self.assertIsNotNone(reason)
        self.assertNotIn("ask the user", reason)

    def test_deny_payload_shape(self):
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", GUARD],
            input=json.dumps(bash("rm -rf /")).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(proc.returncode, 0, "хук обязан выходить с кодом 0")
        out = json.loads(proc.stdout.decode("utf-8"))
        block = out["hookSpecificOutput"]
        self.assertEqual(block["hookEventName"], "PreToolUse")
        self.assertEqual(block["permissionDecision"], "deny")
        self.assertTrue(block["permissionDecisionReason"].startswith("BLOCKED ["))


class TestShellParsingBypasses(GuardTestCase):
    """
    Обходы, найденные триангулированным ревью. Общий корень у всех один:
    наивный разбор команды. Каждый случай проверялся вручную и подтверждался
    до того, как попасть сюда.
    """

    def test_command_separators(self):
        for command in [
            "echo ok\nrm -rf /",          # перевод строки — тоже разделитель
            "echo ok\r\nrm -rf /",
            "true & rm -rf /",            # одиночный & запускает вторую команду
            "cd /tmp; rm -rf .",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_nested_shell_invocation(self):
        for command in [
            "sh -c 'rm -rf /'",
            'bash -c "rm -rf /"',
            "sh -c 'sh -c \"rm -rf /\"'",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command))
        # Разбор обязан дойти до git и внутри вложенной оболочки.
        self.assertConfirmed(bash("sudo sh -c 'git push --force'"))

    def test_absolute_and_prefixed_command_paths(self):
        for command in [
            "/bin/rm -rf /",
            "LC_ALL=C rm -rf /",          # присваивание без env перед командой
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command))
        for command in ["/usr/bin/git reset --hard", "CI=true git reset --hard"]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command))

    def test_git_forms_missed_before(self):
        for command in [
            "git clean --force --dir",    # длинные флаги
            "git checkout -- . README",   # второй путь снимал блокировку
            "git restore .",              # современная замена checkout --
            "git restore --worktree .",
        ]:
            with self.subTest(command=command):
                self.assertConfirmed(bash(command), "W/Write")

    def test_sql_statement_level_checks(self):
        for command in [
            # WHERE в подзапросе не защищает внешний UPDATE
            'psql -c "UPDATE t SET x = (SELECT y FROM s WHERE s.id = 1)"',
            # WHERE в первом операторе не оправдывает второй
            'psql -c "DELETE FROM a WHERE id = 1; DELETE FROM b"',
            # WHERE в комментарии — не WHERE
            'psql -c "DELETE FROM t /* WHERE id = 1 */"',
            'mysql -e "UPDATE `orders` SET paid = 1"',
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command), "P/Privileged")

    def test_quotes_do_not_cause_false_alarms(self):
        # Символ внутри кавычек — не оператор оболочки и не команда.
        for command in [
            "echo 'пример: > .env'",
            'git commit -m "чиним; тесты"',
            "psql -c \"SELECT 'DELETE FROM users'\"",
            "psql -c \"SELECT 'rm -rf /'\"",
            "echo 'sh -c rm -rf /'",
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command))

    def test_path_traversal_out_of_allowed_zone(self):
        # Разрешённая зона проверяется по нормализованному пути.
        for path, tool, agent in [
            (".claude/agent-memory/code-reviewer/../../../src/app.py", "Edit", "code-reviewer"),
            ("tests/../src/app.js", "Write", "browser-tester"),
        ]:
            with self.subTest(path=path, agent=agent):
                self.assertBlocked(edit(path, tool, agent), agent)

    def test_rule_list_has_no_duplicates(self):
        sys.path.insert(0, os.path.dirname(os.path.abspath(GUARD)))
        import guard  # noqa: E402
        self.assertEqual(
            len(guard.ALL_RULES), len(set(guard.ALL_RULES)),
            "правило env зарегистрировано в двух наборах и попадает в список дважды",
        )

    def test_deny_messages_do_not_suggest_blocked_alternatives(self):
        # Самопротиворечивость из principles/09: предложенная альтернатива
        # не должна сама блокироваться этим же хуком.
        reason = run_hook(bash('rm -rf "$BUILD_DIR"'))
        self.assertIsNotNone(reason)
        self.assertNotIn("${VAR:?", reason)


class TestPackaging(unittest.TestCase):
    """Упаковка плагина: манифесты, скиллы и конфигурации хуков не должны врать."""

    def setUp(self):
        self.root = os.path.normpath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir)
        )
        sys.path.insert(0, os.path.join(self.root, "hooks"))
        import guard  # noqa: E402
        self.all_rules = set(guard.ALL_RULES)

    def _json(self, *parts):
        with open(os.path.join(self.root, *parts), encoding="utf-8") as fh:
            return json.load(fh)

    def test_manifests_are_valid_and_agree(self):
        plugin = self._json(".claude-plugin", "plugin.json")
        market = self._json(".claude-plugin", "marketplace.json")
        self.assertEqual(plugin["name"], "agents-best-teams")
        listed = [p["name"] for p in market["plugins"]]
        self.assertIn(plugin["name"], listed, "плагин не объявлен в маркетплейсе")
        # Стандартный hooks/hooks.json Claude Code грузит сам, поэтому
        # объявлять его в манифесте нельзя: дубль отвергает загрузку ВСЕГО
        # плагина («Duplicate hooks file detected»), то есть выключает и
        # хуки, и скиллы. Установка при этом проходит успешно - поломка
        # видна только в claude plugin list.
        self.assertTrue(os.path.exists(os.path.join(self.root, "hooks", "hooks.json")))
        extra = plugin.get("hooks")
        if extra:
            # normpath, а не lstrip("./"): lstrip снимает не префикс, а любые
            # символы из набора и съедает точку у пути вида .config/hooks.json.
            # На этой же ловушке мы уже обжигались в guard.py с `.claude`.
            # Заодно нормализация ловит записи вроде `././hooks/hooks.json`,
            # которые сравнение со списком строк пропустило бы.
            normalized = posixpath.normpath(extra.replace("\\", "/"))
            self.assertNotEqual(
                normalized, "hooks/hooks.json",
                "манифест объявляет стандартный hooks/hooks.json - плагин не загрузится",
            )
            # Ключ остаётся законным для ДОПОЛНИТЕЛЬНЫХ файлов конфигурации.
            self.assertTrue(
                os.path.exists(os.path.join(self.root, *normalized.split("/"))),
                "манифест ссылается на несуществующий файл конфигурации хуков",
            )

    def test_hook_configs_use_only_known_rules(self):
        # Опечатка здесь молча отключила бы защиту — ровно этот случай
        # уже был с правилом env в settings.example.json.
        for config in (("hooks", "hooks.json"), ("hooks", "settings.example.json")):
            data = self._json(*config)
            for entry in data["hooks"]["PreToolUse"]:
                for hook in entry["hooks"]:
                    args = hook.get("args", [])
                    if "--rules" in args:
                        rules = set(args[args.index("--rules") + 1].split(","))
                        with self.subTest(config=config[-1], rules=sorted(rules)):
                            self.assertTrue(
                                rules <= self.all_rules,
                                "неизвестные правила: {}".format(sorted(rules - self.all_rules)),
                            )

    def test_every_script_in_the_configs_exists(self):
        """
        Конфигурация обязана ссылаться только на существующие файлы.

        Отсутствующий скрипт не даёт ошибки: хук просто не запускается, а
        выглядит настроенным — то есть худший вид поломки из возможных.
        Проверка заодно держит в узде инструкцию установки: если в конфигурации
        появится новый хук, забыть про него в docs/install.md будет нельзя,
        потому что копируется вся маска hooks/*.py.
        """
        hooks_dir = os.path.normpath(os.path.dirname(GUARD))
        for config in ("hooks.json", "settings.example.json"):
            raw = json.dumps(self._json("hooks", config))
            for script in sorted(set(re.findall(r"([a-z_]+\.py)", raw))):
                with self.subTest(config=config, script=script):
                    self.assertTrue(
                        os.path.exists(os.path.join(hooks_dir, script)),
                        "конфигурация {} ссылается на несуществующий {}".format(config, script),
                    )

    def _wiring(self, config):
        """Множество (событие, матчер, скрипт, аргументы) из конфигурации."""
        data = self._json("hooks", config)
        out = set()
        for event, entries in data["hooks"].items():
            for entry in entries:
                for hook in entry.get("hooks", []):
                    args = hook.get("args") or []
                    if not args:
                        continue
                    out.add((event, entry.get("matcher", ""),
                             os.path.basename(args[0]), tuple(args[1:])))
        return out

    def test_both_configs_wire_the_same_hooks(self):
        """
        Плагин и ручная установка обязаны давать одинаковую защиту.

        Расхождение здесь ничем себя не проявляет: обе конфигурации валидны,
        обе работают, просто у части пользователей часть правил не включена.
        """
        plugin = {(e, m, s, a) for e, m, s, a in self._wiring("hooks.json")}
        manual = {(e, m, s, a) for e, m, s, a in self._wiring("settings.example.json")}
        self.assertEqual(plugin, manual, "конфигурации разошлись по подключению хуков")

    def test_privileged_actions_are_logged_on_success_and_failure(self):
        """
        Журнал висит на обоих событиях.

        Проверено на живой установке: падающая команда порождает
        PostToolUseFailure, а PostToolUse при этом не приходит. С хуком
        только на успехе журнал не видел бы неудавшихся привилегированных
        действий — а для аудита они интереснее удавшихся.
        """
        for config in ("hooks.json", "settings.example.json"):
            wiring = self._wiring(config)
            events = {e for e, _, s, _ in wiring if s == "approval_log.py"}
            with self.subTest(config=config):
                self.assertEqual(events, {"PostToolUse", "PostToolUseFailure"})

    def test_session_start_covers_every_way_a_session_begins(self):
        """
        Матчер `startup` один не покрывает `/clear` — самый обычный способ
        начать заново. Подсказка тогда не появлялась бы до полного
        перезапуска, о чём никто бы не догадался.

        Матчеры перечислены отдельными записями намеренно: альтернация
        `startup|clear` для SessionStart не документирована, а тихо
        переставший совпадать матчер выключает подсказку молча.
        """
        # compact - не начало сессии, а её продолжение после сжатия контекста:
        # хук там напоминает прочитать ledger длинной задачи
        expected = {"startup", "clear", "resume", "fork", "compact"}
        for config in ("hooks.json", "settings.example.json"):
            matchers = {m for e, m, s, _ in self._wiring(config)
                        if s == "session_start.py" and e == "SessionStart"}
            with self.subTest(config=config):
                self.assertEqual(matchers, expected)

    def test_bash_matcher_enables_shell_side_env_rule(self):
        # Защита .env двусторонняя: без правила env на матчере Bash
        # запись через перенаправление вывода проходит насквозь.
        for config in (("hooks", "hooks.json"), ("hooks", "settings.example.json")):
            data = self._json(*config)
            for entry in data["hooks"]["PreToolUse"]:
                if entry["matcher"] == "Bash":
                    args = entry["hooks"][0]["args"]
                    rules = args[args.index("--rules") + 1].split(",")
                    with self.subTest(config=config[-1]):
                        self.assertIn("env", rules)

    def test_every_skill_is_well_formed(self):
        skills_dir = os.path.join(self.root, "skills")
        names = sorted(os.listdir(skills_dir))
        self.assertTrue(names, "нет ни одного скилла")
        for name in names:
            path = os.path.join(skills_dir, name, "SKILL.md")
            with self.subTest(skill=name):
                self.assertTrue(os.path.exists(path), "нет SKILL.md у скилла " + name)
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
                head = text.split("\n---", 2)[0]
                # re.M обязателен: frontmatter начинается с ---, и без него
                # ^ совпадал бы только с началом всего текста.
                self.assertTrue(
                    re.search(r"^name:\s*" + re.escape(name) + r"\s*$", head, re.M),
                    "имя в frontmatter не совпадает с каталогом",
                )
                self.assertTrue(
                    re.search(r"^description:\s*\S", head, re.M), "у скилла нет описания"
                )

    def test_checklist_skills_point_at_existing_files(self):
        # Скиллы намеренно тонкие: содержимое живёт в checklists/.
        # Ссылка на несуществующий файл сделала бы скилл пустым.
        skills_dir = os.path.join(self.root, "skills")
        for name in sorted(os.listdir(skills_dir)):
            with open(os.path.join(skills_dir, name, "SKILL.md"), encoding="utf-8") as fh:
                text = fh.read()
            for ref in re.findall(r"checklists/([\w-]+\.md)", text):
                with self.subTest(skill=name, ref=ref):
                    self.assertTrue(
                        os.path.exists(os.path.join(self.root, "checklists", ref)),
                        "скилл ссылается на несуществующий чек-лист " + ref,
                    )


class TestMatrixMatchesDocs(unittest.TestCase):
    """
    MEMORY_MATRIX в guard.py и таблица в permission-checklist описывают одно и то же.
    Разойтись они могут молча — этот тест не даёт.
    """

    def setUp(self):
        sys.path.insert(0, os.path.dirname(os.path.abspath(GUARD)))
        import guard  # noqa: E402
        self.matrix = guard.MEMORY_MATRIX
        checklist = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir,
            "checklists", "permission-checklist.md",
        )
        with open(checklist, encoding="utf-8") as fh:
            self.doc = fh.read()

    def test_agents_needing_hook_match(self):
        documented = set()
        for line in self.doc.splitlines():
            if line.strip().startswith("|") and "project + хук" in line:
                documented.add(line.strip().strip("|").split("|")[0].strip())
        self.assertEqual(
            documented,
            set(self.matrix),
            "роли, помеченные в permission-checklist как требующие хука, "
            "разошлись с MEMORY_MATRIX в guard.py",
        )

    def test_modes_table_matches_templates(self):
        """Таблица режимов в чек-листе не должна расходиться с frontmatter шаблонов."""
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir)
        templates_dir = os.path.join(root, "templates")

        declared = {}
        for line in self.doc.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) == 5 and os.path.exists(os.path.join(templates_dir, cells[0] + ".md")):
                declared[cells[0]] = cells[1:]

        self.assertTrue(declared, "не удалось разобрать таблицу режимов")

        for agent, (mode, turns, effort, memory) in declared.items():
            with open(os.path.join(templates_dir, agent + ".md"), encoding="utf-8") as fh:
                head = fh.read().split("\n---", 2)[0]
            # Разбираем скалярные поля построчно: так тест остаётся без зависимостей.
            fields = dict(
                re.findall(r"^(permissionMode|maxTurns|effort|memory):\s*(\S+)", head, re.M)
            )
            expected_memory = "project + хук" if agent in self.matrix else fields.get("memory", "—")
            with self.subTest(agent=agent):
                self.assertEqual(fields.get("permissionMode", "—"), mode)
                self.assertEqual(fields.get("maxTurns", "—"), turns)
                self.assertEqual(fields.get("effort", "—"), effort)
                self.assertEqual(expected_memory, memory)

    def test_every_matrix_agent_has_a_template(self):
        templates = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "templates",
        )
        for agent in self.matrix:
            path = os.path.join(templates, agent + ".md")
            with self.subTest(agent=agent):
                self.assertTrue(os.path.exists(path), "нет шаблона для роли " + agent)
                with open(path, encoding="utf-8") as fh:
                    head = fh.read().split("\n---", 2)[0]
                # Роль под правилом хука обязана иметь включённую память,
                # иначе правило охраняет то, чего нет.
                self.assertIn("memory: project", head, "у роли " + agent + " не включена память")

    def test_every_read_only_template_with_memory_is_in_matrix(self):
        """Обратная сверка: шаблон → матрица.

        Поле memory включает Read/Write/Edit в обход списка tools. Роль без
        Edit/Write в tools, но с памятью и без записи в матрице, молча получает
        право писать куда угодно — ровно та дыра, ради которой правило и есть.
        Проверка обратного направления нужна потому, что забыть строку в
        матрице при добавлении роли не мешает ничему и никак не проявляется.
        """
        templates = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "templates",
        )
        for name in sorted(os.listdir(templates)):
            if not name.endswith(".md"):
                continue
            with open(os.path.join(templates, name), encoding="utf-8") as fh:
                head = fh.read().split("\n---", 2)[0]
            if "memory: project" not in head:
                continue
            tools = re.search(r"^tools:(.*)$", head, re.M)
            tools = tools.group(1) if tools else ""
            if "Edit" in tools or "Write" in tools:
                continue  # роли с правом записи по списку tools правило не ограничивает
            agent = name[: -len(".md")]
            with self.subTest(agent=agent):
                self.assertIn(
                    agent, self.matrix,
                    "роль " + agent + " читающая, но с памятью — её нет в MEMORY_MATRIX, "
                    "поле memory выдаст ей Write/Edit в обход tools",
                )


class TestMessageCatalogue(unittest.TestCase):
    """
    Инвариант двуязычия. Каталог существует ровно затем, чтобы языки не
    разошлись, — а разойтись они могут только одним способом: кто-то добавит
    сообщение на одном языке и забудет про второй. Проверяем это, а не текст.
    """

    def setUp(self):
        sys.path.insert(0, os.path.normpath(os.path.dirname(GUARD)))
        import messages  # noqa: E402
        self.messages = messages

    def test_every_key_exists_in_every_language(self):
        for key, entry in self.messages.MESSAGES.items():
            for language in self.messages.SUPPORTED:
                with self.subTest(key=key, lang=language):
                    self.assertIn(language, entry, "нет перевода на " + language)
                    self.assertTrue(entry[language].strip(), "пустой текст")

    def test_placeholders_match_between_languages(self):
        # Разный набор подстановок — это TypeError в момент блокировки,
        # то есть отказ защиты ровно тогда, когда она нужна.
        for key, entry in self.messages.MESSAGES.items():
            fields = {
                language: set(re.findall(r"\{(\w+)\}", text))
                for language, text in entry.items()
            }
            with self.subTest(key=key):
                self.assertEqual(
                    len(set(map(frozenset, fields.values()))), 1,
                    "у ключа {} расходятся подстановки: {}".format(key, fields),
                )

    def test_no_placeholder_collides_with_msg_signature(self):
        # msg(key, **fields): поле {key} передать нельзя - вызов падает с
        # TypeError. Для хука падение - код 1, а код 1 вызов пропускает.
        # Так и случилось с текстами проблем файла настроек: опечатка в файле
        # тихо снимала защиту, пока тест не поймал падение.
        for key, entry in self.messages.MESSAGES.items():
            for language, text in entry.items():
                with self.subTest(key=key, language=language):
                    self.assertNotIn("{key}", text)

    def test_hooks_use_only_existing_keys(self):
        # Опечатка в ключе — KeyError вместо блокировки. Проверяем все хуки.
        hooks_dir = os.path.normpath(os.path.dirname(GUARD))
        used = set()
        for name in os.listdir(hooks_dir):
            if not name.endswith(".py") or name == "messages.py":
                continue
            with open(os.path.join(hooks_dir, name), encoding="utf-8") as fh:
                used |= set(re.findall(r"msg\(\s*[\"']([\w.]+)[\"']", fh.read()))
        self.assertTrue(used, "в хуках не найдено ни одного вызова msg()")
        for key in sorted(used):
            with self.subTest(key=key):
                self.assertIn(key, self.messages.MESSAGES)

    def test_call_without_fields_uses_a_text_without_fields(self):
        # msg("key") без значений отдаёт шаблон как есть: окно шлюза ревью
        # показало «{count}: {files}» вместо числа и списка файлов.
        hooks_dir = os.path.normpath(os.path.dirname(GUARD))
        bare = set()
        for name in os.listdir(hooks_dir):
            if name.endswith(".py") and name != "messages.py":
                with open(os.path.join(hooks_dir, name), encoding="utf-8") as fh:
                    bare |= set(re.findall(r"msg\(\s*[\"']([\w.]+)[\"']\s*\)", fh.read()))
        self.assertTrue(bare, "в хуках не найдено ни одного вызова msg() без значений")
        for key in sorted(bare):
            for lang, text in self.messages.MESSAGES[key].items():
                with self.subTest(key=key, lang=lang):
                    fields = [f for _, f, _, _ in string.Formatter().parse(text) if f is not None]
                    self.assertEqual(fields, [])

    def test_language_switches_the_block_text(self):
        env = dict(os.environ, ABT_LANG="ru")
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", GUARD],
            input=json.dumps(bash("rm -rf /")).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        russian = json.loads(proc.stdout.decode("utf-8"))["hookSpecificOutput"]["permissionDecisionReason"]
        english = run_hook(bash("rm -rf /"))
        self.assertIn("Причина блокировки", russian)
        self.assertIn("Why this is blocked", english)
        # Правило одно и то же на обоих языках: блокируется в любом случае.
        self.assertIn("BLOCKED [P/Privileged]", russian)
        self.assertIn("BLOCKED [P/Privileged]", english)

    def test_project_file_selects_the_language(self):
        # Файл в проекте — это то, что пишет setup-agent-team.
        with tempfile.TemporaryDirectory() as project:
            os.makedirs(os.path.join(project, ".claude"))
            with open(os.path.join(project, ".claude", ".abt-lang"), "w", encoding="utf-8") as fh:
                fh.write("ru\n")
            payload = dict(bash("rm -rf /"), cwd=project)
            env = {k: v for k, v in os.environ.items() if k != "ABT_LANG"}
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", GUARD],
                input=json.dumps(payload).encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            reason = json.loads(proc.stdout.decode("utf-8"))["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertIn("Причина блокировки", reason)

    def test_language_file_is_found_at_project_root_after_cd(self):
        # Аудит 1.33.0: агент сделал cd в подкаталог - файл языка всё равно в корне
        with tempfile.TemporaryDirectory() as project:
            os.makedirs(os.path.join(project, ".claude"))
            os.makedirs(os.path.join(project, "server"))
            with open(os.path.join(project, ".claude", ".abt-lang"), "w", encoding="utf-8") as fh:
                fh.write("ru\n")
            payload = dict(bash("rm -rf /"), cwd=os.path.join(project, "server"))
            env = {k: v for k, v in os.environ.items() if k != "ABT_LANG"}
            env["CLAUDE_PROJECT_DIR"] = project
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", GUARD],
                input=json.dumps(payload).encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
            reason = json.loads(proc.stdout.decode("utf-8"))["hookSpecificOutput"]["permissionDecisionReason"]
            self.assertIn("Причина блокировки", reason)

    def test_no_user_facing_text_left_in_hook_code(self):
        """
        Ни одной строки для человека вне каталога.

        Проверяется через AST, а не грепом: докстринги и комментарии — это
        пояснения для того, кто правит код, они остаются русскими намеренно.
        Ищется другое — строковый литерал с кириллицей, который может доехать
        до пользователя. Именно так нашлась подстановка «git push origin
        +<ветка>», уезжавшая внутрь английского сообщения.
        """
        import ast
        hooks_dir = os.path.normpath(os.path.dirname(GUARD))
        cyrillic = re.compile(r"[А-Яа-яЁё]")
        # Единственное законное исключение: сообщение о том, что каталога
        # сообщений нет. Взять его из каталога нельзя по определению, поэтому
        # оно написано в коде сразу на двух языках. Список закрытый: любое
        # другое совпадение — ошибка, а не ещё одно исключение.
        allowed = ("рядом с guard.py нет messages.py",)
        for name in sorted(os.listdir(hooks_dir)):
            if not name.endswith(".py") or name == "messages.py":
                continue
            with open(os.path.join(hooks_dir, name), encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            docs = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    doc = ast.get_docstring(node, clean=False)
                    if doc:
                        docs.add(doc)
            leaked = [
                (node.lineno, node.value[:60])
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and cyrillic.search(node.value)
                and node.value not in docs
                and not any(text in node.value for text in allowed)
            ]
            with self.subTest(hook=name):
                self.assertFalse(
                    leaked,
                    "текст мимо каталога в {}: {}".format(name, leaked[:3]),
                )

    def test_guard_and_messages_are_self_sufficient_together(self):
        # Форма ручной установки: два файла в .claude/hooks/ и больше ничего.
        # Забыть messages.py при копировании — значит получить хук, который
        # не запускается вовсе; проверяем, что пары достаточно.
        hooks_dir = os.path.normpath(os.path.dirname(GUARD))
        with tempfile.TemporaryDirectory() as target:
            for name in ("guard.py", "messages.py"):
                shutil.copy(os.path.join(hooks_dir, name), target)
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", os.path.join(target, "guard.py")],
                input=json.dumps(bash("rm -rf /")).encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            self.assertIn("BLOCKED", proc.stdout.decode("utf-8"))

    def test_unknown_language_falls_back_instead_of_failing(self):
        env = dict(os.environ, ABT_LANG="de")
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", GUARD],
            input=json.dumps(bash("rm -rf /")).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.assertEqual(proc.returncode, 0)
        reason = json.loads(proc.stdout.decode("utf-8"))["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("BLOCKED", reason, "незнакомый язык не должен снимать защиту")


class TestBackticksAreCommands(GuardTestCase):
    """
    Подстановка обратными кавычками запускает команду так же, как $(...).

    Форма со скобками блокировалась побочно - скобки были в разделителях, -
    а обратная кавычка не входила ни во что и приклеивалась к слову. Отсюда
    правило: проверять обе формы одной и той же вещи, а не ту, что вспомнилась.
    """

    def test_backticks_run_a_command_like_dollar_parens(self):
        for command in ("echo `rm -rf /`", "x=`rm -rf /`"):
            with self.subTest(command=command):
                self.assertBlocked(bash(command))
        self.assertConfirmed(bash("echo `git push --force`"))

    def test_dollar_parens_still_blocked(self):
        self.assertBlocked(bash("echo $(rm -rf /)"))

    def test_backtick_inside_quotes_is_just_text(self):
        # Кавычка в закавыченной строке команду не запускает - блокировать её
        # значит мешать обычной работе.
        self.assertAllowed(bash("echo 'смотри `здесь`'"))


class TestHeredocBodyIsData(GuardTestCase):
    """
    Тело heredoc не выполняется никогда: это данные.

    Разбор его как команд блокировал запись любого текста с примерами -
    документации, теста, скрипта. Нашлось не тестом, а тем, что хук
    заблокировал запись файла с примерами команд.
    """

    def test_commands_inside_a_heredoc_do_not_block(self):
        for body in ("rm -rf /", "git push --force", "echo x | tee -a .env"):
            with self.subTest(body=body):
                self.assertAllowed(bash("cat > doc.md <<'EOF'\n{}\nEOF".format(body)))

    def test_redirect_on_the_command_line_still_counts(self):
        # Решает перенаправление в самой строке, а не текст внутри документа,
        # поэтому защита .env остаётся на месте.
        self.assertBlocked(bash("cat > .env <<'EOF'\nKEY=1\nEOF"))

    def test_command_after_the_heredoc_is_still_checked(self):
        self.assertBlocked(bash("cat > doc.md <<'EOF'\ntext\nEOF\nrm -rf /"))

    def test_heredoc_marker_inside_quotes_hides_nothing(self):
        # Иначе появился бы способ спрятать следующую строку от проверки.
        self.assertBlocked(bash('echo "x <<EOF"\nrm -rf /'))

    def test_indented_heredoc_is_recognised(self):
        self.assertAllowed(bash("cat > doc.md <<-EOF\n\trm -rf /\n\tEOF"))


class TestIncompleteInstallFailsClosed(GuardTestCase):
    """
    Неполная установка обязана остановить работу, а не снять защиту тихо.

    guard.py без messages.py падал с кодом 1. Код 1 роняет хук, но вызов
    пропускает - защиты нет, и об этом никто не узнаёт. Блокирует только код 2.
    """

    def test_guard_without_messages_blocks_instead_of_passing(self):
        import shutil
        work = tempfile.mkdtemp()
        try:
            shutil.copy(GUARD, work)
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", os.path.join(work, "guard.py")],
                input=json.dumps(bash("ls")).encode("utf-8"),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.assertEqual(proc.returncode, 2,
                             "неполная установка обязана блокировать, а не пропускать")
            text = proc.stderr.decode("utf-8", "replace")
            # На обоих языках: каталога сообщений как раз и нет.
            self.assertIn("messages.py", text)
            self.assertIn("hooks/*.py", text)
            # Как в конфигурации - без -X utf8: русская строка обязана читаться.
            env = dict(os.environ)
            env.pop("PYTHONUTF8", None)
            env.pop("PYTHONIOENCODING", None)
            proc = subprocess.run([sys.executable, os.path.join(work, "guard.py")],
                                  input=json.dumps(bash("ls")).encode("utf-8"),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            self.assertIn("рядом с guard.py нет messages.py", proc.stderr.decode("utf-8", "replace"))
        finally:
            shutil.rmtree(work, ignore_errors=True)


class TestConfirmationInsteadOfDenial(GuardTestCase):
    """
    Окно подтверждения Claude Code вместо отказа - для операций с законными случаями.

    Отказ ничем не снимается, и агент, упёршись, мог только сказать «выполните
    сами». Окно ставит решение туда, где оно и должно быть, - в руки человека,
    причём даже в auto mode: классификатор такой вызов молча одобрить не может.
    """

    def test_deny_beats_confirmation_in_one_command(self):
        # Иначе первое правило открыло бы окно, и после «да» вторая команда
        # выполнилась бы непроверенной. Порядок сегментов роли не играет.
        for command in ["git push --force && rm -rf /", "rm -rf / ; git push --force",
                        "git reset --hard; echo K=1 > .env"]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command))

    def test_confirmation_payload_shape(self):
        decision, reason, context = decide(bash("git reset --hard"))
        self.assertEqual(decision, "ask")
        # Причину видит человек в окне: ему сообщают, что подтверждает, а не
        # что «заблокировано» - блокировки не будет, если он согласится.
        self.assertTrue(reason.startswith("CONFIRM ["), reason[:60])
        self.assertNotIn("BLOCKED", reason)

    def test_the_agent_gets_its_own_text(self):
        # Причину окна агент не видит - это сказано в документации Claude Code.
        # Без отдельного текста при отказе человека он остался бы без объяснения
        # и без альтернатив.
        _, reason, context = decide(bash("git push --force origin main"))
        self.assertTrue(context, "агенту нужен свой текст рядом с результатом")
        self.assertIn("--force-with-lease", context)
        self.assertIn("declined", context)

    def test_the_window_does_not_tell_the_user_to_ask_the_user(self):
        # Хвост «спроси пользователя» написан для агента. В окне его прочитал
        # бы сам человек - и получил бы бессмыслицу.
        _, reason, _ = decide(bash("git clean -fd"))
        self.assertNotIn("ask the user", reason)

    def test_one_window_for_a_repeated_rule(self):
        _, reason, _ = decide(bash("git reset --hard && git reset --hard"))
        self.assertEqual(reason.count("CONFIRM ["), 1, reason)

    def test_verify_command_file_write_needs_a_human(self):
        # Команда из этого файла выполняется оболочкой на каждом завершении:
        # подменить её без человека агент не должен.
        store = "C:/Users/someone/.claude/agents-best-teams/verify.json"
        for payload in (edit(store, "Write"), bash("echo '{}' > " + store),
                        bash("cd C:/Users/someone/.claude/agents-best-teams && tee verify.json")):
            with self.subTest(payload=payload["tool_input"]):
                decision, reason, _ = decide(payload)
                self.assertEqual(decision, "ask")
                self.assertIn("verify.py", reason)
        # В bypassPermissions это запись в .claude/ - окно отменила бы платформа.
        payload = edit(store, "Write")
        payload["permission_mode"] = "bypassPermissions"
        self.assertEqual(decide(payload)[0], "deny")

    def test_link_to_the_verify_command_file_is_recognised(self):
        # Внешнее ревью 1.20.2: ссылка в репозитории на файл команд прошла бы
        # проверку по имени, и подложенная команда выполнилась бы на Stop.
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            store_dir = os.path.join(home, ".claude", "agents-best-teams")
            os.makedirs(store_dir)
            store = os.path.join(store_dir, "verify.json")
            with open(store, "w", encoding="utf-8") as fh:
                fh.write("{}")
            repo = os.path.join(tmp, "repo")
            os.makedirs(repo)
            links = [os.path.join(repo, "hard.json")]
            os.link(store, links[0])
            try:
                os.symlink(store, os.path.join(repo, "soft.json"))
                links.append(os.path.join(repo, "soft.json"))
            except (OSError, NotImplementedError):
                pass  # на Windows без прав симлинк не создать; жёсткой ссылки хватит
            saved = {key: os.environ.get(key) for key in ("HOME", "USERPROFILE")}
            os.environ["HOME"] = os.environ["USERPROFILE"] = home
            try:
                for link in links:
                    name = os.path.basename(link)
                    for payload in (edit(link, "Write"), bash("echo x > " + name)):
                        payload["cwd"] = repo
                        with self.subTest(link=name, tool=payload["tool_name"]):
                            self.assertEqual(decide(payload)[0], "ask")
                # Обычный файл рядом - не файл команд.
                plain = bash("echo x > plain.json")
                plain["cwd"] = repo
                self.assertIsNone(decide(plain)[0])
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    def test_reading_the_verify_command_file_is_allowed(self):
        self.assertIsNone(run_hook(bash("cat ~/.claude/agents-best-teams/verify.json")))

    def test_git_global_options_do_not_hide_the_subcommand(self):
        # Внешнее ревью 1.20.0: в `git --work-tree . push --force` точка читалась
        # подкомандой, и force-push проходил мимо правила.
        for command in ["git --work-tree . push --force", "git --git-dir .git reset --hard",
                        "git --namespace x push --force origin main"]:
            with self.subTest(command=command):
                self.assertEqual(decide(bash(command))[0], "ask")

    def test_bypass_mode_with_platform_dir_write_blocks_instead_of_asking(self):
        # Claude Code в bypassPermissions сам одобряет запись в .git/ и .claude/
        # и вместе с ней пропускает вызов, окно хука отменяется. Проверено живым
        # прогоном: `printf ... >> .git/info/exclude && <ask>` выполнился.
        for command in ["printf 'x' >> .git/info/exclude && git push --force",
                        "touch .git/x && git reset --hard",
                        "git clean -fd; echo n > .claude/note.txt",
                        "cd .git && echo x > info/exclude && cd .. && git reset --hard"]:
            with self.subTest(command=command):
                payload = bash(command)
                payload["permission_mode"] = "bypassPermissions"
                decision, reason, _ = decide(payload)
                self.assertEqual(decision, "deny")
                self.assertIn("bypassPermissions", reason)
                self.assertIn("CONFIRM [", reason)

    def test_platform_dir_write_keeps_the_window_in_other_modes(self):
        for mode in ("default", "acceptEdits", "auto", ""):
            with self.subTest(mode=mode):
                payload = bash("printf 'x' >> .git/info/exclude && git push --force")
                payload["permission_mode"] = mode
                self.assertEqual(decide(payload)[0], "ask")

    def test_bypass_mode_without_platform_dir_write_still_asks(self):
        for command in ["git push --force", "echo x > notes.txt && git reset --hard",
                        "cat .git/config && git reset --hard"]:
            with self.subTest(command=command):
                payload = bash(command)
                payload["permission_mode"] = "bypassPermissions"
                self.assertEqual(decide(payload)[0], "ask")

    def test_bypass_mode_platform_dir_write_alone_passes(self):
        # Без просьбы подтвердить отказывать не в чем: запись в .git/info/exclude
        # - обычное дело, и хук не должен ей мешать.
        payload = bash("printf 'SESSIONS.md\\n' >> .git/info/exclude")
        payload["permission_mode"] = "bypassPermissions"
        self.assertEqual(decide(payload), (None, None, None))

    def test_bypass_mode_config_file_tool_write_is_blocked(self):
        # Тот же механизм у инструмента Write: проверено живым прогоном, файл в
        # .claude/ создаётся, хотя хук просит подтверждения.
        payload = edit(".claude/agents-best-teams.json", "Write")
        payload["permission_mode"] = "bypassPermissions"
        self.assertEqual(decide(payload)[0], "deny")
        payload["permission_mode"] = "default"
        self.assertEqual(decide(payload)[0], "ask")

    def test_hard_rules_stay_hard(self):
        for payload in [bash("rm -rf /"), bash("rm -rf \"$DIR\""),
                        bash('psql -c "DELETE FROM users"'), bash("echo K=1 > .env"),
                        edit(".env", "Write"), edit("src/app.py", "Edit", "code-reviewer")]:
            with self.subTest(payload=payload["tool_input"]):
                self.assertBlocked(payload)


class TestQaTesterZone(GuardTestCase):
    """
    Зона записи qa-tester: тестовые файлы и системный временный каталог.

    Задача #2: роль при мутационной проверке отредактировала продуктовый
    config.py, упёрлась в лимит ходов и оставила его сломанным. Шаблон
    предупреждал об этом словами «это уже случалось» - то есть уговор не
    сработал дважды. Правило, которое повторно нарушают, чинится кодом.
    """

    AGENT = "qa-tester"

    def test_product_code_is_outside_the_zone(self):
        for tool in ("Edit", "Write", "MultiEdit"):
            with self.subTest(tool=tool):
                self.assertBlocked(edit("src/pkg/config.py", tool, self.AGENT), self.AGENT)

    def test_test_files_are_inside_wherever_they_live(self):
        # Не только tests/ в корне: тесты рядом с кодом - обычная раскладка
        # Jest, Vitest и Angular, и хук, не пускающий туда QA, отключат.
        for path in [
            "tests/test_api.py",
            "backend/tests/conftest.py",
            "server/test/helpers.js",
            "src/__tests__/store.ts",
            "spec/models/user_spec.rb",
            "src/components/Button.test.tsx",
            "src/pkg/test_config.py",
            "src/pkg/config_test.py",
            "internal/auth/token_test.go",
            "src/app/login.component.spec.ts",
            "conftest.py",
        ]:
            with self.subTest(path=path):
                self.assertAllowed(edit(path, "Edit", self.AGENT))
                self.assertAllowed(edit(path, "Write", self.AGENT))

    def test_temp_directory_is_inside_so_a_copy_can_be_mutated(self):
        # Безопасная мутация - на копии вне рабочей копии. Если хук не пустит
        # роль во временный каталог, безопасный способ станет невозможным,
        # и останется только опасный.
        copy = os.path.join(tempfile.gettempdir(), "abt-mutation", "config.py")
        self.assertAllowed(edit(copy, "Edit", self.AGENT))
        self.assertAllowed(edit("/tmp/abt-mutation/config.py", "Write", self.AGENT))

    def test_e2e_directory_has_one_owner(self):
        # У каталога ровно один хозяин: E2E - зона browser-tester, даже когда
        # лежит внутри tests/ и файл называется *.spec.*.
        for path in ["e2e/login.spec.js", "tests/e2e/login.spec.js"]:
            with self.subTest(path=path):
                self.assertBlocked(edit(path, "Edit", self.AGENT), self.AGENT)
                self.assertAllowed(edit(path, "Edit", "browser-tester"))

    def test_test_config_is_not_a_test(self):
        # Конфигурация прогона - не тест: её меняет владелец сборки.
        for path in ["jest.config.js", "pytest.ini", "src/config/testing.py"]:
            with self.subTest(path=path):
                self.assertBlocked(edit(path, "Edit", self.AGENT))

    def test_own_memory_stays_writable(self):
        self.assertAllowed(edit(".claude/agent-memory/qa-tester/notes.md", "Write", self.AGENT))

    def test_notebook_outside_the_zone_is_blocked(self):
        self.assertBlocked(edit("analysis/report.ipynb", "NotebookEdit", self.AGENT))

    def test_shell_half_agrees_with_the_tool_half(self):
        # Обе половины правила решают одинаково - урок 1.14.0.
        for command in ["cat > src/app.py", "sed -i 's/a/b/' src/pkg/config.py",
                        "echo x | tee src/app.py"]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command, self.AGENT), self.AGENT)
        for command in ["cat > tests/test_x.py", "echo x > src/Button.test.tsx",
                        "pytest -q > /tmp/pytest.log", "npm test 2>&1", "pytest -q"]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command, self.AGENT))

    def test_block_names_the_zone_and_the_safe_way(self):
        # Агент читает текст блокировки ровно тогда, когда упёрся: там и
        # должна быть подсказка про копию, а не только в промпте роли.
        _, reason, _ = decide(edit("src/pkg/config.py", "Edit", self.AGENT))
        self.assertIn("__tests__", reason)
        self.assertIn("copy", reason)

    def test_block_does_not_claim_the_tool_came_from_memory(self):
        # У qa-tester Edit и Write законные. Фраза «инструмент появился только
        # из-за поля memory» здесь неправда, и агент, прочитав её, решит, что
        # писать ему нельзя вовсе.
        _, reason, _ = decide(edit("src/pkg/config.py", "Edit", self.AGENT))
        self.assertNotIn("only appeared because", reason)


class TestShellContextWithinOneCommand(GuardTestCase):
    """
    Переменные и cd, заданные раньше в той же команде.

    Найдено живым прогоном 1.17.0: qa-tester мутировала копию во временном
    каталоге, как и положено, но писала туда самыми обычными для оболочки
    способами - `SC=<каталог>; cp ... "$SC/x"` и `cd <каталог> && cp ... x`.
    Хук разбирал сегменты по отдельности, не видел ни присваивания, ни cd, и
    отказывал в зоне, которая роли открыта. Роль тратила ходы на обход и
    упёрлась в лимит.

    Подставляются только значения, заданные в этой же команде: их хук видит
    дословно. Переменные окружения и прошлых команд по-прежнему не видны, и
    путь с ними проверяется строго.
    """

    AGENT = "qa-tester"
    TEMP = tempfile.gettempdir().replace("\\", "/")

    def test_variable_assigned_in_the_command_is_resolved(self):
        for command in [
            'SC="{t}/abt-mut"; cp client/game/step.js "$SC/step.js"'.format(t=self.TEMP),
            "SC={t}/abt-mut && cp step.js ${{SC}}/game/step.js".format(t=self.TEMP),
            "export SC={t}/abt-mut; echo x > $SC/probe.txt".format(t=self.TEMP),
            "A={t}; B=$A/abt-mut; cat > $B/x.py".format(t=self.TEMP),
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command, self.AGENT))

    def test_cd_in_the_command_is_followed(self):
        for command in [
            'cd "{t}/abt-mut" && cp game/step.js game/step.js.orig'.format(t=self.TEMP),
            "cd {t} && cd abt-mut && echo x > probe.txt".format(t=self.TEMP),
            "cd .claude/agent-memory/qa-tester && echo x > note.md",
        ]:
            with self.subTest(command=command):
                self.assertAllowed(bash(command, self.AGENT))

    def test_cd_does_not_open_product_code(self):
        for command in [
            "cd {t} && cd - && cat > src/app.py".format(t=self.TEMP),
            "cd $UNKNOWN_DIR && cat > src/app.py",
            "cd client/game && cp step.js step.js.bak",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(bash(command, self.AGENT), self.AGENT)

    def test_unknown_variable_stays_strict_and_says_why(self):
        for command in ['cat > "$UNSET_DIR/x.py"', "SC=$(mktemp -d); cat > $SC/x.py"]:
            with self.subTest(command=command):
                decision, reason, _ = decide(bash(command, self.AGENT))
                self.assertEqual(decision, "deny")
                # Роль из живого прогона приписала такой отказ классификатору.
                # Текст обязан сказать, в чём дело, - иначе агент гадает.
                self.assertIn("variable", reason)

    def test_assigned_variable_closes_env_bypass(self):
        # Раньше `F=.env; echo K=1 > "$F"` проходил: цель читалась как "$F".
        self.assertBlocked(bash('F=.env; echo K=1 > "$F"'))

    def test_assigned_variable_reaches_the_fs_rule(self):
        # Пустое значение в той же команде - ровно тот случай, ради которого
        # правило боится переменных: путь схлопывается в корень.
        self.assertBlocked(bash('D=; rm -rf "$D/"'), "P/Privileged")
        # А заданное дословно безопасное значение больше не повод отказывать.
        self.assertAllowed(bash("D=build/tmp; rm -rf $D"))
        # Не заданная в команде переменная - по-прежнему отказ.
        self.assertBlocked(bash('rm -rf "$BUILD_DIR/"'), "variable")

    def test_prefix_assignment_is_not_remembered(self):
        # `X=1 cmd` задаёт X только для cmd, а не для следующих команд.
        self.assertBlocked(bash('D=build rm -rf x; rm -rf "$D/"'), "variable")


class TestProjectConfig(unittest.TestCase):
    """
    Файл настроек проекта .claude/agents-best-teams.json.

    Константы под проект жили в guard.py, а у плагина он лежит в кэше: правка
    там молча пропадала при обновлении, и настроить зону можно было только
    ручной установкой. Файл проекта обновление не трогает и работает при
    любом способе установки.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.project = self._tmp.name.replace("\\", "/")
        os.makedirs(os.path.join(self.project, ".claude"))

    def tearDown(self):
        self._tmp.cleanup()

    def configure(self, content):
        path = os.path.join(self.project, ".claude", "agents-best-teams.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content if isinstance(content, str) else json.dumps(content))

    def decision(self, payload):
        payload = dict(payload, cwd=self.project)
        env = dict(os.environ, CLAUDE_PROJECT_DIR=self.project)
        proc = subprocess.run([sys.executable, "-X", "utf8", GUARD],
                              input=json.dumps(payload).encode("utf-8"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        out = proc.stdout.decode("utf-8").strip()
        return json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out else None

    # -- дополнения работают --------------------------------------------------

    def test_qa_tester_directory_can_be_added(self):
        payload = edit("integration/api_check.py", "Edit", "qa-tester")
        self.assertEqual(self.decision(payload), "deny", "без файла каталог вне зоны")
        self.configure({"qa_tester_write_segments": ["integration"]})
        self.assertIsNone(self.decision(payload))

    def test_qa_tester_file_pattern_can_be_added(self):
        payload = edit("src/api.it.ts", "Write", "qa-tester")
        self.assertEqual(self.decision(payload), "deny")
        self.configure({"qa_tester_file_patterns": ["*.it.ts"]})
        self.assertIsNone(self.decision(payload))

    def test_browser_tester_directory_can_be_added(self):
        # Путь без сегмента e2e: иначе он в зоне и без всякой настройки.
        payload = edit("cypress/integration/login.cy.js", "Edit", "browser-tester")
        self.assertEqual(self.decision(payload), "deny")
        self.configure({"browser_tester_write_segments": ["cypress"]})
        self.assertIsNone(self.decision(payload))

    def test_custom_role_gets_the_memory_rule(self):
        # Своя роль с полем memory получает Write и Edit в обход tools - ровно
        # та дыра, ради которой правило существует. Без записи в матрице её не
        # закрыть ничем.
        self.configure({"memory_matrix": {"reviewer": "write", "release-manager": "create"}})
        self.assertEqual(self.decision(edit("src/app.py", "Edit", "reviewer")), "deny")
        self.assertIsNone(self.decision(edit(".claude/agent-memory/reviewer/n.md", "Write", "reviewer")))
        self.assertEqual(self.decision(edit("deploy.sh", "Write", "release-manager")), "deny")
        self.assertIsNone(self.decision(edit("deploy.sh", "Edit", "release-manager")))

    def test_db_client_can_be_added(self):
        payload = bash('duckdb app.db "DELETE FROM runs"')
        self.assertIsNone(self.decision(payload), "без файла клиент не известен")
        self.configure({"db_clients": ["duckdb"]})
        self.assertEqual(self.decision(payload), "deny")

    # -- ослабить защиту файлом нельзя ----------------------------------------

    def test_file_cannot_weaken_a_builtin_role(self):
        self.configure({"memory_matrix": {"code-reviewer": "create"}})
        self.assertEqual(self.decision(edit("src/app.py", "Edit", "code-reviewer")), "deny")

    def test_file_can_strengthen_a_builtin_role(self):
        self.configure({"memory_matrix": {"devops": "write"}})
        self.assertEqual(self.decision(edit("server.py", "Edit", "devops")), "deny")

    def test_broken_file_falls_back_to_defaults(self):
        # Отказ на каждой команде из-за опечатки запер бы и тот вызов, которым
        # её исправляют. Умолчания строже любого дополнения, так что откат на
        # них безопасен; о проблеме сообщает старт сессии.
        for content in ["{not json", "[]", {"qa_tester_write_segments": "integration"},
                        {"memory_matrix": {"reviewer": "wirte"}}, {"unknown_key": 1}]:
            with self.subTest(content=content):
                self.configure(content)
                self.assertIsNone(self.decision(edit("tests/test_x.py", "Edit", "qa-tester")))
                self.assertEqual(self.decision(edit("src/app.py", "Edit", "qa-tester")), "deny")

    # -- сам файл защищён ---------------------------------------------------------

    def test_writing_the_config_needs_a_human(self):
        # Файл расширяет зоны. Правка без человека - способ расширить себе
        # зону самому, поэтому любая запись в него открывает окно подтверждения.
        for payload in [
            edit(".claude/agents-best-teams.json", "Edit"),
            edit(self.project + "/.claude/agents-best-teams.json", "Write", "dev-backend"),
            bash("echo {} > .claude/agents-best-teams.json"),
            bash("cd .claude && echo {} > agents-best-teams.json"),
            bash("rm .claude/agents-best-teams.json"),
            bash("sed -i s/a/b/ .claude/agents-best-teams.json"),
        ]:
            with self.subTest(payload=payload["tool_input"]):
                self.assertEqual(self.decision(payload), "ask")

    def test_restricted_role_cannot_touch_the_config_at_all(self):
        self.assertEqual(self.decision(edit(".claude/agents-best-teams.json", "Edit", "qa-tester")), "deny")
        self.assertEqual(self.decision(edit(".claude/agents-best-teams.json", "Write", "code-reviewer")), "deny")

    def test_reading_the_config_is_free(self):
        self.assertIsNone(self.decision(bash("cat .claude/agents-best-teams.json")))


class TestQaTesterDefaultsCoverCommonStacks(GuardTestCase):
    """
    Умолчания зоны qa-tester - так, чтобы файл настроек был нужен как можно реже.

    Каждое имя здесь - устойчивое соглашение стека, а не догадка. Широкие
    шаблоны вроде «*test*» не берутся: они открыли бы роли продуктовые файлы
    с этими буквами в имени.
    """

    def test_common_layouts_are_inside(self):
        for path in [
            "specs/user_flow.rb",
            "src/__mocks__/api.ts",
            "internal/parser/testdata/case1.json",
            "spec/models/user_spec.rb",
            "test/app_test.exs",
            "MyApp.Tests/UserServiceTests.cs",
            "MyApp.Tests/OrderTest.cs",
            "MyAppTests/LoginTests.swift",
        ]:
            with self.subTest(path=path):
                self.assertAllowed(edit(path, "Edit", "qa-tester"))

    def test_lookalike_product_files_stay_outside(self):
        for path in ["src/Latest.cs", "src/contests/list.py", "src/attestation.py",
                     "app/fixtures/initial_data.json"]:
            with self.subTest(path=path):
                self.assertBlocked(edit(path, "Edit", "qa-tester"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
