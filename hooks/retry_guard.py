#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
retry_guard.py — механическая реализация правила 1 из principles/07-stop-rules.md:
после трёх неудачных попыток одной операции — остановка. И второе: запуск, который
ушёл в фон по таймауту и ещё жив, не начинается второй раз поверх первого.

Три режима:

    --record     на PostToolUseFailure — считает неудачи
    --background на PostToolUse и на TaskStop — помнит зависшие запуски
    (без флага)  на PreToolUse — блокирует четвёртую слепую попытку и повтор зависшего

Ключевая тонкость. Наивный счётчик неудач запрещал бы нормальную работу:
прогон тестов, падающий три раза, пока агент чинит код между прогонами, — это
не петля, а ровно тот цикл, который методология и поощряет. Поэтому счётчик
сбрасывается, если между попытками рабочая копия менялась. Блокируется только
повтор **вслепую** — та же команда при том же состоянии файлов.

Вход:  JSON хука на stdin.
Выход: на PreToolUse — пусто (разрешить) или JSON с deny.
       После команды — пусто или подсказка, что программа упёрлась в потолок памяти.

Зависимости: только стандартная библиотека Python 3.8+.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time

# Тексты для человека — в каталоге сообщений, см. messages.py.
from messages import msg, use_project

DEFAULT_LIMIT = 3
STATE_TTL_S = 3600
# Дольше двух часов Claude Code фоновую задачу не держит
HUNG_TTL_S = 7200
TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def state_path(session_id):
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), "abt-retry-{}.json".format(digest))


def load_state(path, ttl=STATE_TTL_S):
    try:
        if time.time() - os.path.getmtime(path) > ttl:
            return {}
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
    except OSError:
        pass  # Счётчик — удобство, а не корректность.


def command_key(command):
    """Ключ команды: пробелы схлопнуты, чтобы переформатирование не считалось новой попыткой."""
    return hashlib.sha256(re.sub(r"\s+", " ", command).strip().encode("utf-8")).hexdigest()[:16]


# Программы, которые исполняют код проекта: тесты, скрипты, сборки. Повтор ssh, git или
# netstat поверх зависшей команды безобиден - в журналах это половина всех совпадений.
INTERPRETERS = {"python", "python3", "py", "node", "bun", "deno", "ruby", "perl", "php"}
SHELLS = {"bash", "sh", "zsh", "dash"}
RUNNERS = INTERPRETERS | SHELLS | {
    "pytest", "tox", "nox", "uv", "uvx", "poetry", "pipenv", "npm", "npx", "pnpm", "yarn", "tsx", "ts-node",
    "vitest", "jest", "mocha", "playwright", "make", "cmake", "ninja", "cargo", "go", "dotnet",
    "java", "mvn", "mvnw", "gradle", "gradlew", "rspec", "rake", "bundle", "phpunit", "composer",
}
SCRIPT = re.compile(r"\.(py|js|mjs|cjs|ts|sh|rb|pl|php)$", re.I)
# Подробность вывода и остановка на первой ошибке не делают запуск другим
SAME_RUN_FLAGS = re.compile(r"-[qvsx]+|--(quiet|verbose|silent|exitfirst|no-header)|--tb=\w+|-r\w+")
VERSION_FLAGS = {"--version", "-V", "--help"}
VERSION_BY_V = {"node", "npm", "npx", "pnpm", "yarn", "bun", "ruby", "perl", "php"}
INLINE_FLAGS = {"-", "-c", "-e", "--eval", "-p", "--print"}


def folder(path, base):
    """Путь каталога в одном виде: /c/x, C:\\x и c:/x - одно место."""
    path = re.sub(r"^/([a-zA-Z])(?=/|$)", r"\1:/", path.replace("\\", "/"))
    return os.path.normpath(os.path.join(base, path)).replace("\\", "/").lower()


# Переменные, от которых работа программы не меняется: только вид вывода
COSMETIC_VARIABLES = {"PYTHONIOENCODING", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED",
                      "NO_COLOR", "FORCE_COLOR", "CI", "LANG", "LC_ALL", "MSYS_NO_PATHCONV"}


def without_redirects(tokens):
    """(слова команды, файлы ввода, есть ли heredoc): куда идёт вывод, для запуска не важно."""
    from guard import REDIRECTS
    words, inputs, heredoc, operator = [], [], False, ""
    for position, token in enumerate(tokens):
        following = tokens[position + 1] if position + 1 < len(tokens) else ""
        if operator:
            inputs += [token] if operator == "<" else []
            operator = ""
        elif token in REDIRECTS:
            heredoc, operator = heredoc or token.startswith("<<"), token
        elif not (token.isdigit() and following in REDIRECTS):
            words.append(token)
    return words, inputs, heredoc


