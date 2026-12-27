#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
session_start.py — SessionStart-хук: предложить развернуть команду ролей
и выбрать язык сообщений, если он ещё не выбран.

Плагин ставит хуки и скиллы, но не ставит роли: в шаблонах плейсхолдеры под
конкретный проект, и подставить их может только человек или скилл сборки.
Из-за этого после установки легко решить, что «ничего не включилось».

Этот хук закрывает разрыв: при первом запуске в проекте, где команды ещё нет,
он вкладывает в контекст короткую подсказку, и Claude сам предлагает сборку.

Вход:  JSON хука на stdin.
Выход: пусто, если команда уже развёрнута или подсказка отключена;
       JSON с additionalContext, если стоит предложить сборку.

Молчание в настроенном проекте — не оптимизация, а требование: подсказка,
которая повторяется каждую сессию, тратит контекст и приучает её игнорировать.

Зависимости: только стандартная библиотека Python 3.8+.
"""

import json
import os
import re
import sys

# Тексты для человека — в каталоге сообщений, см. messages.py.
from messages import LANG_FILE, SUPPORTED, msg, use_project
# Файл настроек разбирает сам guard.py: правило одно, и разбор тоже один.
from guard import MEMORY_KEY, PROJECT_CONFIG, read_project_config
import memory_cap

# Файл-маркер: пользователь решил, что подсказка не нужна.
OPT_OUT = os.path.join(".claude", ".no-team-setup-prompt")

# Имена ролей методологии. Наличие любой из них означает, что команда уже есть.
# Список сверяется с templates/ тестом: при установке копированием шаблонов рядом нет.
ROLE_NAMES = {
    "pm-orchestrator", "code-reviewer", "dev-backend", "dev-frontend",
    "dev-database", "qa-tester", "browser-tester", "devops",
    "docs-writer", "i18n-keeper", "local-sysops",
    "security-reviewer", "investigator", "design-reviewer", "scope-challenger",
    "finops-engineer", "unit-economics-analyst", "investment-analyst",
    "vendor-auditor", "external-llm-reviewer",
    # Роли вне кода: проект с одними текстами тоже собрал команду.
    "copywriter", "seo-copywriter", "kb-writer", "ads-manager", "web-analyst",
    "product-analyst", "legal-reviewer", "brand-keeper",
}

def duplicate_installation(cwd):
    """
    True, если методология стоит и плагином, и копированием одновременно.

    Тогда каждый хук срабатывает дважды, и это не только шум: счётчик правила
    трёх попыток растёт вдвое быстрее, а записи журнала задваиваются. Признаков
    поломка не подаёт никаких — обе установки по отдельности исправны.

    Определяется по тому, откуда запущен этот файл. Если он и есть проектная
    копия — дубля нет, это обычная ручная установка.
    """
    project_hooks = os.path.join(os.path.abspath(cwd or "."), ".claude", "hooks")
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.normcase(here) == os.path.normcase(project_hooks):
        return False
    return os.path.exists(os.path.join(project_hooks, "guard.py"))


def language_is_chosen(cwd):
    """
    True, если язык сообщений уже задан явно.

    Спрашивать нужно один раз: вопрос, который повторяется каждую сессию,
    приучают игнорировать ровно так же, как и подсказку про сборку команды.
    """
    if (os.environ.get("ABT_LANG") or "").strip().lower()[:2] in SUPPORTED:
        return True
    try:
        with open(os.path.join(cwd, LANG_FILE), encoding="utf-8") as fh:
            return fh.read().strip().lower()[:2] in SUPPORTED
    except OSError:
        return False


def team_is_set_up(cwd):
    """
    True, если в проекте уже есть роли методологии.

    Проверяется имя во frontmatter, а не имя файла: роль могли переименовать
    при адаптации, а поле name остаётся тем, по которому её зовут.
    """
    agents_dir = os.path.join(cwd, ".claude", "agents")
    if not os.path.isdir(agents_dir):
        return False
    try:
        names = os.listdir(agents_dir)
    except OSError:
        return False

    for name in names:
        if not name.endswith(".md"):
            continue
        path = os.path.join(agents_dir, name)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                head = fh.read(2048)
        except OSError:
            continue
        match = re.search(r"^name:\s*([\w-]+)\s*$", head, re.M)
        if match and match.group(1) in ROLE_NAMES:
            return True
    return False


def main():
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    data = {}
    if raw.strip():
        try:
            data = json.loads(raw)
        except ValueError:
            return 0

    cwd = data.get("cwd") or os.getcwd()
    use_project(cwd)
    additions, problems = read_project_config(os.environ.get("CLAUDE_PROJECT_DIR") or cwd)
    cap_memory(additions[MEMORY_KEY])

    # После сжатия контекста - только то, что нужно для продолжения работы.
    # Вопросы начала сессии (язык, сборка команды) здесь были бы шумом
    if data.get("source") == "compact":
        return emit(after_compaction(os.environ.get("CLAUDE_PROJECT_DIR") or cwd))

    # Дубль установки проверяется до опт-аута и повторяется каждую сессию:
    # это не подсказка, а испорченное поведение, и молчать о нём нельзя,
    # пока его не убрали. Остальное — подсказки, их опт-аут гасит.
    parts = []
    if duplicate_installation(cwd):
        parts.append(msg("session.duplicate_install"))

    # Ошибки в файле настроек защиты - тоже до опт-аута и каждую сессию. Хук на
    # них откатывается к умолчаниям молча, чтобы не запереть работу; человек
    # обязан узнать, что его настройка не действует.
    if problems:
        parts.append(msg("session.config_problems", path=PROJECT_CONFIG,
                         problems="\n".join("- " + problem for problem in problems)))

    # Язык спрашивается до опт-аута: файл называется .no-team-setup-prompt и
    # обещает выключить предложение собрать команду, а не всё сразу. Гасить им
    # заодно и выбор языка — значит оставить человека на умолчании, которого
    # он не выбирал, и не сказать ему об этом. Вопрос одноразовый: как только
    # язык задан, он больше не появляется.
    if not language_is_chosen(cwd):
        parts.append(msg("session.language_prompt"))

    # Orca - до опт-аута: это не предложение собрать команду, а знание о среде.
    # Вне Orca команды orchestration нет, и подсказка там была бы шумом
    parts.extend(orca_hints(os.environ.get("CLAUDE_PROJECT_DIR") or cwd))

    if os.path.exists(os.path.join(cwd, OPT_OUT)):
        return emit(parts)

    if not team_is_set_up(cwd):
        parts.append(msg("session.team_setup"))

    return emit(parts)


def cap_memory(project_gb):
    """Просит Claude Code ставить потолок памяти перед каждой командой Bash."""
    env_file = os.environ.get("CLAUDE_ENV_FILE")
    if env_file and sys.platform == "win32":
        try:
            memory_cap.write_line(env_file, memory_cap.current_limit(project_gb))
        except (OSError, UnicodeError):
            pass  # Без потолка сессия работает как раньше, а сломанный старт её запер бы


def orca_hints(project):
    """Подсказки для сессии в Orca; вне Orca команды orchestration нет."""
    orca = os.environ.get("ORCA_CLI_COMMAND")
    if not orca:
        return []
    # Модели проекта важнее: их выбрал человек, а есть ли у него подписка Codex, хук не знает
    own_models = os.path.isfile(os.path.join(project, "agents.config"))
    parts = [msg("session.own_models") if own_models else msg("session.orca", orca=orca),
             msg("session.orca_mail", orca=orca)]
    if os.environ.get("ORCA_CHAT_SCRATCH_DIR"):
        parts.append(msg("session.orca_visuals"))
    return parts


def after_compaction(project):
    """
    Сжатие стёрло часть разговора: счёт раундов, сделанные шаги. Они живут в
    ledger - напоминание его прочитать. calls.md без ledger задачи - не повод:
    это журнал хука, а не задача в работе.
    """
    folder = os.path.join(project, ".agent-ledger")
    try:
        ledgers = sorted(n for n in os.listdir(folder) if n.endswith(".md") and n != "calls.md")
    except OSError:
        ledgers = []
    parts = []
    if ledgers:
        parts.append(msg("session.compact_ledger",
                         files=", ".join(".agent-ledger/" + n for n in ledgers)))
    return parts + orca_hints(project)


def emit(parts):
    """Отдаёт накопленные поводы одним additionalContext или молчит."""
    if not parts:
        return 0

    sys.stdout.write(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "\n\n---\n\n".join(parts),
        }
    }, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
