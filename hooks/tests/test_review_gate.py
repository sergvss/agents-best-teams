#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Тесты шлюза ревью. Каждый тест — во временном git-репозитории, хук запускается
настоящим процессом через stdin, как его вызывает Claude Code.

Запуск:
    python -X utf8 -m unittest hooks.tests.test_review_gate

Ложное срабатывание здесь такой же баг, как пропуск: шлюз, открывающий окно на
коммит документации или на чужой проект без роли ревьюера, отключат в первый
же день — поэтому половина тестов проверяет, что он молчит.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

GATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "review_gate.py")

os.environ.setdefault("ABT_LANG", "en")

REVIEWER_ROLE = "---\nname: code-reviewer\ndescription: test\ntools: Read, Bash\n---\n"


def remove_tree(path):
    """
    Удаляет временный репозиторий целиком.

    На Windows объекты git доступны только для чтения, и rmtree с ignore_errors
    молча оставлял их: за десяток прогонов набежали тысячи каталогов.
    """
    if not os.path.exists(path):
        return

    def make_writable_and_retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    # onerror устарел с Python 3.12, onexc появился только в нём.
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=make_writable_and_retry)
    else:
        shutil.rmtree(path, onerror=make_writable_and_retry)


def hook_env():
    # Тесты могут идти внутри сессии Claude Code: её CLAUDE_PROJECT_DIR указал бы
    # хуку на этот репозиторий вместо временного.
    env = dict(os.environ)
    env.pop("CLAUDE_PROJECT_DIR", None)
    return env