def launches(command, cwd, depth=0):
    """
    Запуски программ внутри команды: {ключ: как показать человеку}.

    Ключ - каталог, программа, её аргументы, файл ввода и переменные окружения, заданные
    в этой же команде: те же тесты в другой рабочей копии или расчёт с другим SEED -
    разная работа. Куда идёт вывод и насколько он подробен, в ключ не входит. Код прямо
    в команде (`python - <<EOF`, `node -e`) различается только телом, поэтому для него
    в ключ идёт весь вызов.
    """
    # Разбор команд загружается только здесь: хук стоит на каждой команде, а нужен он редко
    from guard import (ASSIGNMENT, basename, command_tokens, expand_assigned, remember_assignments,
                       shell_strings, split_segments)
    found, here, assigned, exported = {}, folder(cwd, ""), {}, {}
    for segment in split_segments(command):
        if remember_assignments(segment, assigned):
            if segment[0] == "export":
                exported.update(ASSIGNMENT.match(token).groups() for token in segment[1:])
            continue
        # Присваивания перед самой командой: SEED=1 python train.py
        own = dict(exported)
        for token in segment:
            if not ASSIGNMENT.match(token):
                break
            own.update([ASSIGNMENT.match(token).groups()])
        words, inputs, heredoc = without_redirects(expand_assigned(command_tokens(segment), assigned))
        if not words:
            continue
        program, args = basename(words[0]).lower(), words[1:]
        if program == "cd" and args:
            here = folder(args[-1], here)
            continue
        strings = shell_strings(words) if program in SHELLS and depth < 3 else []
        for text in strings:
            found.update(launches(text, here, depth + 1))
        if strings:
            continue   # bash -c "pytest" - это запуск pytest
        is_script = SCRIPT.search(words[0]) or (words[0].startswith("$") and any(map(SCRIPT.search, args)))
        if not (program in RUNNERS or is_script) or (args and set(args) <= VERSION_FLAGS) or \
                (args == ["-v"] and program in VERSION_BY_V):
            continue
        inline = heredoc or (program in INTERPRETERS | SHELLS and "-m" not in args and INLINE_FLAGS & set(args))
        kept = [arg for arg in args if not SAME_RUN_FLAGS.fullmatch(arg)]
        variables = sorted("=".join(pair) for pair in own.items() if pair[0] not in COSMETIC_VARIABLES)
        name = command_key("\n".join([here, program, " ".join(kept), " ".join(inputs), " ".join(variables),
                                       command if inline else ""]))
        found.pop(name, None)   # повторный запуск встаёт в конец: порядок нужен remember_background
        found[name] = " ".join(words)
    return found


def launches_of(command, cwd):
    """launches, который не падает: хук стоит на каждой команде, а защиту от опасных держит guard."""
    try:
        return launches(command, cwd)
    except (RecursionError, ValueError):
        return {}


def hung_dir(session_id):
    """Каталог записей о зависших запусках: файл на задачу, чтобы хуки не затирали друг друга."""
    return os.path.splitext(state_path(session_id))[0] + "-hung"


def remember_background(data, session):
    """Запоминает запуск, ушедший в фон по таймауту, и забывает остановленный."""
    tool_input = data.get("tool_input") or {}
    if data.get("tool_name") != "Bash":
        return forget(session, str(tool_input.get("task_id") or tool_input.get("shell_id")))
    response = data.get("tool_response")
    if not isinstance(response, dict) or not response.get("backgroundTaskId") or not response.get("timedOutAfterMs"):
        return None
    runs = launches_of(tool_input.get("command") or "", data.get("cwd") or os.getcwd())
    task = str(response["backgroundTaskId"])
    if not runs or not TASK_ID.fullmatch(task):
        return None
    try:
        # Журнал длинной сессии - гигабайты, а уведомление может появиться только дальше
        start = os.path.getsize(data.get("transcript_path") or "")
    except OSError:
        start = 0
    try:
        os.makedirs(hung_dir(session), exist_ok=True)
    except OSError:
        return None
    # Только последний запуск: шаги перед ним обычно уже закончились. И только отпечаток:
    # в аргументах команды бывают ключи
    save_state(os.path.join(hung_dir(session), task), {"run": list(runs)[-1], "from": start})
    return None


def forget(session, task):
    if TASK_ID.fullmatch(task):
        try:
            os.remove(os.path.join(hung_dir(session), task))
        except OSError:
            pass


