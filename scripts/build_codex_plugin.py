#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сборщик пакета agents-best-teams для OpenAI Codex.

В пакет идёт только слой процесса: процессные скиллы, их чек-листы и подсказка при
старте сессии, когда какой скилл открыть. Защитных хуков и ролей в нём нет: в Codex у
хука нет окна подтверждения `ask`, а роли Codex не получают своих прав.

Что делает:
- копирует выбранные скиллы в codex/agents-best-teams/skills/<скилл>/SKILL.md;
- кладёт нужный скиллу чек-лист рядом, в references/, и ссылается на него
  относительным путём вместо ${CLAUDE_PLUGIN_ROOT};
- переписывает то, что в Codex не сработает или значит другое (хуки, инструменты
  Claude Code, имена моделей Claude);
- пишет манифест .codex-plugin/plugin.json и каталог .agents/plugins/marketplace.json.

Вывод детерминированный: тот же исход - те же байты. Тест
hooks/tests/test_codex_package.py сверяет пакет в репозитории с build().

Запуск:
    python -X utf8 scripts/build_codex_plugin.py
"""

import io
import json
import os
import re
import sys

REPO = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
PACKAGE_REL = "codex/agents-best-teams"
MARKETPLACE_REL = ".agents/plugins/marketplace.json"
GITHUB = "https://github.com/sergvss/agents-best-teams"

# Скилл -> чек-листы, которые кладутся рядом с ним в references/
SKILLS = {
    "clarify-task": ["clarify-task.md"],
    "test-first": ["test-first.md"],
    "debug-root-cause": ["debugging.md"],
    "start-branch": ["branch-workflow.md"],
    "finish-branch": ["branch-workflow.md"],
    "implementation-path": ["implementation-path.md"],
    "planning-checklist": ["planning-checklist.md"],
    "context-checklist": ["context-checklist.md"],
    "tool-checklist": ["tool-checklist.md"],
}

# Чей references/ отвечает на ссылку «`<чек-лист>.md`» из другого чек-листа
OWNER = {
    "clarify-task.md": "clarify-task",
    "test-first.md": "test-first",
    "debugging.md": "debug-root-cause",
    "branch-workflow.md": "start-branch",
    "implementation-path.md": "implementation-path",
    "planning-checklist.md": "planning-checklist",
    "context-checklist.md": "context-checklist",
    "tool-checklist.md": "tool-checklist",
}

# Заметка в начале каждого чек-листа: закрывает упоминания ролей и хуков,
# которые не переписаны поштучно
CODEX_NOTE = (
    "> **Пакет для Codex.** Здесь только процесс: ролей методологии и её защитных хуков в Codex нет. "
    "Где текст называет роль (`code-reviewer`, `qa-tester`, `investigator` и другие), поручи её работу "
    "отдельному агенту через `spawn_agent` или сделай сам и напиши об этом в отчёте. Где текст обещает "
    "окно подтверждения от хука, спроси пользователя сам, до команды.\n"
)

# Точечные замены: (исходный файл, было, стало). Каждая обязана найтись ровно
# один раз - иначе исходник поменялся и замену надо пересмотреть
REPLACEMENTS = [
    # --- скиллы ---
    ("skills/start-branch/SKILL.md",
     "Создавай встроенными средствами платформы — изоляция при вызове роли, `EnterWorktree` для своей сессии, — а не `git worktree add` руками.",
     "Управляемый worktree Codex создаёт только на старте сессии (`codex --worktree`), и запускает её пользователь. Посреди сессии создай его сам от основной ветки — `git worktree add ../<папка> -b <тип>/<имя> <основная>` — и после слияния убери (`git worktree remove <папка>`)."),
    ("skills/finish-branch/SKILL.md",
     "2. **Ревью пройдено**, если его требует Tier. Включён шлюз ревью — коммит кода без одобрения `code-reviewer` откроет окно.",
     "2. **Ревью пройдено**, если его требует Tier."),
    ("skills/finish-branch/SKILL.md",
     "на `git branch -D` и `git worktree remove --force` хук откроет окно.",
     "перед `git branch -D` и `git worktree remove --force` спроси подтверждение сам — защитного хука в Codex нет."),
    ("skills/implementation-path/SKILL.md",
     "5. **Отревьюить** — свежим взглядом или отдельной ролью.",
     "5. **Отревьюить** — свежим взглядом или отдельным агентом."),
    ("skills/implementation-path/SKILL.md",
     "вызови `code-reviewer`, где его требует Tier",
     "поручи ревью отдельному агенту (`spawn_agent`) с задачей ревьюера, где его требует Tier"),
    ("skills/implementation-path/SKILL.md",
     " Если в проекте включён шлюз ревью, коммит кода без его одобрения откроет человеку окно.",
     ""),
    ("skills/debug-root-cause/SKILL.md",
     "Сложный случай — роли `investigator`.",
     "Сложный случай — отдельному агенту (`spawn_agent`) с задачей найти причину, а не исправить."),
    ("skills/tool-checklist/SKILL.md",
     "Специализированный лучше универсального: Grep вместо `grep` через Bash, Read вместо `cat`.",
     "Специализированный лучше универсального: `rg` вместо `grep -r` и `find`, `apply_patch` вместо `sed` и перезаписи файла через shell."),
    ("skills/tool-checklist/SKILL.md",
     "Если методология установлена не плагином, а копированием — тот же файл лежит в `checklists/tool-checklist.md` репозитория. Прочитай его, прежде чем следовать этому чек-листу в спорном случае.",
     "В спорном случае прочитай полный текст, прежде чем следовать этому чек-листу."),
    # --- чек-листы ---
    ("checklists/branch-workflow.md",
     "Как: для роли — изоляция worktree при её вызове (в Claude Code параметр `isolation: \"worktree\"`); для своей сессии — встроенный инструмент платформы (в Claude Code — `EnterWorktree`). Не `git worktree add` руками: worktree, созданный в обход платформы, она не видит и не убирает.",
     "Как: управляемый worktree Codex создаёт только на старте сессии (`codex --worktree`), и запускает её пользователь. Посреди сессии создай его сам — `git worktree add ../<папка> -b <тип>/<имя> <основная>` — и после слияния убери (`git worktree remove <папка>`)."),
    ("checklists/branch-workflow.md",
     " Включён шлюз ревью — коммит кода без одобрения `code-reviewer` откроет окно.",
     ""),
    ("checklists/branch-workflow.md",
     "На `git branch -D` и `git worktree remove --force` защитный хук откроет окно подтверждения.",
     "Перед `git branch -D` и `git worktree remove --force` спроси подтверждение сам: защитного хука в Codex нет."),
    ("checklists/implementation-path.md",
     "Сам себе ты ревьюером не будешь — вызови `code-reviewer` там, где его требует Tier (ниже).",
     "Сам себе ты ревьюером не будешь — поручи ревью отдельному агенту (`spawn_agent`) там, где его требует Tier (ниже)."),
    ("checklists/implementation-path.md",
     "Механическая страховка — шлюз ревью: коммит кода без одобрения `code-reviewer` открывает человеку окно. В Claude Code это `../hooks/review_gate.py`; он выключен по умолчанию и включается файлом `.claude/.review-gate`. Окно — не повод отвечать «да» по привычке: если ревью было, оно закрепляется одобрением, и окна нет.",
     "Механической страховки в Codex нет: шлюз ревью — хук Claude Code, в этот пакет он не входит. Шаг держится только на тебе."),
    ("checklists/implementation-path.md",
     "| Hook заблокировал команду |",
     "| Песочница или правило Codex отказали в команде |"),
    ("checklists/planning-checklist.md",
     "- **Модель:** opus — новая логика и схема данных (или: sonnet — встраивание в экран; haiku — тексты заданы дословно)",
     "- **Модель:** сильная — новая логика и схема данных (или: средняя — встраивание в экран; лёгкая — тексты заданы дословно)"),
    ("checklists/planning-checklist.md",
     "**Модель задачи.** opus —",
     "**Модель задачи.** сильная (самая способная из доступных) —"),
    ("checklists/planning-checklist.md", "; sonnet — встраивание в интерфейс", "; средняя — встраивание в интерфейс"),
    ("checklists/planning-checklist.md", "; haiku — только текст", "; лёгкая — только текст"),
    ("checklists/planning-checklist.md",
     "Замер и обоснование — `../docs/models.md`",
     "Замер на моделях Claude и обоснование — `../docs/models.md`"),
    ("checklists/context-checklist.md",
     "- [ ] Большие файлы читаю с `limit:`, не целиком",
     "- [ ] Большие файлы читаю частями (`sed -n '1,200p'`), не целиком"),
    ("checklists/context-checklist.md", "- [ ] Bash stdout > 500 строк", "- [ ] Вывод shell > 500 строк"),
    ("checklists/tool-checklist.md",
     "Grep вместо `grep` через Bash, Glob вместо `find`, Read вместо `cat`",
     "`rg` вместо `grep -r`, `rg --files` вместо `find`, `apply_patch` вместо `sed` и перезаписи через shell"),
    ("checklists/tool-checklist.md",
     "Специализированный инструмент отдаёт структурированный результат, ограничивает объём сам и не зависит от того, какая оболочка стоит у пользователя: одна и та же команда через Bash на Windows и на macOS ведёт себя по-разному, а Grep — одинаково.",
     "`rg` сам пропускает файлы из `.gitignore` и бинарные, поэтому вывод меньше; `apply_patch` меняет только названные строки и показывает правку диффом, а `sed` с ошибкой в шаблоне молча правит лишнее."),
    ("checklists/tool-checklist.md", "## Read / Glob / Grep — чтение файлов", "## Чтение файлов"),
    ("checklists/tool-checklist.md",
     "- [ ] Если файл большой — начинаю с `limit:` 200 строк или `wc -l` сначала",
     "- [ ] Если файл большой — сначала `wc -l`, потом `sed -n '1,200p'`"),
    ("checklists/tool-checklist.md", "## Edit / Write — запись файлов", "## Запись файлов"),
    ("checklists/tool-checklist.md",
     "- [ ] Я прочитал файл перед редактированием (Edit требует этого явно)",
     "- [ ] Я прочитал файл перед редактированием"),
    ("checklists/tool-checklist.md", "## Bash — выполнение команд", "## Shell — выполнение команд"),
    ("checklists/tool-checklist.md",
     "`rm -rf .` → заблокирует hook, и правильно",
     "`rm -rf .` — никогда: защитного хука, который бы это остановил, в Codex нет"),
    ("checklists/tool-checklist.md", "## Agent — вызов subagent", "## spawn_agent — вызов субагента"),
    ("checklists/tool-checklist.md",
     "- [ ] Вызываю правильного агента по области задачи (не `general-purpose`)",
     "- [ ] Субагенту — одна область задачи, а не «разберись со всем»"),
    ("checklists/tool-checklist.md", "| Bash stdout > 500 строк |", "| Вывод shell > 500 строк |"),
    ("checklists/tool-checklist.md",
     "| Read большого файла | Начать с limit: 200, потом по необходимости |",
     "| Чтение большого файла | Начать с `sed -n '1,200p'`, потом по необходимости |"),
    ("checklists/debugging.md",
     "Сложный случай передай роли `investigator`: её работа — найти причину, а не исправить.",
     "Сложный случай передай отдельному агенту (`spawn_agent`) с задачей найти причину, а не исправить."),
]


# Подсказка «когда какой скилл» при старте сессии. Codex с 0.176 даёт модели только имена
# скиллов, без описаний, и сама она их не открывала: 0 из 5 живых прогонов, с подсказкой - 14 из 15.
# ASCII: консоль Windows портит остальное
PROCESS_HINT = """Development process agents-best-teams. Before you act or answer with a plan, open the matching skill (read its SKILL.md) and follow it:
- a bug or new logic, even one small function - `test-first`
- a plan or a breakdown into tasks is asked for, or the task is bigger than one edit - `planning-checklist`, before you write the plan
- the request leaves open what exactly to build - `clarify-task`
- a failing test or a failure whose cause is unclear - `debug-root-cause`
- a contract changes: API, database schema, several layers together - `implementation-path`
- about to change more than a couple of lines of code on main, master or the default branch - `start-branch`
- a command that deletes or changes data or files in bulk - `tool-checklist`
- handing work to another agent - `context-checklist`
- work on a branch is done - `finish-branch`
The skills add up: new logic on main needs both `start-branch` and `test-first`. A question about the code, or a line-or-two edit that is neither a bug fix nor new logic (a typo, a text, a config value), needs no skill.
"""


def start_hook():
    # Хук только выводит файл: без Python и без решений о правах
    handler = {
        "type": "command",
        "command": 'cat "${PLUGIN_ROOT}/hooks/process.md"',
        # ${...} подставляет Codex; %PLUGIN_ROOT% не раскрылся бы: хук в Windows выполняет PowerShell
        "commandWindows": 'type "${PLUGIN_ROOT}\\hooks\\process.md"',
        "timeout": 10,
    }
    data = {"hooks": {"SessionStart": [{"hooks": [handler]}]}}
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def read_source(rel):
    # Перевод строк приводится к LF: при autocrlf на Windows исходник приходит с CRLF
    with io.open(os.path.join(REPO, rel), encoding="utf-8", newline="") as fh:
        return fh.read().replace("\r\n", "\n")


def apply_replacements(rel, text):
    for source, old, new in REPLACEMENTS:
        if source != rel:
            continue
        count = text.count(old)
        if count != 1:
            raise SystemExit("{}: замена найдена {} раз, нужен 1 - исходник изменился:\n  {}".format(rel, count, old))
        text = text.replace(old, new)
    return text


def github_url(path):
    # Каталог открывается через tree, файл - через blob
    kind = "tree" if path.endswith("/") else "blob"
    return "{}/{}/main/{}".format(GITHUB, kind, path)


def rewrite_repo_paths(text):
    # Пути на файлы репозитория, которых в пакете нет, - на GitHub
    text = re.sub(r"`\.\./((?:principles|docs|hooks|templates)/[^`]*)`",
                  lambda m: "`{}`".format(github_url(m.group(1))), text)
    return re.sub(r"`\$\{CLAUDE_PLUGIN_ROOT\}/((?!checklists/)[^`]+)`",
                  lambda m: "`{}`".format(github_url(m.group(1))), text)


def build_skill(name):
    text = apply_replacements("skills/{}/SKILL.md".format(name), read_source("skills/{}/SKILL.md".format(name)))
    # Чек-лист лежит рядом со скиллом: ссылка относительная, без переменной Claude Code
    text = re.sub(r"`\$\{CLAUDE_PLUGIN_ROOT\}/checklists/([\w-]+\.md)`", r"[references/\1](references/\1)", text)
    text = rewrite_repo_paths(text)
    # Строка про установку копированием в пакете не нужна: чек-лист всегда рядом
    text = re.sub(r"\n\nЕсли методология установлена[^\n]*\n", "\n", text)
    return text


def build_checklist(skill, name):
    text = apply_replacements("checklists/" + name, read_source("checklists/" + name))
    text = rewrite_repo_paths(text)

    # Ссылка на соседний чек-лист - путь в references/ скилла, которому он принадлежит
    def sibling(match):
        owner = OWNER[match.group(1)]
        if match.group(1) in SKILLS[skill]:
            return "`{}`".format(match.group(1))
        return "`../../{}/references/{}`".format(owner, match.group(1))

    text = re.sub(r"`({})`".format("|".join(re.escape(n) for n in sorted(OWNER))), sibling, text)
    # Заметка о Codex - сразу под заголовком
    title, rest = text.split("\n", 1)
    return "{}\n\n{}{}".format(title, CODEX_NOTE, rest)


def manifest():
    version = read_source("VERSION").strip()
    data = {
        "name": "agents-best-teams",
        "version": version,
        "description": "Development process for coding agents: clarify the task, plan, work in a branch, "
                       "test first, debug from the root cause, finish the branch. Process layer only: "
                       "no protective hooks and no roles; the start hook only prints which skill to open. "
                       "Skills are in Russian.",
        "author": {"name": "sergvss", "url": "https://github.com/sergvss"},
        "homepage": GITHUB,
        "repository": GITHUB,
        "license": "MIT",
        "keywords": ["methodology", "workflow", "tdd", "debugging", "planning", "git-branches", "russian"],
        "skills": "./skills/",
        "interface": {
            "displayName": "agents-best-teams",
            "shortDescription": "Development process from request to merged branch",
            "longDescription": "Process skills and checklists from the agents-best-teams methodology: clarify "
                               "the task in one round, plan by Tier, branch before editing, red test first, "
                               "debug from the root cause, finish the branch by the user's choice. "
                               "Protective hooks and agent roles stay in the Claude Code plugin.",
            "developerName": "sergvss",
            "category": "Developer Tools",
            "capabilities": ["Interactive", "Read", "Write"],
            "websiteURL": GITHUB,
        },
    }
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def marketplace():
    data = {
        "name": "sergvss",
        "interface": {"displayName": "sergvss"},
        "plugins": [{
            "name": "agents-best-teams",
            # Путь от корня репозитория: так его читает Codex
            "source": {"source": "local", "path": "./" + PACKAGE_REL},
            "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
            "category": "Developer Tools",
        }],
    }
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def build():
    """Весь пакет в памяти: {путь от корня репозитория: текст}."""
    files = {PACKAGE_REL + "/.codex-plugin/plugin.json": manifest(), MARKETPLACE_REL: marketplace(),
             PACKAGE_REL + "/hooks/hooks.json": start_hook(), PACKAGE_REL + "/hooks/process.md": PROCESS_HINT}
    for skill in sorted(SKILLS):
        files["{}/skills/{}/SKILL.md".format(PACKAGE_REL, skill)] = build_skill(skill)
        for name in SKILLS[skill]:
            files["{}/skills/{}/references/{}".format(PACKAGE_REL, skill, name)] = build_checklist(skill, name)
    return dict(sorted(files.items()))


def write_atomic(path, content):
    # Временный файл рядом и os.replace: прерванная запись не оставит половину файла
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.replace(tmp, path)


def main():
    files = build()
    changed = []
    for rel, content in files.items():
        path = os.path.join(REPO, rel)
        current = read_source(rel) if os.path.isfile(path) else None
        if current != content:
            write_atomic(path, content)
            changed.append(rel)
    # Лишнее в каталоге пакета - след прошлой сборки: пакет целиком генерируется
    package = os.path.join(REPO, PACKAGE_REL)
    removed = []
    for base, _dirs, names in os.walk(package, topdown=False):
        for name in names:
            rel = os.path.relpath(os.path.join(base, name), REPO).replace(os.sep, "/")
            if rel not in files:
                os.remove(os.path.join(base, name))
                removed.append(rel)
        if base != package and not os.listdir(base):
            os.rmdir(base)
    for rel in changed:
        print("записан  " + rel)
    for rel in sorted(removed):
        print("удалён   " + rel)
    print("файлов в пакете: {}, изменено: {}, удалено: {}".format(len(files), len(changed), len(removed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
