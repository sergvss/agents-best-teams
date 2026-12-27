#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты правила трёх попыток.

Половина тестов проверяет, что хук НЕ срабатывает: запрет нормального цикла
«починил — прогнал снова» был бы хуже, чем отсутствие правила вовсе.

Запуск:
    python -X utf8 hooks/tests/test_retry_guard.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

# Язык сообщений закреплён явно, см. пояснение в test_guard.py.
os.environ.setdefault("ABT_LANG", "en")

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "retry_guard.py")


class RetryGuardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cwd = self._tmp.name
        env = dict(os.environ)
        env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        self.env = env
        for cmd in (["git", "init", "-q"], ["git", "commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(cmd, cwd=self.cwd, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.session = "s-{}-{}".format(os.getpid(), id(self))
        sys.path.insert(0, os.path.dirname(os.path.abspath(HOOK)))
        import retry_guard
        self.module = retry_guard

    def tearDown(self):
        try:
            os.remove(self.module.state_path(self.session))
        except OSError:
            pass
        shutil.rmtree(self.module.hung_dir(self.session), ignore_errors=True)
        self._tmp.cleanup()

    def call(self, command, record=False, limit=None):
        argv = [sys.executable, "-X", "utf8", HOOK]
        if record:
            argv.append("--record")
        if limit is not None:
            argv += ["--limit", str(limit)]
        payload = {"tool_name": "Bash", "tool_input": {"command": command},
                   "session_id": self.session, "cwd": self.cwd}
        proc = subprocess.run(argv, input=json.dumps(payload).encode("utf-8"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, "хук не имеет права падать")
        out = proc.stdout.decode("utf-8").strip()
        return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"] if out else None

    def touch(self, name="changed.txt", text="x"):
        with open(os.path.join(self.cwd, name), "w", encoding="utf-8") as fh:
            fh.write(text)


class TestBlindRetryIsStopped(RetryGuardTestCase):
    def test_fourth_identical_attempt_without_changes_is_blocked(self):
        cmd = "pytest -q"
        for _ in range(3):
            self.call(cmd, record=True)
        reason = self.call(cmd)
        self.assertIsNotNone(reason, "слепой повтор обязан блокироваться")
        self.assertIn("three-attempts rule", reason)
        self.assertIn(cmd, reason)

    def test_whitespace_does_not_create_a_new_attempt(self):
        # Переформатирование той же команды — не новая стратегия.
        for cmd in ["npm  test", "npm test", "npm   test"]:
            self.call(cmd, record=True)
        self.assertIsNotNone(self.call("npm test"))

    def test_block_happens_once_then_releases(self):
        # Блокировать бесконечно нельзя: решение принимает человек, а не счётчик.
        cmd = "make build"
        for _ in range(3):
            self.call(cmd, record=True)
        self.assertIsNotNone(self.call(cmd))
        self.assertIsNone(self.call(cmd), "после остановки решение за пользователем")


class TestNormalWorkIsNotBlocked(RetryGuardTestCase):
    def test_fix_and_retry_cycle_is_allowed(self):
        # Главный случай: тесты падают, агент чинит код, прогоняет снова.
        # Запретить это значит запретить работу.
        cmd = "pytest -q"
        for i in range(5):
            self.call(cmd, record=True)
            self.touch("fix{}.py".format(i))
            self.assertIsNone(self.call(cmd), "цикл починки заблокирован на шаге {}".format(i))

    def test_fixing_an_already_dirty_file_counts_as_a_change(self):
        """
        Правка файла, который уже изменён, — тоже изменение.

        Отпечаток считался по `git status --porcelain`, а это статус и путь,
        но не содержимое: у уже изменённого файла строка ` M path` остаётся
        той же после любой следующей правки. Агент, чинящий один и тот же
        файл между попытками — самый обычный сценарий, — выглядел
        повторяющим вслепую и получал блокировку с текстом «в рабочей копии
        ничего не изменилось». Прежний тест этого не ловил, потому что
        создавал на каждом шаге новый файл.
        """
        cmd = "pytest -q"
        for i in range(5):
            self.call(cmd, record=True)
            # Один и тот же файл, разное содержимое.
            self.touch("same.py", "версия {}".format(i))
            self.assertIsNone(
                self.call(cmd),
                "правка уже изменённого файла не засчиталась на шаге {}".format(i),
            )

    def test_fixing_an_already_committed_file_counts_as_a_change(self):
        # Второй случай той же дыры: файл под версионным контролем. Здесь
        # porcelain даёт неизменное « M path», а меняется только содержимое.
        self.touch("tracked.py", "начало")
        for command in (["git", "add", "-A"], ["git", "commit", "-qm", "add"]):
            subprocess.run(command, cwd=self.cwd, env=self.env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cmd = "pytest -q"
        for i in range(5):
            self.call(cmd, record=True)
            self.touch("tracked.py", "исправление {}".format(i))
            self.assertIsNone(
                self.call(cmd),
                "правка отслеживаемого файла не засчиталась на шаге {}".format(i),
            )

    def test_editing_a_file_in_a_new_untracked_folder_counts(self):
        # Аудит 1.38.1: porcelain без -uall показывал «?? newdir/», и правка файла
        # внутри нового каталога не меняла отпечаток - четвёртый вызов блокировался
        os.makedirs(os.path.join(self.cwd, "newdir"))
        cmd = "pytest -q"
        for i in range(5):
            self.call(cmd, record=True)
            self.touch("newdir/a.py", "версия {}".format(i))
            self.assertIsNone(self.call(cmd), "правка в новом каталоге не засчиталась на шаге {}".format(i))

    def test_below_limit_passes(self):
        cmd = "pytest -q"
        for _ in range(2):
            self.call(cmd, record=True)
        self.assertIsNone(self.call(cmd))

    def test_different_commands_counted_separately(self):
        for _ in range(3):
            self.call("pytest -q", record=True)
        self.assertIsNone(self.call("npm test"), "чужой счётчик не должен мешать")

    def test_successful_command_never_counted(self):
        # Учёт идёт только на событии неудачи; проверок здесь нет вовсе.
        for _ in range(5):
            self.assertIsNone(self.call("git status"))

    def test_counting_is_wired_to_the_failure_event_in_both_configs(self):
        # Аудит 1.33.0: тест выше ничего не проверяет, а перенос --record на другое
        # событие в обеих конфигурациях разом не заметил бы ни один тест
        hooks_dir = os.path.dirname(HOOK)
        for name in ("hooks.json", "settings.example.json"):
            with open(os.path.join(hooks_dir, name), encoding="utf-8") as fh:
                config = json.load(fh)["hooks"]
            for event, record in (("PostToolUseFailure", True), ("PreToolUse", False)):
                with self.subTest(config=name, event=event):
                    found = [h for e in config[event] for h in e["hooks"]
                             if any("retry_guard.py" in a for a in h.get("args", []))
                             and "--background" not in h["args"]]
                    self.assertEqual(len(found), 1)
                    self.assertEqual("--record" in found[0]["args"], record)

    def test_non_bash_tools_are_ignored(self):
        payload = {"tool_name": "Edit", "tool_input": {"file_path": "a.py"},
                   "session_id": self.session, "cwd": self.cwd}
        proc = subprocess.run([sys.executable, "-X", "utf8", HOOK],
                              input=json.dumps(payload).encode("utf-8"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.stdout.decode("utf-8").strip(), "")


class HookEventsTestCase(RetryGuardTestCase):
    def hook(self, payload, flag=None):
        payload = dict({"session_id": self.session, "cwd": self.cwd}, **payload)
        proc = subprocess.run([sys.executable, "-X", "utf8", HOOK] + ([flag] if flag else []),
                              input=json.dumps(payload).encode("utf-8"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        out = proc.stdout.decode("utf-8").strip()
        return json.loads(out)["hookSpecificOutput"] if out else None


class TestHungRunIsNotRepeated(HookEventsTestCase):
    """
    Запуск ушёл в фон по таймауту и ещё жив - второй такой же не начинается.

    28.12.2026 зависшие тесты съели память, агент запустил их второй раз поверх
    первых, и ноутбук упал. Второй вызов отличался текстом: в первом перед тестами
    была правка файла. Поэтому сравниваются запуски внутри команды, а не строки.
    """
    EDIT = "python -X utf8 - <<'EOF'\nopen('a.txt', 'w').write('x')\nEOF\n"
    TESTS = "python -m uv run python -X utf8 -m pytest -q tests/test_narrow.py 2>&1 | tail -n 3"

    def went_to_background(self, command, task="b1", timed_out=120000):
        response = {"stdout": "", "stderr": "", "backgroundTaskId": task}
        if timed_out:
            response["timedOutAfterMs"] = timed_out
        self.assertIsNone(self.hook({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                                     "tool_input": {"command": command}, "tool_response": response},
                                    "--background"))

    def attempt(self, command, **extra):
        out = self.hook(dict({"tool_name": "Bash", "tool_input": {"command": command}}, **extra))
        return out and out["permissionDecisionReason"]

    def test_the_accident_of_december_28_is_stopped(self):
        self.went_to_background(self.EDIT + self.TESTS, task="bapz9mej2")
        reason = self.attempt(self.TESTS + " | cut -c1-200")
        self.assertIsNotNone(reason, "второй запуск поверх зависшего обязан блокироваться")
        self.assertIn("bapz9mej2", reason)
        self.assertIn("TaskStop", reason)

    def test_block_holds_until_the_run_is_stopped(self):
        self.went_to_background("pytest -q")
        self.assertIsNotNone(self.attempt("pytest -q"))
        self.assertIsNotNone(self.attempt("pytest -q"), "прежний запуск всё ещё ест память")
        self.hook({"hook_event_name": "PostToolUse", "tool_name": "TaskStop",
                   "tool_input": {"task_id": "b1"}, "tool_response": {}}, "--background")
        self.assertIsNone(self.attempt("pytest -q"))

    def test_answer_that_the_task_is_gone_releases(self):
        # Отказ TaskStop событием хука не приходит, он виден только в журнале
        transcript = os.path.join(self.cwd, "t.jsonl")
        for answer in ("Task b1 is not running (status: completed)", "No task found with ID: b1",
                       "Successfully stopped task: b1 (pytest -q)"):
            with self.subTest(answer=answer):
                self.touch("t.jsonl", "")
                self.went_to_background("pytest -q")
                self.assertIsNotNone(self.attempt("pytest -q", transcript_path=transcript))
                self.touch("t.jsonl", answer)
                self.assertIsNone(self.attempt("pytest -q", transcript_path=transcript))

    def test_runs_hung_at_the_same_time_are_all_remembered(self):
        payloads = [json.dumps({"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": self.session,
                                "cwd": self.cwd, "tool_input": {"command": "pytest t{}.py".format(n)},
                                "tool_response": {"backgroundTaskId": "p{}".format(n), "timedOutAfterMs": 1}})
                    for n in range(6)]
        started = [subprocess.Popen([sys.executable, "-X", "utf8", HOOK, "--background"], stdin=subprocess.PIPE)
                   for _ in payloads]
        for proc, payload in zip(started, payloads):
            proc.stdin.write(payload.encode("utf-8"))
            proc.stdin.close()
        self.assertEqual([proc.wait() for proc in started], [0] * 6)
        for n in range(6):
            self.assertIsNotNone(self.attempt("pytest t{}.py".format(n)))

    def test_block_outlives_an_hour(self):
        # Счётчик неудач живёт час, а фоновая задача Claude Code - до двух
        self.went_to_background("pytest -q")
        folder = self.module.hung_dir(self.session)
        def age(hours):
            for name in os.listdir(folder):
                stamp = time.time() - hours * 3600
                os.utime(os.path.join(folder, name), (stamp, stamp))
        age(1.5)
        self.assertIsNotNone(self.attempt("pytest -q"))
        age(2.5)
        self.assertIsNone(self.attempt("pytest -q"))

    def test_command_text_is_not_stored(self):
        # В аргументах бывают ключи, а временный каталог на общих машинах читают соседи
        self.went_to_background("python deploy.py --token=ARGSECRET")
        folder = self.module.hung_dir(self.session)
        for name in os.listdir(folder):
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                self.assertNotIn("ARGSECRET", fh.read())

    def test_damaged_record_does_not_lock_bash(self):
        self.went_to_background("pytest -q")
        folder = self.module.hung_dir(self.session)
        for content in ("", "[]", "null", '{"run": null}', '{"run": "a", "from": "x"}', '{"run": "a", "from": -1}'):
            with self.subTest(content=content):
                with open(os.path.join(folder, os.listdir(folder)[0]), "w", encoding="utf-8") as fh:
                    fh.write(content)
                self.assertIsNone(self.attempt("pytest -q"))

    def test_other_data_is_other_work(self):
        for number, (first, second) in enumerate((
                ("SEED=1 python train.py", "SEED=2 python train.py"),
                ("export SHARD=1; npm test", "export SHARD=2; npm test"),
                ("F=a.py; python $F", "F=b.py; python $F"),
                ('D=/c/one; cd "$D" && pytest', 'D=/c/two; cd "$D" && pytest'),
                ("python run.py < a.txt", "python run.py < b.txt"))):
            with self.subTest(first=first):
                self.went_to_background(first, task="d{}".format(number))
                self.assertIsNone(self.attempt(second))
                self.assertIsNotNone(self.attempt(first))

    def test_finish_notice_in_the_transcript_releases(self):
        transcript = os.path.join(self.cwd, "t.jsonl")
        self.went_to_background("pytest -q")
        self.touch("t.jsonl", "<task-id>other</task-id>")
        self.assertIsNotNone(self.attempt("pytest -q", transcript_path=transcript))
        self.touch("t.jsonl", "<task-notification>\\n<task-id>b1</task-id>")
        self.assertIsNone(self.attempt("pytest -q", transcript_path=transcript))

    def test_finish_notice_of_a_subagent_releases(self):
        os.makedirs(os.path.join(self.cwd, "t", "subagents"))
        self.went_to_background("pytest -q")
        self.touch("t.jsonl", "")
        self.touch(os.path.join("t", "subagents", "agent-1.jsonl"), "<task-id>b1</task-id>")
        self.assertIsNone(self.attempt("pytest -q", transcript_path=os.path.join(self.cwd, "t.jsonl")))

    def test_other_ways_to_write_the_same_run(self):
        for first, second in (
                ("npm test", "npm test 2>&1 | tail -20"),
                ("timeout 300 npm run build", "npm run build"),
                ("pytest -q tests/", "pytest -v -x tests/"),
                ("./venv/Scripts/python.exe -m pytest", "python -m pytest"),
                ("cd sub && node big.mjs 1", "cd sub; node big.mjs 1"),
                ("bash -c 'pytest tests/a.py'", "pytest tests/a.py"),
                ("echo $(python calc.py)", "python calc.py"),
                ("CI=1 ./run.sh all", "./run.sh all"),
                ("$PY -X utf8 truth.py", "$PY -X utf8 truth.py | head")):
            with self.subTest(first=first):
                self.went_to_background(first)
                self.assertIsNotNone(self.attempt(second))

    def test_different_work_is_not_blocked(self):
        self.went_to_background("cd /srv/one && pytest tests/ ; ssh host uptime; git status; netstat -ano")
        for command in ("pytest tests/test_small.py", "cd /srv/two && pytest tests/", "ssh host uptime",
                        "git status", "netstat -ano", "cat tests/a.py", "npm test"):
            with self.subTest(command=command):
                self.assertIsNone(self.attempt(command))

    def test_step_that_has_already_passed_is_free(self):
        # Висит обычно последний запуск. По журналам 12 из 20 остановок задевали шаг перед
        # ним, который давно закончился
        self.went_to_background("npm run build && node shot.mjs; echo done")
        self.assertIsNone(self.attempt("npm run build"))
        self.assertIsNotNone(self.attempt("npm run build && node shot.mjs"))

    def test_two_inline_scripts_are_two_runs(self):
        # `python - <<EOF` пишется одинаково для любого текста скрипта: в журналах это
        # было главным источником ложных совпадений
        self.went_to_background("python - <<'EOF'\nwhile True: pass\nEOF")
        self.assertIsNone(self.attempt("python - <<'EOF'\nprint(1)\nEOF"))
        self.assertIsNotNone(self.attempt("python - <<'EOF'\nwhile True: pass\nEOF"))
        self.went_to_background("curl -s http://x | python -c 'print(1)'", task="b2")
        self.assertIsNone(self.attempt("echo 1 | python -c 'print(1)'"))

    def test_version_check_is_not_a_run(self):
        self.went_to_background("node --version && npm -v && npm run build")
        self.assertIsNone(self.attempt("node --version; npm -v"))
        self.went_to_background("pytest -v", task="b2")
        self.assertIsNotNone(self.attempt("pytest"), "-v у pytest - подробный вывод, а не версия")

    def test_deliberate_background_is_not_touched(self):
        # Сервер, запущенный в фоне намеренно, приходит без timedOutAfterMs
        self.went_to_background("npm run dev", timed_out=None)
        self.assertIsNone(self.attempt("npm run dev"))

    def test_wired_in_both_configs(self):
        hooks_dir = os.path.dirname(os.path.abspath(HOOK))
        for name in ("hooks.json", "settings.example.json"):
            with open(os.path.join(hooks_dir, name), encoding="utf-8") as fh:
                config = json.load(fh)["hooks"]
            for event, tools in (("PostToolUse", {"Bash", "TaskStop"}),):
                wired = set()
                for group in config[event]:
                    if any("--background" in json.dumps(h) for h in group["hooks"]):
                        wired |= set(group["matcher"].split("|"))
                self.assertLessEqual(tools, wired, "{}: {}".format(name, event))


class TestMemoryErrorIsExplained(HookEventsTestCase):
    """Команда упёрлась в потолок памяти - агент должен узнать, что это потолок, а не случайность."""
    def setUp(self):
        super().setUp()
        self.set_limit(8)

    def set_limit(self, value):
        os.makedirs(os.path.join(self.cwd, ".claude"), exist_ok=True)
        self.touch(os.path.join(".claude", "agents-best-teams.json"), json.dumps({"command_memory_gb": value}))

    def finished(self, command, text, event="PostToolUse"):
        payload = {"hook_event_name": event, "tool_name": "Bash", "tool_input": {"command": command}}
        if event == "PostToolUse":
            payload["tool_response"] = {"stdout": text, "stderr": ""}
            return self.hook(payload, "--background")
        return self.hook(dict(payload, error=text), "--record")

    @unittest.skipUnless(sys.platform == "win32", "потолок памяти есть только на Windows")
    def test_hint_after_a_memory_error(self):
        for event in ("PostToolUse", "PostToolUseFailure"):
            with self.subTest(event=event):
                out = self.finished("pytest -q | tail -3", "E   MemoryError", event)
                self.assertEqual(out["hookEventName"], event)
                self.assertIn("8 GB", out["additionalContext"])
                self.assertIn("command_memory_gb", out["additionalContext"])
        for text in ("numpy._core._exceptions._ArrayMemoryError: Unable to allocate 7.45 GiB",
                     "System.OutOfMemoryException", "fatal error: runtime: out of memory",
                     "[WinError 1455] The paging file is too small", "FATAL ERROR: JavaScript heap out of memory",
                     "fork: Resource temporarily unavailable"):
            with self.subTest(text=text):
                self.assertIsNotNone(self.finished("python calc.py", text))

    def test_silent_when_there_is_nothing_to_explain(self):
        self.assertIsNone(self.finished("pytest -q", "3 passed"))
        self.assertIsNone(self.finished("grep -rn MemoryError logs", "a.log: MemoryError"))
        # Память видеокарты потолок не ограничивает
        self.assertIsNone(self.finished("python train.py", "torch.cuda.OutOfMemoryError: CUDA out of memory"))
        self.set_limit(0)
        self.assertIsNone(self.finished("pytest -q", "MemoryError"))


class TestContract(RetryGuardTestCase):
    def test_input_that_is_not_an_object_does_not_break_anything(self):
        for flags in ([], ["--record"], ["--background"]):
            for payload in (b"[]", b"1", b'"x"', b'{"tool_name": "Bash", "tool_input": []}'):
                with self.subTest(flags=flags, payload=payload):
                    proc = subprocess.run([sys.executable, "-X", "utf8", HOOK] + flags, input=payload,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self.assertEqual((proc.returncode, proc.stdout), (0, b""))

    def test_malformed_input_does_not_break_anything(self):
        for raw in [b"", b"   ", b"not json"]:
            with self.subTest(raw=raw):
                proc = subprocess.run([sys.executable, "-X", "utf8", HOOK],
                                      input=raw, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout.decode("utf-8").strip(), "")

    def test_bad_arguments_do_not_block_work(self):
        proc = subprocess.run([sys.executable, "-X", "utf8", HOOK, "--limit", "не-число"],
                              input=b"{}", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.decode("utf-8").strip(), "")


class TestProjectWithoutGit(unittest.TestCase):
    """
    Проект без git. Отпечаток рабочей копии считался только через git, вне
    репозитория возвращался пустым - и правило вырождалось в слепой счётчик,
    который обвинял агента в том, что он ничего не менял, тогда как он менял.

    Тесты этого не ловили, потому что setUp безусловно делал git init:
    ветка с пустым отпечатком не исполнялась ни разу.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cwd = self._tmp.name
        self.session = "nogit-{}-{}".format(os.getpid(), id(self))
        sys.path.insert(0, os.path.dirname(os.path.abspath(HOOK)))
        import retry_guard
        self.module = retry_guard
        with open(os.path.join(self.cwd, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")

    def tearDown(self):
        try:
            os.remove(self.module.state_path(self.session))
        except OSError:
            pass
        self._tmp.cleanup()

    def call(self, command, record=False):
        argv = [sys.executable, "-X", "utf8", HOOK] + (["--record"] if record else [])
        payload = {"tool_name": "Bash", "tool_input": {"command": command},
                   "session_id": self.session, "cwd": self.cwd}
        proc = subprocess.run(argv, input=json.dumps(payload).encode("utf-8"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, "хук не имеет права падать")
        out = proc.stdout.decode("utf-8").strip()
        return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"] if out else None

    def test_is_not_a_git_repository(self):
        # Опора остальных тестов класса: без неё они молча проверяли бы git.
        self.assertFalse(os.path.isdir(os.path.join(self.cwd, ".git")))

    def test_blind_retry_is_still_stopped(self):
        cmd = "pytest -q"
        for _ in range(3):
            self.call(cmd, record=True)
        reason = self.call(cmd)
        self.assertIsNotNone(reason, "слепой повтор обязан блокироваться и без git")
        self.assertIn("three-attempts rule", reason)

    def test_editing_a_file_resets_the_counter(self):
        cmd = "pytest -q"
        for attempt in range(3):
            self.call(cmd, record=True)
            with open(os.path.join(self.cwd, "app.py"), "a", encoding="utf-8") as fh:
                fh.write("# правка {}\n".format(attempt))
        self.assertIsNone(self.call(cmd),
                          "агент правил файл между попытками - это не слепой повтор")

    def test_same_length_edit_resets_the_counter(self):
        # Аудит 1.33.0: дописывание всегда меняет размер, и удаление st_mtime_ns из
        # отпечатка тест выше не заметил бы. Правка той же длины меняет только время.
        cmd = "pytest -q"
        path = os.path.join(self.cwd, "app.py")
        stamp = 1700000000 * 10 ** 9
        for attempt in range(3):
            self.call(cmd, record=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("version {}\n".format(attempt))
            stamp += 10 ** 9
            os.utime(path, ns=(stamp, stamp))
        self.assertIsNone(self.call(cmd), "правка той же длины - тоже правка")

    def test_a_new_file_also_resets_the_counter(self):
        cmd = "pytest -q"
        for attempt in range(3):
            self.call(cmd, record=True)
            with open(os.path.join(self.cwd, "new{}.py".format(attempt)), "w",
                      encoding="utf-8") as fh:
                fh.write("y = 2\n")
        self.assertIsNone(self.call(cmd))


if __name__ == "__main__":
    unittest.main(verbosity=2)