def read_hung(session):
    """[(задача, отпечаток запуска, откуда читать журнал)]; устаревшие и повреждённые записи пропускаются."""
    found = []
    try:
        names = sorted(os.listdir(hung_dir(session)))
    except OSError:
        return found
    for name in names:
        record = load_state(os.path.join(hung_dir(session), name), HUNG_TTL_S)
        run, start = (record.get("run"), record.get("from")) if isinstance(record, dict) else (None, 0)
        if isinstance(run, str) and isinstance(start, int) and start >= 0:
            found.append((name, run, start))
    return found


def has_finished(task, transcript, start):
    """
    True, если журнал сессии говорит, что задача завершилась.

    События хука на завершение фоновой задачи нет, уведомление видно только в журнале.
    Отказ TaskStop («задачи уже нет») событием тоже не приходит. У субагента журнал свой,
    рядом с журналом сессии.
    """
    if not transcript:
        return False
    needles = [text.format(task).encode("utf-8") for text in (
        "<task-id>{}</task-id>", "Task {} is not running", "No task found with ID: {}",
        "Successfully stopped task: {}")]
    paths = [(transcript, start)]
    for root, _, names in os.walk(os.path.join(os.path.splitext(transcript)[0], "subagents")):
        paths += [(os.path.join(root, name), 0) for name in names if name.endswith(".jsonl")]
    for path, position in paths:
        try:
            with open(path, "rb") as fh:
                # Журнал короче, чем был, - это уже другой файл, читаем с начала
                fh.seek(position if position <= os.fstat(fh.fileno()).st_size else 0)
                if any(needle in line for line in fh for needle in needles):
                    return True
        except OSError:
            continue
    return False


def still_running(command, cwd, session, transcript):
    """(задача, запуск), если такой же запуск завис в фоне; завершённые задачи забываются."""
    hung = read_hung(session)
    runs = launches_of(command, cwd) if hung else {}
    for task, known, start in hung:
        if known not in runs:
            continue
        if not has_finished(task, transcript, start):
            return task, runs[known]
        forget(session, task)
    return None


MEMORY_ERROR = re.compile(r"\b_?(Array)?MemoryError\b|(heap|runtime:) out of memory|Cannot allocate memory|std::bad_alloc|"
                          r"java\.lang\.OutOfMemoryError|System\.OutOfMemoryException|WinError 1455|"
                          r"fork: Resource temporarily unavailable")


def explain_memory_error(data):
    """Подсказка, что программа упёрлась в потолок памяти: сама она этого не знает."""
    response = data.get("tool_response")
    texts = [data.get("error")] + ([response.get("stdout"), response.get("stderr")]
                                   if isinstance(response, dict) else [])
    if not any(isinstance(text, str) and MEMORY_ERROR.search(text) for text in texts):
        return
    import memory_cap
    from guard import MEMORY_KEY, PROJECT_CONFIG, project_root, read_project_config
    limit = memory_cap.current_limit(read_project_config(project_root(data))[0][MEMORY_KEY])
    if not limit or not launches_of((data.get("tool_input") or {}).get("command") or "", ""):
        return
    sys.stdout.write(json.dumps({"hookSpecificOutput": {
        "hookEventName": data.get("hook_event_name") or "PostToolUse",
        "additionalContext": msg("retry.memory_cap", limit="{:.3g}".format(limit / memory_cap.GB), path=PROJECT_CONFIG),
    }}, ensure_ascii=True))


# Каталоги, которые запасной обход не смотрит: они большие и меняются не от
# правок агента, а обход должен стоить меньше, чем ошибка, которую он ловит.
UNSCANNED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", "target", ".next", ".mypy_cache", ".pytest_cache", ".tox",
}

# Потолок обхода. Отпечаток по части дерева всё равно меняется от правки
# в этой части, а полный обход большого проекта стоил бы дороже пользы.
MAX_SCANNED_FILES = 3000


