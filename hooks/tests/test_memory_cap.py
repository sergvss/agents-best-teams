#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты потолка памяти на команду Bash.

Пожиратель памяти в тестах сам останавливается на 400 МБ, а потолок стоит на 200 МБ:
сломанный потолок покажет красный тест, а не уронит компьютер.

Запуск:
    python -X utf8 hooks/tests/test_memory_cap.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

os.environ.setdefault("ABT_LANG", "en")

HOOKS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
sys.path.insert(0, HOOKS)
import memory_cap  # noqa: E402

GB = 1024 ** 3
MB = 1024 ** 2
EATER = ("import sys\n"
         "x = []\n"
         "try:\n"
         "    for _ in range(40): x.append(bytearray(10 * 1024 * 1024))\n"
         "    print('ate everything')\n"
         "except MemoryError:\n"
         "    x = None; print('stopped')\n")


def git_bash():
    """bash из Git: просто bash на Windows может оказаться оболочкой WSL."""
    git = shutil.which("git")
    root = os.path.dirname(os.path.dirname(git)) if git else ""
    for candidate in (os.path.join(root, "bin", "bash.exe"), os.path.join(root, "usr", "bin", "bash.exe"),
                      os.path.join(os.path.dirname(root), "bin", "bash.exe")):
        if os.path.exists(candidate):
            return candidate
    return None


class TestLimit(unittest.TestCase):
    def test_eight_gigabytes_by_default(self):
        self.assertEqual(memory_cap.limit_bytes(None, 32 * GB), 8 * GB)
        self.assertEqual(memory_cap.limit_bytes(None, 128 * GB), 8 * GB)

    def test_small_computer_gets_half_of_its_memory(self):
        self.assertEqual(memory_cap.limit_bytes(None, 8 * GB), 4 * GB)

    def test_project_sets_its_own(self):
        self.assertEqual(memory_cap.limit_bytes(20, 32 * GB), 20 * GB)
        self.assertEqual(memory_cap.limit_bytes(0.5, 32 * GB), GB // 2)

    def test_zero_turns_it_off(self):
        self.assertEqual(memory_cap.limit_bytes(0, 32 * GB), 0)


class SessionStart(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = tmp.name
        self.env_file = os.path.join(self.cwd, "session env.sh")

    def configure(self, value):
        os.makedirs(os.path.join(self.cwd, ".claude"), exist_ok=True)
        with open(os.path.join(self.cwd, ".claude", "agents-best-teams.json"), "w", encoding="utf-8") as fh:
            json.dump({"command_memory_gb": value}, fh)

    def start(self, source="startup"):
        env = dict(os.environ, CLAUDE_ENV_FILE=self.env_file, CLAUDE_PROJECT_DIR=self.cwd)
        proc = subprocess.run([sys.executable, "-X", "utf8", os.path.join(HOOKS, "session_start.py")],
                              input=json.dumps({"cwd": self.cwd, "source": source}).encode("utf-8"),
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        return proc.stdout.decode("utf-8")

    def lines(self):
        if not os.path.exists(self.env_file):
            return []
        with open(self.env_file, encoding="utf-8") as fh:
            return fh.read().splitlines()


@unittest.skipUnless(sys.platform == "win32", "потолок памяти есть только на Windows")
class TestEveryCommandIsCapped(SessionStart):
    def bash(self, script):
        shell = git_bash()
        if not shell:
            self.skipTest("нет Git Bash")
        proc = subprocess.run([shell, "-c", script], cwd=self.cwd, input=b"from stdin\n",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")

    def eater(self):
        with open(os.path.join(self.cwd, "eat.py"), "w", encoding="utf-8") as fh:
            fh.write(EATER)
        return '"{}" eat.py'.format(sys.executable.replace("\\", "/"))

    def test_greedy_child_dies_and_the_rest_lives(self):
        line, eat = memory_cap.shell_line(200 * MB), self.eater()
        out, err = self.bash(line + "\n" + eat + "\nbash -c '" + eat + " | cat'\necho alive")
        self.assertEqual(out.split(), ["stopped", "stopped", "alive"], err)
        self.assertEqual(self.bash(eat)[0].strip(), "ate everything", "потолок вышел за пределы команды")

    def test_line_is_invisible_to_the_command(self):
        self.start()
        out, err = self.bash("set -eu\n" + "\n".join(self.lines()) + "\necho \"${_abt_pid-clean}\"; cat")
        self.assertEqual((out, err), ("clean\nfrom stdin\n", ""))

    def test_broken_line_does_not_break_the_command(self):
        # Обновление плагина удалило старую версию: потолка нет, но команды работают
        self.start()
        line = "\n".join(self.lines()).replace("memory_cap.py", "gone.py")
        self.assertIn("gone.py", line)
        self.assertEqual(self.bash("set -e\n" + line + "\necho works"), ("works\n", ""))

    def test_applies_after_compaction_and_is_not_repeated(self):
        for source in ("startup", "compact", "resume"):
            self.start(source)
        self.assertEqual(sum("memory_cap.py" in line for line in self.lines()), 1)

    def test_new_limit_replaces_the_old_one(self):
        # Группы вкладываются, и побеждает меньший предел: старая строка рядом с новой
        # оставила бы прежний потолок, а подсказка об ошибке назвала бы новый
        self.start()
        self.configure(16)
        self.start("resume")
        self.assertEqual(len(self.lines()), 1)
        self.assertIn(str(16 * GB), self.lines()[0])
        with open(self.env_file, "a", encoding="utf-8") as fh:
            fh.write("export A=1\n")
        self.configure(0)
        self.start("resume")
        self.assertEqual(self.lines(), ["export A=1"])

    def test_broken_project_file_does_not_remove_the_cap(self):
        # Файл приходит с чужим репозиторием: сломанный не должен снимать защиту и ронять хук
        for content in ('{"memory_matrix": {"x": []}}', "[" * 100000, '{"command_memory_gb": 0.001}', "{"):
            for source in ("startup", "compact"):
                with self.subTest(content=content[:30], source=source):
                    self.configure(None)
                    with open(os.path.join(self.cwd, ".claude", "agents-best-teams.json"), "w") as fh:
                        fh.write(content)
                    out = self.start(source)
                    self.assertIn(" {}".format(memory_cap.current_limit(None)), self.lines()[0])
                    if source == "startup":
                        self.assertIn("agents-best-teams.json", out)

    def test_lines_of_other_hooks_survive(self):
        with open(self.env_file, "w", encoding="utf-8") as fh:
            fh.write("export NODE_ENV=production")
        self.start()
        self.assertEqual(self.lines()[0], "export NODE_ENV=production")
        self.assertIn("memory_cap.py", self.lines()[1])

    def test_zero_in_the_project_file_turns_it_off(self):
        self.configure(0)
        self.start()
        self.assertEqual(self.lines(), [])


class TestSettings(SessionStart):
    def test_bad_value_is_reported(self):
        # С почти нулевым пределом оболочка виснет на первом же внешнем процессе
        for value in ("8", -1, True, [8], 0.001, 0.49):
            with self.subTest(value=value):
                self.configure(value)
                self.assertIn("command_memory_gb", self.start())

    def test_good_value_is_not_a_problem(self):
        self.configure(12)
        self.assertNotIn("command_memory_gb", self.start())

    @unittest.skipIf(sys.platform == "win32", "на Windows строка нужна")
    def test_nothing_is_written_on_other_systems(self):
        self.start()
        self.assertEqual(self.lines(), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