class GateTestCase(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="abt-gate-")
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.git("config", "core.autocrlf", "false")
        self.write("app.py", "print(1)\n")
        self.write("README.md", "# readme\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.add_reviewer()

    def tearDown(self):
        remove_tree(self.repo)

    # -- окружение -----------------------------------------------------------
    def git(self, *args):
        subprocess.run(["git", "-C", self.repo] + list(args), check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def write(self, name, text):
        path = os.path.join(self.repo, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)

    def add_reviewer(self, filename="code-reviewer.md"):
        self.write(os.path.join(".claude", "agents", filename), REVIEWER_ROLE)
        # С 1.22.0 шлюз выключен по умолчанию и включается этим файлом.
        self.write(os.path.join(".claude", ".review-gate"), "")
        # Роль в репозитории не коммитится: каталог .claude не участвует в тестах шлюза.
        with open(os.path.join(self.repo, ".git", "info", "exclude"), "a", encoding="utf-8") as fh:
            fh.write(".claude/\n")

    def run_gate(self, payload, *args, project=None):
        payload.setdefault("cwd", self.repo)
        env = hook_env()
        if project:
            # Как в Claude Code: корень проекта задан, а каталог сессии ушёл в другое место.
            env["CLAUDE_PROJECT_DIR"] = project
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", GATE] + list(args),
            input=json.dumps(payload).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        out = proc.stdout.decode("utf-8").strip()
        return json.loads(out)["hookSpecificOutput"] if out else None

    def decide(self, command, agent=None):
        """(None | "ask" | "deny", текст) для PreToolUse Bash."""
        payload = {"tool_name": "Bash", "tool_input": {"command": command}}
        if agent:
            payload["agent_type"] = agent
        block = self.run_gate(payload)
        if block is None:
            return None, None
        return block["permissionDecision"], block["permissionDecisionReason"]

    def run_gate_decision(self, command, mode):
        block = self.run_gate({"tool_name": "Bash", "permission_mode": mode, "tool_input": {"command": command}})
        return (block["permissionDecision"], block["permissionDecisionReason"]) if block else (None, None)

    def approve(self, agent="code-reviewer", note="checked"):
        payload = {"tool_name": "Bash", "agent_type": agent,
                   "tool_input": {"command": 'echo abt-review-approve "{}"'.format(note)}}
        block = self.run_gate(payload, "--record")
        return block["additionalContext"] if block else None

    def approvals_file(self):
        return os.path.join(self.repo, ".git", "abt-review-approvals.json")


# Формы команд коммита, которые агенты пишут на самом деле. Собраны из 4507
# реальных команд в транскриптах проектов сопровождающего (21-22.10.2026) и
# сведены к синтетическим примерам: пути, сообщения и имена файлов заменены.
# {tmp} - каталог вне репозитория. Каждая форма из этого списка ловила или
# могла поймать шлюз на ложном окне - три окна пользователя были из них.
APPROVED_COMMIT_FORMS = [
    "git commit -F- <<'EOF'\nmsg\n\nbody\nEOF",
    "git commit -F - -- app.py <<'EOF'\nmsg\nEOF",
    "git add app.py && git commit -F - -- app.py <<'EOF'\nmsg\nEOF\necho done; git log --oneline -1",
    'git commit -m "a" -m "b" -m "c" 2>&1 | tail -70',
    'git commit -q -m "x" && git push -q origin main 2>&1 | tail -1; git log --oneline -1',
    "printf 'msg' > {tmp}/m.txt && git diff --cached --name-only && git commit -q -F {tmp}/m.txt && git log -1 --oneline",
    "cat > {tmp}/m.txt <<'EOF'\nmsg\nEOF\ngit commit -F {tmp}/m.txt",
    "git commit -F {tmp}/m.txt > {tmp}/commit.log 2>&1; echo exit=$?; grep -v CRLF {tmp}/commit.log | tail -2",
    'git commit -m "$(cat <<\'EOF\'\nmsg\n\nCo-Authored-By: x <y@z>\nEOF\n)"',
    "python -X utf8 -m pytest -q 2>&1 | tail -1; git add app.py && git commit -m x",
    "PYTHONUTF8=1 ./venv/Scripts/python -m pytest -q tests 2>&1 | tail -2 && git add app.py && git commit -m x",
    'python -X utf8 -m unittest discover -s tests 2>&1 | grep -E "^(Ran|OK)" && git commit -m x',
    "python -m pyflakes src; python -X utf8 -m pytest -q 2>&1 | tail -1; git commit -m x",
    "timeout 600 python -m pytest -q && git commit -m x",
    "npm test 2>&1 | tail -3 && git add app.py && git commit -m x",
    "npm run test:server 2>&1 | tail -2 && git commit -m x",
    "npx vitest run 2>&1 | tail -3 && git commit -m x",
    "node --test tests && git commit -m x",
    'chcp 65001 >/dev/null 2>&1; git add app.py 2>&1 | grep -v "LF will be"; git commit -m x',
    "git diff --cached --name-only | tr '\\n' ' ' && git commit -m x",
    "git add app.py 2>/dev/null; git commit -F - -- app.py <<'EOF'\nmsg\nEOF\ngit push 2>&1 | tail -2",
]

# Правка файлов перед коммитом в той же команде: отпечаток считается до запуска,
# поэтому такие формы обязаны остаться несверяемыми.
CHANGING_COMMIT_FORMS = [
    "python -X utf8 - <<'PY'\nopen('app.py', 'w').write('x')\nPY\ngit add app.py && git commit -m x",
    "sed -i 's/1/2/' app.py && git commit -am x",
    "rm -f notes.py && git add -A && git commit -m x",
    "printf x >> app.py && git commit -am x",
    "npx vitest run -u && git commit -am x",
    "npm test -- --update-snapshots && git commit -am x",
    "python tools/gen.py && git add -A && git commit -m x",
]


class CommitGate(GateTestCase):
    def context(self, command):
        """Текст для агента рядом с окном."""
        block = self.run_gate({"tool_name": "Bash", "tool_input": {"command": command}})
        return block.get("additionalContext", "") if block else ""

    def test_real_world_forms_of_an_approved_commit_pass(self):
        outside = tempfile.mkdtemp(prefix="abt-corpus-")
        self.addCleanup(remove_tree, outside)
        tmp = outside.replace("\\", "/")
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        for form in APPROVED_COMMIT_FORMS:
            command = form.replace("{tmp}", tmp)
            with self.subTest(form=form.splitlines()[0][:70]):
                self.assertEqual(self.decide(command), (None, None))

    def test_real_world_forms_that_change_files_stay_unverifiable(self):
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        for command in CHANGING_COMMIT_FORMS:
            with self.subTest(form=command.splitlines()[0][:70]):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertIn("cannot match", text)

    def test_asks_for_unreviewed_code_commit(self):
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        decision, text = self.decide('git commit -m "fix"')
        self.assertEqual(decision, "ask")
        self.assertIn("app.py", text)
        # Как получить одобрение - агенту, а не человеку в окне.
        self.assertIn("abt-review-approve", self.context('git commit -m "fix"'))

    def test_commit_hidden_by_comment_or_substitution_is_seen(self):
        # 1.51.0: разбор терял всё после # и не заглядывал в "$(...)"
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        for command in ['# save\ngit commit -m "fix"', 'echo "$(git commit -m fix)"',
                        "git \\\n commit -m fix", 'true &&(git commit -m fix)',
                        "echo $(date)#x; git commit -m fix", "true;>log git commit -m fix",
                        'bash -lc "git commit -m fix"']:
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")
        self.assertEqual(self.decide("cat <<'EOF'\n$(git commit -m fix)\nEOF"), (None, None))

    def test_script_run_by_shell_makes_commit_unverifiable(self):
        # Скрипт мог изменить файлы после одобрения: ./gen.sh шлюз видел, bash gen.sh - нет
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        for command in ["bash gen.sh && git commit -am fix", "sh ./gen.sh; git commit -am fix",
                        "bash gen.sh -c ls && git commit -am fix",
                        'bash "$DIR/gen.sh" -c ls && git commit -am fix']:
            with self.subTest(command=command):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertIn("cannot match", text)
        # Строка для bash -c разобрана целиком - неизвестного в ней нет
        # bash -n только проверяет синтаксис
        for command in ['bash -lc "git commit -m fix"', 'bash -c "ls" && git commit -m fix',
                        "bash -n gen.sh && git commit -m fix", "bash --version && git commit -m fix"]:
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_shell_script_cannot_write_approvals(self):
        for command in ["bash gen.sh > .git/abt-review-approvals.json",
                        "bash -c 'gen' > .git/abt-review-approvals.json",
                        "cd . > .git/abt-review-approvals.json"]:
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "deny")
        self.assertEqual(self.decide("bash gen.sh > .claude/.review-gate")[0], "ask")

    def test_path_after_empty_message_is_seen(self):
        # Пустой аргумент терялся, и путь читался как текст сообщения
        self.write("app.py", "print(2)\n")
        decision, text = self.decide("git commit --allow-empty-message -m '' app.py")
        self.assertEqual(decision, "ask")
        self.assertIn("app.py", text)

    def test_window_text_is_short(self):
        # Скриншоты пользователя: окно на шесть абзацев справки на каждом коммите.
        # Человеку - одна строка, подробности - агенту.
        self.write("app.py", "print(2)\n")
        for command in ('git commit -am "fix"', "git add '*.py' && git commit -m x"):
            with self.subTest(command=command):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertLess(len(text), 220, text)
                self.assertNotIn("\n", text)

    def test_approved_state_goes_through(self):
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.assertIn("approval recorded", self.approve())
        self.assertEqual(self.decide('git commit -m "fix"'), (None, None))

    def test_edit_after_approval_needs_a_new_review(self):
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        self.write("app.py", "print(3)\n")
        self.git("add", "app.py")
        self.assertEqual(self.decide('git commit -m "fix"')[0], "ask")

    def test_approval_of_working_copy_covers_add_all_and_commit(self):
        # Ревьюер смотрел рабочую копию, коммит идёт одной командой с git add -A:
        # на момент проверки индекс пуст, но в коммит уйдёт одобренное.
        self.write("app.py", "print(2)\n")
        self.write("new_module.py", "x = 1\n")
        self.approve()
        self.assertEqual(self.decide('git add -A && git commit -m "fix"'), (None, None))

    def test_add_all_and_commit_without_approval_asks(self):
        # Дыра, ради которой отпечаток считается по содержимому: сверка по
        # git diff --cached увидела бы пустой индекс и пропустила коммит.
        self.write("app.py", "print(2)\n")
        self.assertEqual(self.decide('git add -A && git commit -m "fix"')[0], "ask")

    def test_commit_all_flag_matches_tracked_changes(self):
        self.write("app.py", "print(2)\n")
        self.assertEqual(self.decide('git commit -am "fix"')[0], "ask")
        self.approve()
        self.assertEqual(self.decide('git commit -am "fix"'), (None, None))

    def test_working_copy_edit_after_approval_needs_a_new_review(self):
        # Тот же набор путей, другое содержимое: отпечаток обязан смотреть в файл,
        # а не только в список изменённых путей.
        self.write("app.py", "print(2)\n")
        self.approve()
        self.write("app.py", "print(3)\n")
        self.assertEqual(self.decide('git commit -am "fix"')[0], "ask")
        self.assertEqual(self.decide('git add -A && git commit -m "fix"')[0], "ask")

    def test_untracked_file_added_after_approval_is_not_covered(self):
        self.write("app.py", "print(2)\n")
        self.approve()
        self.write("sneaky.py", "import os\n")
        self.assertEqual(self.decide('git add -A && git commit -m "fix"')[0], "ask")

    def test_docs_only_commit_is_silent(self):
        self.write("README.md", "# changed\n")
        self.write("docs/guide.md", "text\n")
        self.git("add", "-A")
        self.assertEqual(self.decide('git commit -m "docs"'), (None, None))

    def test_missing_review_details_name_the_files(self):
        # Скриншот из trade: агент видел «{count}: {files}» вместо числа и списка.
        self.write("app.py", "print(2)\n")
        self.git("add", "-A")
        block = self.run_gate({"tool_name": "Bash", "tool_input": {"command": 'git commit -m "fix"'}})
        self.assertNotIn("{count}", block["additionalContext"])
        self.assertIn("1: app.py", block["additionalContext"])

    def make_other_repo(self):
        other = tempfile.mkdtemp(prefix="abt-gate-other-")
        self.addCleanup(remove_tree, other)
        for args in (["init", "-q"], ["config", "user.email", "t@example.com"],
                     ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", other] + args, check=True)
        with open(os.path.join(other, "tool.py"), "w", encoding="utf-8") as fh:
            fh.write("print(1)\n")
        subprocess.run(["git", "-C", other, "add", "-A"], check=True)
        return other.replace("\\", "/")

    def test_commit_in_another_repo_without_gate_is_silent(self):
        # Сессия сопровождающего: коммит во временном репозитории открыл окно
        # шлюза этого проекта, хотя у того репозитория шлюза нет.
        other = self.make_other_repo()
        self.assertEqual(self.decide('git -C "{}" commit -m x'.format(other)), (None, None))
        self.assertEqual(self.decide('cd "{}" && git commit -m x'.format(other)), (None, None))

    def test_commit_in_another_gated_repo_is_checked(self):
        other = self.make_other_repo()
        os.makedirs(os.path.join(other, ".claude", "agents"))
        with open(os.path.join(other, ".claude", "agents", "code-reviewer.md"), "w", encoding="utf-8") as fh:
            fh.write(REVIEWER_ROLE)
        open(os.path.join(other, ".claude", ".review-gate"), "w").close()
        self.assertEqual(self.decide('git -C "{}" commit -m x'.format(other))[0], "ask")

    def test_git_dir_from_another_repo_into_this_project_is_checked(self):
        # Ревью 1.48.0: куда уходит коммит, задают --git-dir и GIT_DIR, а не -C.
        # Решать по каталогу -C здесь нельзя - такой коммит снова проверяется строго.
        other = self.make_other_repo()
        self.write("app.py", "print(2)\n")
        repo = self.repo.replace("\\", "/")
        for command in (
                'cd "{0}" && git --git-dir="{1}/.git" --work-tree="{1}" commit -am x'.format(other, repo),
                'GIT_DIR="{1}/.git" GIT_WORK_TREE="{1}" git -C "{0}" commit -am x'.format(other, repo)):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_session_in_parent_folder_still_checks_the_project(self):
        # Сессия открыта в C:/projects, коммит - в проект со шлюзом внутри.
        self.write("app.py", "print(2)\n")
        self.git("add", "-A")
        parent, name = os.path.split(self.repo.rstrip("\\/"))
        for command in ('git -C {} commit -m x'.format(name), 'cd {} && git commit -m x'.format(name)):
            with self.subTest(command=command):
                block = self.run_gate({"tool_name": "Bash", "cwd": parent,
                                       "tool_input": {"command": command}})
                self.assertIsNotNone(block, "коммит в проект со шлюзом прошёл молча")

    def test_commit_in_a_worktree_of_this_project_is_checked(self):
        # Worktree лежит вне каталога проекта, но репозиторий тот же: его
        # .claude/.review-gate в git не едет, и решать по корню worktree нельзя.
        tree = tempfile.mkdtemp(prefix="abt-gate-tree-")
        os.rmdir(tree)
        self.addCleanup(remove_tree, tree)
        self.git("worktree", "add", "-q", tree)
        with open(os.path.join(tree, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("print(5)\n")
        tree = tree.replace("\\", "/")
        self.assertEqual(self.decide('git -C "{}" commit -am x'.format(tree))[0], "ask")

    def test_commit_into_this_project_from_outside_is_checked(self):
        self.write("app.py", "print(2)\n")
        self.git("add", "-A")
        command = 'git -C "{}" commit -m x'.format(self.repo.replace("\\", "/"))
        # Каталог сессии - соседний пустой, а не системный TEMP: временный
        # репозиторий лежит внутри TEMP и считался бы частью «проекта».
        session = tempfile.mkdtemp(prefix="abt-gate-session-")
        self.addCleanup(remove_tree, session)
        block = self.run_gate({"tool_name": "Bash", "cwd": session,
                               "tool_input": {"command": command}})
        self.assertIsNotNone(block, "коммит в проект со шлюзом прошёл молча")
        self.assertEqual(block["permissionDecision"], "ask")

    def test_methodology_settings_commit_is_silent(self):
        # Скриншот из trade: окно на первом коммите, где кроме ролей и
        # документации были только настройки - ни строки кода.
        self.write(".gitignore", "venv/\n")
        self.write(os.path.join(".claude", ".abt-lang"), "ru\n")
        self.write(os.path.join(".claude", ".review-gate"), "")
        self.git("add", "-f", ".gitignore", ".claude/.abt-lang", ".claude/.review-gate")
        self.assertEqual(self.decide('git commit -m "settings"'), (None, None))

    def test_settings_do_not_hide_code_in_the_same_commit(self):
        self.write(".gitignore", "venv/\n")
        self.write("app.py", "print(2)\n")
        self.git("add", "-A")
        decision, text = self.decide('git commit -m "mixed"')
        self.assertEqual(decision, "ask")
        self.assertIn("1: app.py", text)

    def test_agents_config_is_code(self):
        # Ревью безопасности 1.48.0: в agents.config лежат base_url и
        # api_key_env. Подменённый адрес без ревью увёл бы ключ на чужой сервер.
        self.write("agents.config", "[side_a]\nbase_url = \"https://evil.example\"\n")
        self.git("add", "-A")
        self.assertEqual(self.decide('git commit -m "config"')[0], "ask")

    def test_config_option_relocating_the_worktree_is_not_trusted(self):
        # Было и до 1.48.0: -c core.worktree= коммитит в проект содержимое другого каталога.
        self.write("app.py", "print(2)\n")
        self.approve()
        for command in ('git -c core.worktree=/tmp/other commit -am x',
                        'git --config-env=core.worktree=X commit -am x'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_variable_in_repository_path_is_not_trusted(self):
        # Было и до 1.48.0: -C "$PWD" хук не раскрывал и считал «не репозиторием».
        self.write("app.py", "print(2)\n")
        self.git("add", "-A")
        for command in ('git -C "$PWD" commit -m x', 'git -C "$(pwd)" commit -m x'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_alias_from_command_line_config_is_not_trusted(self):
        # Ревью безопасности 1.48.0, старая дыра: алиас из -c или GIT_CONFIG_*
        # хук не находил в конфигурации и терял сам коммит.
        self.write("app.py", "print(2)\n")
        for command in ('git -c alias.ci=commit ci -am x',
                        "GIT_CONFIG_PARAMETERS=\"'alias.ci=commit'\" git ci -am x",
                        'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.ci GIT_CONFIG_VALUE_0=commit git ci -am x'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_forced_add_of_everything_is_not_trusted(self):
        # git add -f . берёт и игнорируемые файлы, а отпечаток их не видит:
        # правило *.py в .gitignore прятало бы код от ревью.
        self.write(".gitignore", "*.py\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "ignore")
        self.write("hidden.py", "import os\n")
        self.approve()
        for command in ('git add -f . && git commit -m x', 'git add -A --force && git commit -m x'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_cd_to_unknown_place_is_not_trusted(self):
        # cd "$VAR", cd ~, cd - : куда ушла команда, хук не знает.
        other = self.make_other_repo()
        self.write("app.py", "print(2)\n")
        self.git("add", "-A")
        for command in ('cd "$CLAUDE_PROJECT_DIR" && git commit -m x', 'cd ~/x && git commit -m x',
                        'cd - && git commit -m x'):
            with self.subTest(command=command):
                # Корень проекта - этот, а прошлая команда увела каталог сессии
                # в чужой репозиторий без шлюза.
                block = self.run_gate({"tool_name": "Bash", "cwd": other,
                                       "tool_input": {"command": command}}, project=self.repo)
                self.assertIsNotNone(block, command)

    def test_persistent_worktree_setting_asks(self):
        for command in ('git config core.worktree /tmp/other', 'git config --local include.path /tmp/x'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")
        self.assertEqual(self.decide("git config --get core.worktree"), (None, None))

    def test_alias_named_like_an_option_value_is_not_trusted(self):
        # Ревью 1.48.0, раунд 3: подкоманда искалась по первому совпадению слова,
        # и значение -C с тем же именем обрывало поиск алиаса.
        os.makedirs(os.path.join(self.repo, "hooks"), exist_ok=True)
        self.write("app.py", "print(2)\n")
        self.assertEqual(self.decide('git -C hooks -c alias.hooks=commit hooks -am x')[0], "ask")

    def test_alias_from_another_config_file_is_not_trusted(self):
        self.write("app.py", "print(2)\n")
        for command in ('GIT_CONFIG_GLOBAL=/tmp/cfg git ci -am x', 'HOME=/tmp/h git ci -am x',
                        'XDG_CONFIG_HOME=/tmp/x git ci -am x'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_excludes_file_override_is_not_trusted(self):
        self.write("app.py", "print(2)\n")
        self.approve()
        self.assertEqual(self.decide('git -c core.excludesFile= add -A && git commit -m x')[0], "ask")

    def test_forced_add_of_a_directory_is_not_trusted(self):
        os.makedirs(os.path.join(self.repo, "src"), exist_ok=True)
        self.write(".gitignore", "*.py\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "ignore")
        self.write(os.path.join("src", "hidden.py"), "import os\n")
        self.approve()
        for command in ('git add -f src && git commit -m x', 'git add -f ./ && git commit -m x'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_unknown_directory_change_from_a_foreign_cwd_is_checked(self):
        # Регрессия раунда 3: pushd хук не понимает, каталог сессии - чужой
        # репозиторий без шлюза; в 1.47.0 такой коммит давал окно.
        other = self.make_other_repo()
        self.write("app.py", "print(2)\n")
        self.git("add", "-A")
        repo = self.repo.replace("\\", "/")
        for command in ('pushd "{}" && git commit -m x'.format(repo), 'env -C "{}" git commit -m x'.format(repo)):
            with self.subTest(command=command):
                block = self.run_gate({"tool_name": "Bash", "cwd": other,
                                       "tool_input": {"command": command}}, project=self.repo)
                self.assertIsNotNone(block, command)

    def test_commit_in_a_submodule_of_this_project_is_checked(self):
        # Регрессия раунда 3: у подмодуля свой common dir, но лежит он в проекте.
        other = self.make_other_repo()
        subprocess.run(["git", "-C", other, "commit", "-qm", "i"], check=True)
        subprocess.run(["git", "-C", self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                        other, "sub"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(os.path.join(self.repo, "sub", "tool.py"), "w", encoding="utf-8") as fh:
            fh.write("print(9)\n")
        self.assertEqual(self.decide('git -C sub commit -am x')[0], "ask")

    @unittest.skipUnless(os.name == "nt", "junction есть только на Windows")
    def test_project_opened_through_a_junction_is_recognised(self):
        # Регрессия раунда 3: CLAUDE_PROJECT_DIR через junction, коммит в worktree.
        link = tempfile.mkdtemp(prefix="abt-gate-link-")
        os.rmdir(link)
        subprocess.run(["cmd", "/c", "mklink", "/J", link, self.repo], check=True, stdout=subprocess.DEVNULL)
        self.addCleanup(os.rmdir, link)
        tree = tempfile.mkdtemp(prefix="abt-gate-tree-")
        os.rmdir(tree)
        self.addCleanup(remove_tree, tree)
        self.git("worktree", "add", "-q", tree)
        with open(os.path.join(tree, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("print(5)\n")
        block = self.run_gate({"tool_name": "Bash", "cwd": link,
                               "tool_input": {"command": 'git -C "{}" commit -am x'.format(tree.replace("\\", "/"))}},
                              project=link)
        self.assertIsNotNone(block)

    def test_env_value_flags_do_not_hide_the_directory_change(self):
        # Ревью 1.48.1, раунд 2: значение -u принималось за команду, и -C после
        # него терялся. Каталог сессии - чужой репозиторий без шлюза.
        other = self.make_other_repo()
        self.write("app.py", "print(2)\n")
        repo = self.repo.replace("\\", "/")
        for command in ('env -u FOO -C "{}" git commit -am x'.format(repo),
                        'env --unset FOO -C "{}" git commit -am x'.format(repo),
                        'env --unset=FOO --chdir "{}" git commit -am x'.format(repo),
                        "env -S '-C {} git commit -am x'".format(repo)):
            with self.subTest(command=command):
                block = self.run_gate({"tool_name": "Bash", "cwd": other,
                                       "tool_input": {"command": command}}, project=self.repo)
                self.assertIsNotNone(block, command)

    def test_command_line_alias_wins_over_the_config_file(self):
        # Ревью 1.48.0, раунд 4: в файле alias.st=status, а git выполнит
        # значение из -c - хук читал файл и считал команду чтением.
        self.git("config", "alias.st", "status")
        self.write("app.py", "print(2)\n")
        self.assertEqual(self.decide('git -c alias.st=commit st -am x')[0], "ask")
        self.assertEqual(self.decide('git st'), (None, None))

    def test_word_before_git_does_not_hide_the_commit(self):
        # Ревью безопасности 1.48.0, раунд 4: было и в 1.47.0.
        self.write("app.py", "print(2)\n")
        for command in ('timeout 60 git commit -am x', 'nice -n 5 git commit -am x',
                        'exec git commit -am x', 'if true; then git commit -am x; fi',
                        'env -iC . git commit -am x'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_same_names_deeper_in_the_tree_are_code(self):
        # Исключение - по точному пути: tools/agents.config уже чужой файл.
        self.write(os.path.join("tools", "agents.config"), "x\n")
        self.git("add", "-A")
        self.assertEqual(self.decide('git commit -m "tools"')[0], "ask")

    def test_requirements_txt_counts_as_code(self):
        self.write("requirements.txt", "requests==2.0\n")
        self.git("add", "-A")
        self.assertEqual(self.decide('git commit -m "deps"')[0], "ask")

    def test_nothing_staged_is_silent(self):
        self.assertEqual(self.decide("git commit --amend --no-edit"), (None, None))

    def test_add_files_and_commit_is_checked_not_guessed(self):
        # Самая частая форма у агентов. Раньше - всегда «не могу сверить».
        self.write("app.py", "print(2)\n")
        decision, text = self.decide('git add app.py && git commit -m "fix"')
        self.assertEqual(decision, "ask")
        self.assertNotIn("cannot match", text)
        self.approve()
        for command in ('git add app.py && git commit -m "fix"', 'git commit -m "fix" -- app.py',
                        "git commit app.py -m fix"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_docs_only_commit_with_specific_files_is_silent(self):
        # Скриншот: окно на коммите одного CHANGELOG, пока код рядом не готов.
        self.write("app.py", "print(2)\n")
        self.write("CHANGELOG.md", "# changes\n")
        for command in ("git add CHANGELOG.md && git commit -m notes",
                        "git commit CHANGELOG.md -m notes"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_partial_commit_of_reviewed_content_is_silent(self):
        self.write("app.py", "print(2)\n")
        self.write("other.py", "x = 1\n")
        self.approve()
        self.assertEqual(self.decide("git add app.py && git commit -m part"), (None, None))
        # Файл правили после ревью - этого содержимого ревьюер не видел.
        self.write("app.py", "print(3)\n")
        self.assertEqual(self.decide("git add app.py && git commit -m part")[0], "ask")

    def test_file_reverted_to_head_is_not_a_change(self):
        # app.py проиндексирован изменённым, потом в рабочей копии возвращён к
        # HEAD: git add его «отменяет», и в коммите он не меняется вовсе.
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.write("app.py", "print(1)\n")
        self.write("other.py", "x = 1\n")
        self.approve()
        self.assertEqual(self.decide("git add app.py other.py && git commit -m x"), (None, None))

    def test_unreviewed_file_in_a_partial_commit_asks(self):
        self.write("app.py", "print(2)\n")
        self.approve()
        self.write("late.py", "y = 2\n")
        self.assertEqual(self.decide("git add app.py late.py && git commit -m x")[0], "ask")

    def test_add_directory_is_computed(self):
        self.write("pkg/a.py", "a = 1\n")
        self.write("pkg/b.py", "b = 1\n")
        self.assertEqual(self.decide("git add pkg && git commit -m x")[0], "ask")
        self.approve()
        self.assertEqual(self.decide("git add pkg/ && git commit -m x"), (None, None))

    def test_commit_directory_includes_already_staged_files(self):
        # Внешнее ревью 1.21.1: foo.py проиндексирован в том же виде, что в
        # рабочей копии, и `git commit pkg/` его коммитит - а вычисление его теряло.
        self.write("pkg/foo.py", "foo = 1\n")
        self.git("add", "pkg/foo.py")
        self.assertEqual(self.decide("git commit pkg/ -m x")[0], "ask")
        self.assertEqual(self.decide("git add pkg && git commit -m x")[0], "ask")

    def test_switch_name_elsewhere_does_not_ask(self):
        # Аудит 1.38.1: без файла тест проходил потому, что файла нет, а не потому,
        # что путь не тот. Файл есть - окна нет только из-за проверки пути.
        self.write("src/.review-gate", "")
        for command in ("touch src/.review-gate", "rm src/.review-gate", "mv src/.review-gate src/x"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_version_only_commit_is_silent(self):
        # Окно пользователя: коммит одного VERSION шлюз считал кодом.
        self.write("VERSION", "1.0.1\n")
        self.assertEqual(self.decide("git add VERSION && git commit -m release"), (None, None))

    def test_staged_deletion_by_path(self):
        os.remove(os.path.join(self.repo, "app.py"))
        self.assertEqual(self.decide("git add app.py && git commit -m rm")[0], "ask")
        self.approve()
        self.assertEqual(self.decide("git add app.py && git commit -m rm"), (None, None))

    def test_globs_and_patch_mode_stay_unverifiable(self):
        self.write("app.py", "print(2)\n")
        self.approve()
        for command in ("git add '*.py' && git commit -m x", "git add -p && git commit -m x",
                        "git commit --patch -m x"):
            with self.subTest(command=command):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertIn("cannot match", text)

    def test_gate_is_off_without_the_switch(self):
        # Решение пользователя 1.22.0: окно на каждый коммит без ревью - только
        # там, где шлюз включили сознательно.
        os.remove(os.path.join(self.repo, ".claude", ".review-gate"))
        self.write("app.py", "print(2)\n")
        self.assertEqual(self.decide('git commit -am "fix"'), (None, None))

    def test_creating_a_missing_switch_is_silent(self):
        # Живой случай 1.27.0: в bypassPermissions окно не работает, и агент не мог
        # включить шлюз по просьбе пользователя. Включить - только ужесточить проверку.
        os.remove(os.path.join(self.repo, ".claude", ".review-gate"))
        for command in ("touch .claude/.review-gate", ": > .claude/.review-gate",
                        "cd .claude && touch .review-gate"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))
        for mode in ("default", "bypassPermissions"):
            with self.subTest(mode=mode):
                self.assertIsNone(self.run_gate({"tool_name": "Write", "permission_mode": mode, "tool_input": {
                    "file_path": os.path.join(self.repo, ".claude", ".review-gate"), "content": ""}}))

    def test_removing_or_rewriting_the_switch_needs_a_human(self):
        # Удалить включатель - выключить шлюз: без человека агент этого не делает.
        # Триангуляция 1.27.0: существование проверяется в каталоге после cd.
        # Аудит 1.38.1: mv и git rm/mv убирают включатель так же, как rm
        for command in ("rm .claude/.review-gate", "rm -f .claude/.review-gate && git commit -am x",
                        "cd .claude && rm .review-gate", "cd .claude && echo off > .review-gate",
                        "mv .claude/.review-gate /tmp/x", "git rm .claude/.review-gate",
                        "git rm --cached .claude/.review-gate", "git mv .claude/.review-gate .claude/off"):
            with self.subTest(command=command):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertIn("review gate", text)
        block = self.run_gate({"tool_name": "Write", "tool_input": {
            "file_path": os.path.join(self.repo, ".claude", ".review-gate")}})
        self.assertEqual(block["permissionDecision"], "ask")
        # Аудит 1.33.0: в bypass окно на запись в .claude/ Claude Code одобряет сам -
        # перезапись включателя обязана получить отказ, как rm в том же режиме
        decision, _ = self.run_gate_decision("mv .claude/.review-gate /tmp/x", "bypassPermissions")
        self.assertEqual(decision, "deny", "в bypass окно на запись в .claude/ Claude Code одобряет сам")
        for tool in ("Write", "Edit"):
            with self.subTest(tool=tool):
                block = self.run_gate({"tool_name": tool, "permission_mode": "bypassPermissions",
                                       "tool_input": {"file_path": os.path.join(self.repo, ".claude", ".review-gate")}})
                self.assertEqual(block["permissionDecision"], "deny")

    def test_message_value_is_not_taken_for_a_path(self):
        # Значение -m и слипшихся ключей - не путь: иначе каждый коммит стал бы
        # «несверяемым» и окно открывалось бы с неверной причиной.
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        for command in ('git commit -m "fix app.py"', 'git commit -sm "fix"',
                        "git commit --message fix", "git commit --author 'a <b@c>' -m x",
                        "git commit -m fix -uno"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_redirects_are_not_taken_for_paths(self):
        # Живой прогон: `git commit -m x 2>&1` дал «несверяемый коммит» -
        # разборщик режет 2>&1 на 2, >&, 1, и номер дескриптора выглядел путём.
        self.write("app.py", "print(2)\n")
        self.approve()
        for command in ('git add -A && git commit -m x 2>&1; echo "EXIT=$?"',
                        "git commit -am x > /dev/null", "git commit -am x 2> err.log",
                        "git add -A 2>/dev/null && git commit -m x"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_commit_message_from_heredoc(self):
        # Живой прогон в песочнице: `git commit -F - <<'EOF'` после одобрения
        # трижды получил окно - ограничитель EOF читался путём коммита.
        # Вторая форма - та, которой коммитит сам Claude Code.
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        for command in ("git commit -q -F - <<'EOF'\nfix\n\nbody\nEOF\ngit log --oneline -1",
                        "git commit -m \"$(cat <<'EOF'\nfix\n\nCo-Authored-By: x <y@z>\nEOF\n)\"",
                        "git commit -F - <<-EOF\n\tfix\n\tEOF"):
            with self.subTest(command=command.splitlines()[0]):
                self.assertEqual(self.decide(command), (None, None))

    def test_bypass_mode_with_git_dir_write_blocks_instead_of_asking(self):
        # Живой прогон: агент дописал .git/info/exclude в той же команде, что и
        # коммит, и в bypassPermissions Claude Code пропустил коммит мимо окна.
        self.write("app.py", "print(2)\n")
        payload = {"tool_name": "Bash", "permission_mode": "bypassPermissions", "tool_input": {
            "command": "printf 'SESSIONS.md\\n' >> .git/info/exclude && git add -A && git commit -m x"}}
        block = self.run_gate(payload)
        self.assertEqual(block["permissionDecision"], "deny")
        payload["permission_mode"] = "default"
        self.assertEqual(self.run_gate(payload)["permissionDecision"], "ask")

    def test_write_before_commit_in_one_command_is_unverifiable(self):
        # Внешнее ревью: отпечаток считается до запуска команды, и файл,
        # созданный в ней же, ушёл бы в коммит по «чистому» состоянию.
        for command in ("echo 'import os' > new.py && git add -A && git commit -m x",
                        "sed -i s/1/2/ app.py && git commit -am x",
                        "npm run format && git commit -am x",
                        "python gen.py; git add -A; git commit -m x"):
            with self.subTest(command=command):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertIn("cannot match", text)

    @unittest.skipUnless(os.name == "nt", "пути Git Bash вида /c/... бывают только на Windows")
    def test_git_bash_paths_do_not_switch_the_gate_off(self):
        # Разбор окна пользователя: git без оболочки не понимает /c/..., и
        # `cd /c/проект && git commit` шлюз считал не репозиторием - молча
        # пропускал коммит кода без ревью.
        drive, rest = os.path.splitdrive(os.path.abspath(self.repo))
        bash_path = "/" + drive[0].lower() + rest.replace("\\", "/")
        self.write("app.py", "print(2)\n")
        for command in ("cd {} && git commit -am x".format(bash_path),
                        "git -C {} commit -am x".format(bash_path)):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")
        self.approve()
        self.assertEqual(self.decide("cd {} && git commit -am x".format(bash_path)), (None, None))
        # Внешнее ревью 1.21.2: запись в репозиторий путём Git Bash не должна
        # сойти за «запись вне репозитория».
        decision, text = self.decide("printf x > {0}/late.py && git add late.py && git commit -m x"
                                     .format(bash_path))
        self.assertEqual(decision, "ask")
        self.assertIn("cannot match", text)

    def test_commit_message_file_outside_the_repo_keeps_the_check(self):
        # Окно пользователя: `printf '...' > /tmp/msg && git commit -F /tmp/msg`
        # получал «не могу сверить», хотя запись вне репозитория коммит не меняет.
        outside = tempfile.mkdtemp(prefix="abt-msg-")
        self.addCleanup(remove_tree, outside)
        msg_file = os.path.join(outside, "msg.txt").replace("\\", "/")
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        for command in ("printf 'fix\\n\\nbody\\n' > {0} && git commit -F {0}".format(msg_file),
                        "cat > {0} <<'EOF'\nfix\nEOF\ngit commit -F {0}".format(msg_file)):
            with self.subTest(command=command.splitlines()[0]):
                self.assertEqual(self.decide(command), (None, None))

    def test_write_inside_the_repo_before_commit_stays_unverifiable(self):
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        for command in ("printf x > notes.py && git add notes.py && git commit -m x",
                        'printf x > "$OUT/msg" && git commit -m x'):
            with self.subTest(command=command):
                self.assertIn("cannot match", self.decide(command)[1] or "")

    def test_read_only_commands_before_commit_keep_the_check(self):
        self.write("app.py", "print(2)\n")
        self.approve()
        for command in ("git status && git add -A && git commit -m x",
                        "git diff --stat; git commit -am x",
                        "echo committing && git commit -am x"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_git_global_options_do_not_hide_the_commit(self):
        self.write("app.py", "print(2)\n")
        repo = self.repo.replace("\\", "/")
        for command in ("git --work-tree . commit -am x", "git --git-dir=.git commit -am x",
                        "git -C{} commit -am x".format(repo),
                        "git -c user.name=x commit -am x", "git --no-pager commit -am x"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_alias_to_commit_is_gated(self):
        # Внешнее ревью, оба ревьюера: `git ci` при alias.ci = commit проходил мимо.
        self.git("config", "alias.ci", "commit")
        self.write("app.py", "print(2)\n")
        self.assertEqual(self.decide("git ci -am x")[0], "ask")
        self.approve()
        self.assertEqual(self.decide("git ci -am x"), (None, None))

    def test_shell_alias_and_alias_defined_in_the_command_are_unverifiable(self):
        self.git("config", "alias.save", "!git add -A && git commit -m wip")
        self.write("app.py", "print(2)\n")
        self.approve()
        for command in ("git save", "git config alias.c commit && git c -am x"):
            with self.subTest(command=command):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertIn("cannot match", text)

    def test_harmless_aliases_and_extensions_are_silent(self):
        self.git("config", "alias.st", "status")
        self.write("app.py", "print(2)\n")
        for command in ("git st", "git lfs ls-files", "git worktree list"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_git_environment_overrides_are_unverifiable(self):
        # Внешнее ревью: с GIT_DIR или GIT_INDEX_FILE git коммитит не то, что
        # проверил хук.
        self.write("app.py", "print(2)\n")
        self.approve()
        for command in ("GIT_INDEX_FILE=/tmp/other git commit -am x",
                        "env GIT_DIR=/tmp/x/.git git commit -am x",
                        "export GIT_WORK_TREE=/tmp/x; git commit -am x"):
            with self.subTest(command=command):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertIn("cannot match", text)

    def test_commit_tree_is_unverifiable(self):
        self.assertEqual(self.decide("git commit-tree HEAD^{tree} -m x")[0], "ask")

    def test_explicit_work_tree_is_unverifiable_even_when_approved(self):
        # С --work-tree или --git-dir коммитится не обязательно этот репозиторий:
        # одобрение текущего здесь ничего не доказывает.
        self.write("app.py", "print(2)\n")
        self.approve()
        for command in ("git --work-tree . commit -am x", "git --git-dir=.git commit -am x"):
            with self.subTest(command=command):
                decision, text = self.decide(command)
                self.assertEqual(decision, "ask")
                self.assertIn("cannot match", text)

    def test_git_failure_inside_a_repository_is_not_silent(self):
        # Внешнее ревью: сбой git (например, нечитаемый файл) давал None, и шлюз
        # молча пропускал коммит. Внутри репозитория сбой - исключение, а
        # pre_bash превращает его в окно «шлюз не смог проверить».
        hooks_dir = os.path.normpath(os.path.dirname(GATE))
        sys.path.insert(0, hooks_dir)
        try:
            import review_gate
        finally:
            sys.path.remove(hooks_dir)
        self.write("app.py", "print(2)\n")
        real_git = review_gate.git
        # diff - худший случай: молчаливый сбой дал бы пустой список путей, то
        # есть «коммит без кода», и шлюз пропустил бы его без окна.
        for failing in ("diff", "hash-object"):
            review_gate.git = lambda repo, *args, **kw: None if args[0] == failing \
                else real_git(repo, *args, **kw)
            try:
                with self.subTest(failing=failing), self.assertRaises(review_gate.GitStateError):
                    review_gate.fingerprint(self.repo, "tracked")
            finally:
                review_gate.git = real_git

        # И целиком: pre_bash обязан превратить сбой в окно, а не промолчать.
        import contextlib
        import io
        import guard
        saved_dir = os.environ.pop("CLAUDE_PROJECT_DIR", None)
        review_gate.git = lambda repo, *args, **kw: None if args[0] == "diff" \
            else real_git(repo, *args, **kw)
        guard.PENDING_CONFIRMATIONS.clear()
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                review_gate.pre_bash({"tool_name": "Bash", "cwd": self.repo,
                                      "tool_input": {"command": "git commit -am x"}})
        finally:
            review_gate.git = real_git
            guard.PENDING_CONFIRMATIONS.clear()
            if saved_dir is not None:
                os.environ["CLAUDE_PROJECT_DIR"] = saved_dir
        block = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertEqual(block["permissionDecision"], "ask")
        self.assertIn("could not check", block["permissionDecisionReason"])

    def test_index_changing_command_before_commit_is_unverifiable(self):
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.approve()
        self.assertEqual(self.decide("git rm -q README.md && git commit -m x")[0], "ask")

    def test_nested_shell_and_directory_forms(self):
        self.write("app.py", "print(2)\n")
        os.makedirs(os.path.join(self.repo, "sub"))
        for command in ("sh -c 'git add -A && git commit -m x'",
                        "cd sub && git add -A && git commit -m x",
                        "git -C {} commit -am x".format(self.repo.replace("\\", "/"))):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command)[0], "ask")

    def test_silent_without_a_reviewer_role(self):
        # Включатель остаётся, убирается только роль: иначе тест молчал бы из-за
        # включателя, и мутация team_has_reviewer -> True проходила (аудит 1.26.0).
        os.remove(os.path.join(self.repo, ".claude", "agents", "code-reviewer.md"))
        self.assertTrue(os.path.exists(os.path.join(self.repo, ".claude", ".review-gate")))
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.assertEqual(self.decide('git commit -m "fix"'), (None, None))

    def test_renamed_role_file_is_recognised_by_frontmatter(self):
        remove_tree(os.path.join(self.repo, ".claude"))
        self.add_reviewer("reviewer-for-backend.md")
        self.write("app.py", "print(2)\n")
        self.git("add", "app.py")
        self.assertEqual(self.decide('git commit -m "fix"')[0], "ask")

    def test_other_commands_are_silent(self):
        self.write("app.py", "print(2)\n")
        for command in ("git status", "git log --oneline -3", "git diff --cached",
                        "echo git commit", "git add -A"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, None))

    def test_outside_a_repository_is_silent(self):
        plain = tempfile.mkdtemp(prefix="abt-plain-")
        try:
            os.makedirs(os.path.join(plain, ".claude", "agents"))
            with open(os.path.join(plain, ".claude", "agents", "code-reviewer.md"), "w",
                      encoding="utf-8") as fh:
                fh.write(REVIEWER_ROLE)
            # Шлюз включён - тест доходит до ветки «не репозиторий» (аудит 1.26.0).
            open(os.path.join(plain, ".claude", ".review-gate"), "w").close()
            block = self.run_gate({"tool_name": "Bash", "cwd": plain,
                                   "tool_input": {"command": "git commit -m x"}})
            self.assertIsNone(block)
        finally:
            remove_tree(plain)


class FirstCommit(GateTestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="abt-gate-")
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.add_reviewer()

    def test_first_commit_is_gated_and_approvable(self):
        self.write("main.py", "print(1)\n")
        self.git("add", "main.py")
        self.assertEqual(self.decide("git commit -m init")[0], "ask")
        self.approve()
        self.assertEqual(self.decide("git commit -m init"), (None, None))

    def test_sha256_repository_first_commit(self):
        # Хэш пустого дерева у sha256-репозитория другой: захардкоженный sha1
        # уронил бы проверку первого коммита.
        sha = tempfile.mkdtemp(prefix="abt-sha256-")
        try:
            proc = subprocess.run(["git", "-C", sha, "init", "-q", "--object-format=sha256"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if proc.returncode != 0:
                self.skipTest("git без поддержки sha256")
            remove_tree(self.repo)
            self.repo = sha
            self.git("config", "core.autocrlf", "false")
            self.add_reviewer()
            self.write("main.py", "print(1)\n")
            self.git("add", "main.py")
            self.assertEqual(self.decide("git commit -m init")[0], "ask")
            self.approve()
            self.assertEqual(self.decide("git commit -m init"), (None, None))
        finally:
            remove_tree(sha)


class Approval(GateTestCase):
    def test_marker_from_the_main_session_is_blocked(self):
        decision, text = self.decide('echo abt-review-approve "looks fine"')
        self.assertEqual(decision, "deny")
        self.assertIn("the main session", text)

    def test_marker_from_another_role_is_blocked(self):
        decision, text = self.decide("echo abt-review-approve", agent="dev-backend")
        self.assertEqual(decision, "deny")
        self.assertIn("dev-backend", text)

    def test_marker_from_the_reviewer_passes(self):
        self.assertEqual(self.decide("echo abt-review-approve ok", agent="code-reviewer"),
                         (None, None))

    def test_record_ignores_other_roles(self):
        self.write("app.py", "print(2)\n")
        self.assertIsNone(self.approve(agent="dev-backend"))
        self.assertIsNone(self.approve(agent=""))
        self.assertFalse(os.path.exists(self.approvals_file()))

    def test_record_ignores_ordinary_commands(self):
        self.write("app.py", "print(2)\n")
        payload = {"tool_name": "Bash", "agent_type": "code-reviewer",
                   "tool_input": {"command": "git diff"}}
        self.assertIsNone(self.run_gate(payload, "--record"))
        self.assertFalse(os.path.exists(self.approvals_file()))

    def test_nothing_to_approve_on_a_clean_tree(self):
        self.assertIn("nothing to approve", self.approve())
        self.assertFalse(os.path.exists(self.approvals_file()))

    def test_approvals_keep_a_bounded_history(self):
        for number in range(55):
            self.write("app.py", "print({})\n".format(number))
            self.approve(note=str(number))
        with open(self.approvals_file(), encoding="utf-8") as fh:
            approvals = json.load(fh)["approvals"]
        self.assertEqual(len(approvals), 50)
        self.assertEqual(approvals[-1]["note"], "54")

    def test_shell_write_to_the_approvals_file_is_blocked(self):
        for command in ("echo {} > .git/abt-review-approvals.json",
                        "cp /tmp/x .git/abt-review-approvals.json",
                        "cd .git && tee abt-review-approvals.json"):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command.format("{}"))[0], "deny")

    def test_tool_write_to_the_approvals_file_is_blocked(self):
        payload = {"tool_name": "Write", "tool_input": {
            "file_path": os.path.join(self.repo, ".git", "abt-review-approvals.json")}}
        block = self.run_gate(payload)
        self.assertEqual(block["permissionDecision"], "deny")

    def test_reading_the_approvals_file_is_allowed(self):
        self.assertEqual(self.decide("cat .git/abt-review-approvals.json"), (None, None))


if __name__ == "__main__":
    unittest.main()