def directory_fingerprint(cwd):
    """
    Запасной отпечаток для проекта без git: размер и время правки файлов.

    Без него правило вырождалось вне git-репозитория в слепой счётчик и
    обвиняло агента в том, что он ничего не менял, — тогда как он менял.
    Ложное обвинение хуже отсутствия правила: спорить с ним агенту нечем.
    """
    parts = []
    for root, dirs, files in os.walk(cwd):
        dirs[:] = [d for d in dirs if d not in UNSCANNED_DIRS]
        for name in files:
            target = os.path.join(root, name)
            try:
                stat = os.stat(target)
            except OSError:
                continue   # исчез между обходом и stat — не наше дело
            parts.append("{}:{}:{}".format(target, stat.st_size, stat.st_mtime_ns))
        if len(parts) >= MAX_SCANNED_FILES:
            break
    if not parts:
        return ""
    # os.walk порядок не гарантирует, а отпечаток обязан быть устойчивым.
    parts.sort()
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def workspace_fingerprint(cwd):
    """
    Отпечаток рабочей копии. Меняется, когда меняются файлы, — этого достаточно,
    чтобы отличить «чиню и пробую снова» от «повторяю вслепую».

    Считается только когда счётчик уже подошёл к пределу, чтобы не платить
    запуском git за каждый вызов инструмента.
    """
    parts = []
    # porcelain ловит появление, удаление и неотслеживаемые файлы, но не
    # содержимое: у уже изменённого файла строка « M path» остаётся той же
    # после любой следующей правки. Одного его недостаточно — агент, который
    # чинит тот же файл между попытками, выглядел бы повторяющим вслепую.
    # diff добавляет содержимое отслеживаемых правок.
    import subprocess  # дорог при старте, а отпечаток нужен не на каждой команде
    for command in (["git", "status", "--porcelain", "--untracked-files=all"], ["git", "diff", "HEAD"]):
        try:
            result = subprocess.run(
                command, cwd=cwd,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return directory_fingerprint(cwd)   # git недоступен вовсе
        # git diff HEAD падает в репозитории без единого коммита — тогда
        # обходимся porcelain: он там и так покажет всё как неотслеживаемое.
        if result.returncode == 0:
            parts.append(result.stdout)
        elif command[1] == "status":
            return directory_fingerprint(cwd)   # каталог не под git
    # porcelain выше идёт с -uall: без него новый каталог виден одной строкой
    # «?? tests/», а stat каталога от правки файла внутри не меняется (аудит 1.38.1).
    # Неотслеживаемые файлы не попадают ни в porcelain по содержимому
    # (там только «?? path»), ни в diff — а правят их не реже прочих.
    # Читать их целиком незачем: размер и время правки меняются вместе с
    # содержимым и стоят один stat.
    if parts:
        for line in parts[0].decode("utf-8", "replace").splitlines():
            if not line.startswith("??"):
                continue
            target = os.path.join(cwd, line[2:].strip().strip('"'))
            try:
                stat = os.stat(target)
            except OSError:
                continue
            parts.append("{}:{}:{}".format(target, stat.st_size,
                                           stat.st_mtime_ns).encode("utf-8"))

    if not parts:
        return directory_fingerprint(cwd)
    return hashlib.sha256(b"\n".join(parts)).hexdigest()[:16]


def read_input():
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def main():
    parser = argparse.ArgumentParser(description=msg("cli.retry_description"))
    parser.add_argument("--record", action="store_true",
                        help=msg("cli.retry_record"))
    parser.add_argument("--background", action="store_true",
                        help=msg("cli.retry_background"))
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=msg("cli.retry_limit"))
    try:
        args = parser.parse_args()
    except SystemExit as exc:
        if exc.code not in (0, None):
            sys.stderr.write(msg("cli.retry_bad_args"))
            return 0
        raise

    data = read_input()
    if not isinstance(data, dict) or not isinstance(data.get("tool_input") or {}, dict):
        return 0

    if args.background:
        use_project(data.get("cwd") or os.getcwd())
        remember_background(data, str(data.get("session_id") or "no-session"))
        if data.get("tool_name") == "Bash":
            explain_memory_error(data)
        return 0

    if (data.get("tool_name") or "") != "Bash":
        return 0

    command = (data.get("tool_input") or {}).get("command") or ""
    if not command.strip():
        return 0

    session = str(data.get("session_id") or "no-session")
    cwd = data.get("cwd") or os.getcwd()
    use_project(cwd)
    path = state_path(session)
    state = load_state(path)
    key = command_key(command)

    if args.record:
        entry = state.get(key) or {"count": 0}
        entry["count"] += 1
        entry["fingerprint"] = workspace_fingerprint(cwd) if entry["count"] >= args.limit - 1 else ""
        state[key] = entry
        save_state(path, state)
        explain_memory_error(data)
        return 0

    running = still_running(command, cwd, session, data.get("transcript_path"))
    if running:
        return deny(msg("retry.still_running", task=running[0], cmd=running[1][:200]))

    entry = state.get(key)
    if not entry or entry.get("count", 0) < args.limit:
        return 0

    # Между попытками что-то менялось — это не слепой повтор, счётчик обнуляем.
    if entry.get("fingerprint") and workspace_fingerprint(cwd) != entry["fingerprint"]:
        state.pop(key, None)
        save_state(path, state)
        return 0

    state.pop(key, None)   # Блокируем один раз: решение принимает человек, а не счётчик.
    save_state(path, state)

    return deny(msg(
        "retry.blocked",
        n=entry.get("count", args.limit),
        cmd=re.sub(r"\s+", " ", command)[:200],
    ))


def deny(reason):
    """Отказ для PreToolUse."""
    sys.stdout.write(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
