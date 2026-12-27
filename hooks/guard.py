#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
guard.py — защитные PreToolUse-хуки для команды агентов.

Механические инварианты: то, что нельзя доверять промпту, проверяется кодом.
Обоснование — principles/09-mechanical-invariants.md, классы риска — principles/03.

Вход:  JSON хука на stdin.
Выход: пусто = разрешить; JSON с permissionDecision=deny = заблокировать;
       JSON с permissionDecision=ask = спросить человека в окне Claude Code.
       Код возврата всегда 0 — решение передаётся через JSON, а не через exit 2.

Зависимости: только стандартная библиотека Python 3.8+.
Работает одинаково на Windows и POSIX — намеренно одна реализация вместо
двух шелловых, которые пришлось бы держать в синхроне.

Запуск:
    python guard.py --rules fs,git,sql,env,memory
    python guard.py                # то же самое: без --rules включены все
"""

import argparse
import fnmatch
import json
import os
import posixpath
import re
import shlex
import sys

# Тексты для человека живут в каталоге, а не здесь: язык выбирается
# пользователем, и правило не должно зависеть от того, какой он выбрал.
try:
    from messages import msg, use_project
except ImportError:
    # Отказ, а не падение. Код 1 хук роняет, но вызов пропускает - защита
    # снимается тихо, и об этом никто не узнаёт. Код 2 блокирует, поэтому
    # неполная установка видна с первой же команды, как и обещает install.md.
    # Текст здесь на обоих языках: каталога сообщений как раз и нет. Байтами
    # в UTF-8: конфигурация зовёт python без -X utf8, и на Windows stderr в
    # cp1252 превращал русскую строку в мусор (аудит 1.26.0).
    text = ("BLOCKED: messages.py is missing next to guard.py. "
            "Copy every hooks/*.py file, not guard.py alone.\n"
            "BLOCKED: рядом с guard.py нет messages.py. "
            "Копировать нужно все файлы hooks/*.py, а не один guard.py.\n")
    getattr(sys.stderr, "buffer", None) and sys.stderr.buffer.write(text.encode("utf-8")) \
        or sys.stderr.write(text)
    sys.exit(2)

# Инструменты, которые пишут в файлы. Read сюда намеренно не входит.
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

# Из них те, что создают файл, а не правят существующий. Набор задан отдельно,
# чтобы матрица ниже не перечисляла инструменты поимённо: именно перечисление
# оставило NotebookEdit вне запретов и открыло ролям запись тетрадей куда угодно.
CREATE_TOOLS = {"Write", "NotebookEdit"}

# Цели, по которым rm -rf недопустим ни при каких обстоятельствах.
DANGEROUS_RM_TARGETS = {
    "/", "/*", "~", "~/", "~/*", ".", "./", "./*", "..", "../", "*",
}

# SQL проверяется только у известных клиентов БД. Иначе хук срабатывал бы на
# любом grep по слову DELETE и был бы отключён пользователем в первый же день.
DB_CLIENTS = {
    "psql", "mysql", "mariadb", "sqlite3", "clickhouse-client",
    "mongosh", "pgcli", "mycli", "cockroach",
}

# Обёртки, которые стоят перед настоящей командой и не меняют её сути.
COMMAND_WRAPPERS = {"sudo", "env", "time", "nohup", "nice", "doas", "command", "xargs",
                    # Ревью безопасности 1.48.0, раунд 4: `timeout 60 rm -rf /` и
                    # `exec rm -rf /` проходили мимо всех правил.
                    "timeout", "exec", "stdbuf", "ionice",
                    # Ревью безопасности 1.48.1: запускают команду без своих позиционных
                    # аргументов. Обёртки с ними (flock <файл>, chroot <каталог>) - в бэклоге.
                    "chronic", "setsid", "unbuffer", "caffeinate"}

# Флаги обёрток, забирающие значение отдельным токеном: sudo -u root rm ...
WRAPPER_FLAGS_WITH_VALUE = {"-u", "--user", "-g", "--group", "-C", "--chdir"}

# Свои флаги со значением у части обёрток. Общий набор им не подходит: -n у
# nice забирает число, а у sudo это флаг без значения, и `sudo -n rm` проглотил
# бы rm.
WRAPPER_OWN_FLAGS = {
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "exec": {"-a"},
    # env -u NAME: значение - отдельный токен; --unset у общего набора не было,
    # и `env --unset FOO rm -rf /` прятал rm за FOO (ревью 1.48.1).
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    # /usr/bin/time -o out rm: у GNU time -o забирает файл (ревью 1.48.1).
    "time": {"-o", "--output", "-f", "--format"},
    # Только обязательные значения: у -e, -i, -l, --max-lines значение необязательное
    # и бывает лишь склеенным - следующий токен они не забирают (ревью 1.48.1, раунд 2).
    "xargs": {"-n", "--max-args", "-I", "-L", "-P", "--max-procs", "-s", "--max-chars",
              "-d", "--delimiter", "-E", "-a", "--arg-file", "--process-slot-var"},
    "sudo": {"-u", "--user", "-g", "--group", "-C", "--close-from", "-p", "--prompt", "-D", "--chdir",
             "-r", "--role", "-t", "--type", "-T", "--command-timeout", "-R", "--chroot",
             "-h", "--host", "-U", "--other-user"},
}

# Ключевые слова оболочки перед командой: `if true; then rm -rf /; fi` делится
# на сегменты, и сегмент начинается с then - команда пряталась за ним.
SHELL_KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "coproc", "function"}

# Оболочки, запускающие вложенную команду строкой: sh -c "rm -rf /".
SHELL_WRAPPERS = {"sh", "bash", "zsh", "dash", "ksh", "ash"}

# Операторы, разделяющие самостоятельные команды. Перенаправления (> и >>)
# сюда не входят намеренно: они нужны правилу env внутри сегмента.
# Подстановки `...` и $(...) раньше заменяет метками read_shell.
SEGMENT_SEPARATORS = {";", "|", "||", "&&", "&", "|&", ";;", "(", ")"}
# Метка настоящего разделителя: '&&' в кавычках - обычный аргумент, а не оператор
SEPARATOR_MARK = "\1"
# Все операторы, от длинных к коротким: read_shell отделяет их пробелами
OPERATORS = re.compile(r"&>>|&&|\|\||\|&|;;|&>|>>|>\||>&|<<|<&|<>|[;<>|&]")
# Перенаправления вывода: за ними стоит файл, в который пишут
OUTPUT_REDIRECTS = (">", ">>", ">|", "&>", "&>>", ">&")
REDIRECTS = OUTPUT_REDIRECTS + ("<", "<<", "<<<", "<<-", "<&", "<>")

# Глобальные ключи git, забирающие значение отдельным токеном: git -C <путь> push.
GIT_GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                         "--config-env", "--super-prefix"}

# Глубина раскрытия вложенных sh -c и подстановок. Глубже хук не разбирает,
# а показывает команду человеку: в обычной работе столько уровней не бывает.
MAX_NESTING = 10

# Примеры конфигов коммитятся намеренно и секретов не содержат.
ENV_ALLOWED = {".env.example", ".env.sample", ".env.template", ".env.dist"}

# Матрица из checklists/permission-checklist.md, выраженная кодом.
# Для каждой роли: какие инструменты записи ей НЕ положены и куда всё же можно.
# Ключ роли — значение agent_type в JSON хука.
MEMORY_MATRIX = {
    "pm-orchestrator": WRITE_TOOLS,
    "code-reviewer": WRITE_TOOLS,
    # Роли-аналитики: смотрят и ставят диагноз, но не правят. Память им нужна,
    # поэтому поле memory включено — и поэтому же нужен этот возврат ограничений.
    "security-reviewer": WRITE_TOOLS,
    "investigator": WRITE_TOOLS,
    "design-reviewer": WRITE_TOOLS,
    "scope-challenger": WRITE_TOOLS,
    # Финансовые роли: тоже смотрят и считают, ничего не правят.
    "finops-engineer": WRITE_TOOLS,
    "unit-economics-analyst": WRITE_TOOLS,
    "investment-analyst": WRITE_TOOLS,
    "vendor-auditor": WRITE_TOOLS,
    # Ревьюеры текстов вне кода: правовые риски и бренд. Находят и возвращают
    # автору, сами не правят - как code-reviewer и design-reviewer.
    "legal-reviewer": WRITE_TOOLS,
    "brand-keeper": WRITE_TOOLS,
    # browser-tester правит тест-артефакты: в зоне E2E ему открыты все
    # инструменты записи, за её пределами — ни один.
    "browser-tester": WRITE_TOOLS,
    # devops и local-sysops правят существующие файлы, но не создают новые.
    # NotebookEdit здесь вместе с Write не по формальности: тетрадь — такой же
    # файл, и роль, которой нельзя создать .py, не должна создавать .ipynb.
    # Перечисление инструментов поимённо уже один раз оставило дыру.
    "devops": CREATE_TOOLS,
    "local-sysops": CREATE_TOOLS,
    # qa-tester пишет законно - Edit и Write у неё в tools, - но только тесты.
    # Граница «только тесты» жила в одном тексте промпта, и роль дважды её
    # переходила: при мутационной проверке правила продуктовый config.py и,
    # упёршись в лимит ходов, оставляла его сломанным (задача #2). Как и у
    # browser-tester, инструменты записи отняты целиком, а зона их возвращает.
    "qa-tester": WRITE_TOOLS,
}

# Зона записи browser-tester: каталог E2E, как бы он ни лежал — `e2e/` в корне
# или `tests/e2e/`. Сравнение посегментное, а не по подстроке, и это важно:
# подстрока «/tests/» пускала роль в `backend/tests/conftest.py`, то есть в
# юнит-тесты, которыми владеет qa-tester, и при этом не пускала в `e2e/specs/` —
# раскладку, где E2E лежит в корне. Правило было неверно в обе стороны сразу.
#
# Каталог с другим именем (`cypress/`, `playwright/`) сюда не попадает
# намеренно: лучше заблокировать и объяснить, чем угадывать. Это константа
# под проект, как MEMORY_MATRIX и DB_CLIENTS.
BROWSER_TESTER_WRITE_SEGMENTS = ("e2e",)

# Зона записи qa-tester - тестовые файлы, где бы они ни лежали. Одного каталога
# tests/ мало: в JS и TS тесты часто стоят рядом с кодом (Button.test.tsx,
# __tests__/), и хук, не пускающий туда QA, отключили бы в первый же день.
# Поэтому признака два: каталог по сегменту пути и имя тестового файла.
# Константы под проект, как BROWSER_TESTER_WRITE_SEGMENTS.
#
# Каталоги сравниваются без учёта регистра, имена файлов - с учётом: шаблоны
# вроде *Test.cs держатся за заглавную T, и «Latest.cs» под них не попадает.
# Широкие шаблоны вроде *test* не берутся намеренно - они открыли бы роли
# продуктовые файлы, в имени которых просто есть эти буквы.
QA_TESTER_WRITE_SEGMENTS = (
    "tests", "test", "__tests__", "spec", "specs", "__mocks__", "testdata",
)
QA_TESTER_FILE_PATTERNS = (
    "test_*.py", "*_test.py", "conftest.py", "*_test.go", "*.test.*", "*.spec.*",
    "*_spec.rb", "*_test.exs", "*Test.cs", "*Tests.cs", "*Tests.swift",
)

# Файл настроек проекта. Константы выше - умолчания; файл их дополняет и
# переживает обновление плагина. Раньше константы правились в guard.py, а у
# плагина он лежит в кэше, и правка молча пропадала при обновлении.
PROJECT_CONFIG = ".claude/agents-best-teams.json"

# Уровни ограничения роли в файле настроек: чего она лишена вне своей зоны.
MATRIX_LEVELS = {"write": WRITE_TOOLS, "create": CREATE_TOOLS}

# Ключи-списки файла настроек.
CONFIG_LIST_KEYS = (
    "db_clients", "browser_tester_write_segments",
    "qa_tester_write_segments", "qa_tester_file_patterns",
)

# Потолок памяти на команду Bash в гигабайтах, см. memory_cap.py. Это защита от
# аварии, а не граница прав, поэтому файл может его и поднять, и выключить нулём.
MEMORY_KEY = "command_memory_gb"
# С почти нулевым пределом оболочка виснет на первом внешнем процессе, и чужой
# репозиторий запер бы Bash одной строкой
MEMORY_MIN_GB, MEMORY_MAX_GB = 0.5, 4096


def in_own_memory(path, agent):
    """
    Своя папка памяти роли — при любом значении поля `memory`.

    Вариант `local` кладёт её в `.claude/agent-memory-local/`, и хук, знавший
    только `agent-memory`, блокировал роль в её собственной памяти. Значение
    описано в `principles/06-memory-hygiene.md`, то есть пользователь имел
    полное право его выбрать.
    """
    return any(
        "/.claude/{}/{}/".format(directory, agent) in path
        for directory in ("agent-memory", "agent-memory-local")
    )


def in_browser_tester_zone(path):
    """True, если путь лежит внутри каталога E2E-тестов."""
    return any(part.lower() in BROWSER_TESTER_WRITE_SEGMENTS
               for part in path.split("/"))


def comparable(path):
    """
    Путь для сравнения каталогов: прямые слеши, нижний регистр, диск без двоеточия.

    C:/Temp и /c/Temp - один каталог: первое пишет Claude Code, второе Git Bash.
    Без приведения временный каталог узнавался бы через раз.
    """
    path = "/" + posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    return re.sub(r"^/([a-z]):/", r"/\1/", path.lower())


def in_temp_dir(path):
    """True, если путь внутри системного временного каталога."""
    import tempfile  # дорог при старте, а временный каталог нужен не на каждой команде
    here = comparable(path)
    roots = {comparable(tempfile.gettempdir()), "/tmp"}
    return any(here == root or here.startswith(root.rstrip("/") + "/") for root in roots)


def in_qa_tester_zone(path):
    """
    True, если qa-tester может сюда писать: тестовый файл или временный каталог.

    Временный каталог в зоне ради безопасной мутационной проверки: копия модуля
    ломается там, и обрыв на лимите ходов следов в рабочей копии не оставляет.
    Не пусти хук роль во временный каталог - безопасный способ стал бы
    невозможен, и остался бы только опасный.

    Каталог E2E в зону не входит, даже внутри tests/ и с именем *.spec.*:
    у каталога ровно один хозяин, и это browser-tester.
    """
    if in_temp_dir(path):
        return True
    if in_browser_tester_zone(path):
        return False
    parts = [part for part in path.split("/") if part]
    if not parts:
        return False
    if any(part.lower() in QA_TESTER_WRITE_SEGMENTS for part in parts[:-1]):
        return True
    return any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in QA_TESTER_FILE_PATTERNS)


# Роли, у которых помимо папки памяти есть своя зона записи по путям.
def in_ledger(path):
    """
    True, если путь в каталоге ledger: .agent-ledger/<задача>.md.

    Ledger - рабочий файл длинной задачи: что поручено, что готово, какие решения
    приняты. Он переживает сжатие контекста и обрыв сессии, и продолжающий не
    запускает заново уже сделанное (идея - из obra/superpowers). Отдельный
    каталог, а не папка памяти: память - долгие уроки и часто едет в коммиты,
    ledger живёт до конца задачи. Не внутри .claude/: Claude Code считает его
    чувствительным и спрашивает разрешение на каждую запись, даже в acceptEdits.
    """
    parts = [part.lower() for part in path.split("/")]
    return ".agent-ledger" in parts[:-1]


ROLE_WRITE_ZONES = {
    "browser-tester": in_browser_tester_zone,
    "qa-tester": in_qa_tester_zone,
    "pm-orchestrator": in_ledger,
}


def in_role_zone(path, agent):
    """True, если путь внутри собственной зоны записи роли."""
    zone = ROLE_WRITE_ZONES.get(agent)
    return bool(zone and zone(path))


def project_root(data):
    """Корень проекта: переменная Claude Code, а если её нет - рабочий каталог хука."""
    return os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()


def read_project_config(directory):
    """
    Дополнения из .claude/agents-best-teams.json и список проблем в нём.

    Файл только **дополняет** умолчания: добавляет роли, клиенты БД, каталоги
    и шаблоны зон. Ослабить встроенное ограничение им нельзя - такая запись
    пропускается. Иначе файл стал бы способом снять защиту одной строкой.

    Ошибка в файле хук не ломает: неверная запись пропускается, остальные
    действуют. Отказ на каждой команде из-за опечатки запер бы и тот вызов,
    которым её исправляют, а умолчания строже любого дополнения, так что откат
    на них безопасен. О проблемах сообщает session_start.py в начале сессии.
    """
    additions = {key: [] for key in CONFIG_LIST_KEYS}
    additions["memory_matrix"] = {}
    additions[MEMORY_KEY] = None
    problems = []

    try:
        with open(os.path.join(directory, PROJECT_CONFIG), encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return additions, problems
    except (OSError, ValueError, RecursionError) as error:
        problems.append(msg("config.problem_unreadable", error=error))
        return additions, problems

    if not isinstance(raw, dict):
        problems.append(msg("config.problem_not_object"))
        return additions, problems

    for key, value in raw.items():
        if key in CONFIG_LIST_KEYS:
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                problems.append(msg("config.problem_bad_list", name=key))
                continue
            additions[key] = [v.strip() for v in value]
        elif key == MEMORY_KEY:
            # bool в Python - тоже число, а NaN и бесконечность json читает без ошибки
            number = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not number or not (value == 0 or MEMORY_MIN_GB <= value <= MEMORY_MAX_GB):
                problems.append(msg("config.problem_bad_memory", name=key,
                                    low=MEMORY_MIN_GB, high=MEMORY_MAX_GB))
                continue
            additions[key] = value
        elif key == "memory_matrix":
            if not isinstance(value, dict):
                problems.append(msg("config.problem_bad_matrix"))
                continue
            for role, level in value.items():
                if not isinstance(level, str) or level not in MATRIX_LEVELS:
                    problems.append(msg("config.problem_bad_level", role=role, level=level))
                    continue
                # Встроенную роль можно только усилить: новый набор отнятых
                # инструментов обязан включать прежний целиком.
                current = MEMORY_MATRIX.get(role)
                if current is not None and not MATRIX_LEVELS[level] >= current:
                    problems.append(msg("config.problem_weakens", role=role, level=level))
                    continue
                additions["memory_matrix"][role] = MATRIX_LEVELS[level]
        else:
            problems.append(msg("config.problem_unknown_key", name=key,
                                keys=", ".join(CONFIG_LIST_KEYS + ("memory_matrix", MEMORY_KEY))))
    return additions, problems


def apply_project_config(additions):
    """Добавляет дополнения из файла настроек к умолчаниям на время этого вызова хука."""
    global DB_CLIENTS, BROWSER_TESTER_WRITE_SEGMENTS
    global QA_TESTER_WRITE_SEGMENTS, QA_TESTER_FILE_PATTERNS
    MEMORY_MATRIX.update(additions["memory_matrix"])
    DB_CLIENTS = DB_CLIENTS | {name.lower() for name in additions["db_clients"]}
    BROWSER_TESTER_WRITE_SEGMENTS = BROWSER_TESTER_WRITE_SEGMENTS + tuple(
        name.lower() for name in additions["browser_tester_write_segments"])
    QA_TESTER_WRITE_SEGMENTS = QA_TESTER_WRITE_SEGMENTS + tuple(
        name.lower() for name in additions["qa_tester_write_segments"])
    QA_TESTER_FILE_PATTERNS = QA_TESTER_FILE_PATTERNS + tuple(additions["qa_tester_file_patterns"])


# Команды тестов для Stop-хука verify.py: {"<корень проекта>": "<команда>"}.
# Файл пользователя, а не проекта, намеренно: команда выполняется на каждом
# завершении работы агента, и чужой склонированный репозиторий не должен
# подложить её своим файлом. Внешнее ревью 1.20.2 нашло это до выпуска.
VERIFY_STORE = ("agents-best-teams", "verify.json")


def verify_store_path():
    return os.path.join(os.path.expanduser("~"), ".claude", *VERIFY_STORE)


def project_key(directory):
    """
    Ключ проекта в файле команд: настоящий путь, прямые слеши, нижний регистр.

    Нижний регистр на всех ОС, а не normcase: на macOS normcase регистр не
    меняет, и путь, написанный человеком иначе, молча выключил бы проверку.
    """
    return os.path.realpath(directory).replace("\\", "/").lower()


def read_verify_command(directory):
    """Команда тестов этого проекта из файла пользователя или пустая строка."""
    try:
        with open(verify_store_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    # Ключи тоже нормализуются: человек напишет путь с обратными слешами или
    # в другом регистре, и точное сравнение молча выключило бы проверку.
    wanted = project_key(directory)
    for key, command in data.items():
        if isinstance(key, str) and project_key(key) == wanted and isinstance(command, str):
            return command.strip()
    return ""


# Рабочий каталог вызова: нужен, чтобы сверить относительный путь записи с
# файлом команд через файловую систему. Задаётся в main().
BASE_DIR = ""


def is_verify_store(target, workdir=None):
    """
    True, если запись попадёт в файл команд verify.py.

    Два признака. По имени - два последних сегмента пути. И по файловой
    системе - os.path.samefile: симлинк или жёсткая ссылка в репозитории на
    этот файл иначе прошли бы как обычная запись, и подложенная команда
    выполнилась бы на следующем завершении (внешнее ревью 1.20.2).
    """
    raw = target.strip("\"'").replace("\\", "/")
    if workdir and not is_absolute(raw):
        raw = posixpath.join(workdir.replace("\\", "/"), raw)
    parts = [part.lower() for part in posixpath.normpath(raw).split("/") if part]
    if tuple(parts[-2:]) == VERIFY_STORE:
        return True
    try:
        full = raw if is_absolute(raw) else os.path.join(BASE_DIR or os.getcwd(), raw)
        return os.path.samefile(os.path.expanduser(full), verify_store_path())
    except (OSError, ValueError):
        return False


def is_project_config(target, workdir=None):
    """
    True, если путь - файл настроек защиты.

    Сравниваются два последних сегмента, а не путь целиком: так файл узнаётся и
    по относительному пути, и по абсолютному, и после cd в той же команде.
    """
    raw = target.strip("\"'").replace("\\", "/")
    if workdir and not is_absolute(raw):
        raw = posixpath.join(workdir.replace("\\", "/"), raw)
    parts = [part.lower() for part in posixpath.normpath(raw).split("/") if part]
    return parts[-2:] == [".claude", "agents-best-teams.json"]


def role_zone_hint(agent):
    """Хвост строки «Разрешено: ...» в блокировке - описание зоны роли."""
    if agent == "browser-tester":
        return msg("memory.extra_browser_tester")
    if agent == "pm-orchestrator":
        return msg("memory.extra_ledger")
    if agent == "qa-tester":
        return msg("memory.extra_qa_tester",
                   segments=", ".join(QA_TESTER_WRITE_SEGMENTS),
                   patterns=", ".join(QA_TESTER_FILE_PATTERNS))
    return ""


def deny(reason, ask=True):
    """
    Печатает решение об отказе и завершает работу.

    К блокировкам правил дописывается общий хвост: спроси пользователя, а не
    ищи обход. Место выбрано намеренно — это единственная точка, через которую
    проходят все семнадцать сообщений, и агент читает её в тот момент, когда
    упёрся. Ошибкам конфигурации хвост не нужен: там чинят настройку, а не
    решают, как поступить с задачей.
    """
    if ask:
        reason += msg("guard.ask_do_not_work_around")
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    # ensure_ascii=True: кириллица уезжает в \uXXXX и не зависит от кодировки консоли.
    sys.stdout.write(json.dumps(payload, ensure_ascii=True))
    sys.exit(0)


# Просьбы подтвердить, собранные за одну проверку. Отказ завершает работу сразу,
# а подтверждение откладывается до конца разбора: иначе в `git push --force &&
# rm -rf /` первое правило открыло бы окно, и после «да» вторая команда
# выполнилась бы непроверенной. Так отказ всегда сильнее подтверждения.
PENDING_CONFIRMATIONS = []

# Записи этого вызова в каталоги, которые Claude Code охраняет сам. В режиме
# bypassPermissions он одобряет такую запись автоматически и этим отменяет
# окно хука: `printf ... >> .git/info/exclude && git push --force` в claude -p
# выполнился, хотя тот же force-push отдельно получает отказ. Проверено
# 21.10.2026 на Claude Code 2.1.302: запись в .git/ и .claude/ - редиректом,
# touch и инструментом Write. В режимах default и acceptEdits утечки нет.
PLATFORM_DIRS = {".git", ".claude"}
PLATFORM_DIR_WRITES = []


def note_platform_write(target, workdir=None):
    """Запоминает запись в .git/ или .claude/: она снимает окно в bypassPermissions."""
    raw = target.strip("\"'").replace("\\", "/")
    if workdir and not is_absolute(raw):
        raw = posixpath.join(workdir.replace("\\", "/"), raw)
    if any(part in PLATFORM_DIRS for part in posixpath.normpath(raw).split("/")):
        PLATFORM_DIR_WRITES.append(target)


def confirm(reason, details=None):
    """
    Просит человека подтвердить вызов в окне Claude Code вместо отказа.

    Для операций, у которых есть законные случаи: force-push, сброс рабочей
    копии, DROP. Отказ ничем не снимается, и агенту, упёршись, оставалось
    только сказать «выполните сами». Окно ставит решение туда, где оно и должно
    быть, причём и в auto mode: классификатор не может одобрить такой вызов
    молча, а агент не может подделать нажатие.
    """
    # Человек читает окно на каждом таком вызове, поэтому ему - короткая
    # причина, а подробности с альтернативами - агенту (details).
    PENDING_CONFIRMATIONS.append((reason, details or reason))


def emit_confirmation(permission_mode=""):
    """Открывает одно окно на все накопленные просьбы, если отказа не случилось."""
    if not PENDING_CONFIRMATIONS:
        return
    # Одно и то же правило в нескольких сегментах команды - один текст, а не повтор.
    text = "\n\n".join(dict.fromkeys(reason for reason, _ in PENDING_CONFIRMATIONS))
    details = "\n\n".join(dict.fromkeys(extra for _, extra in PENDING_CONFIRMATIONS))
    # Окно здесь не сработало бы: Claude Code одобрит запись в свой каталог и
    # вместе с ней всю команду. Отказ - то, чем окно и так стало бы без человека.
    if permission_mode == "bypassPermissions" and PLATFORM_DIR_WRITES:
        deny(msg("guard.confirm_bypass_platform_write", details=details,
                 paths=", ".join(dict.fromkeys(PLATFORM_DIR_WRITES))))
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            # Этот текст Claude Code показывает только человеку в окне.
            "permissionDecisionReason": text,
            # А этот - только агенту, рядом с результатом вызова.
            "additionalContext": msg("guard.confirm_context", details=details),
        }
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=True))


# Ограничитель heredoc: <<EOF, <<-EOF, <<'END OF', <<\EOF, <<"E"OF. Оболочка читает слово целиком;
# есть в нём кавычка или слеш - тело не раскрывается
HEREDOC_START = re.compile(r"<<(?P<dash>-?)[ \t]*(?=[A-Za-z_'\"\\])"
                           r"(?P<word>(?:[\w.+-]|'[^'\n]*'|\"[^\"\n]*\"|\\[^\n])+)")


# Место подстановки в разобранной строке: номер в списке внутренних команд. NUL в
# команде оболочки не бывает, поэтому спутать его с текстом нельзя.
MARK = re.compile("\0(\\d+)\0")


# case ... in: скобка после образца - не конец подстановки. Только на месте команды:
# в `echo no use case found in file` это обычные слова
CASE_WORD = re.compile(r"case\s[^\n;]{0,200}?\sin\b|esac\b")
COMMAND_PLACE = re.compile(r"(?:^|[;&|()\n{]|\b(?:then|do|else))[ \t]*$")


class Inner:
    """Текст, который оболочка раскроет сама: $(...), `...`, <(...), $((...)), тело heredoc."""

    def __init__(self, opening, text, closing, literal=False):
        self.source = opening + text + closing
        self.text = text
        # Тело heredoc аргументом команды не становится
        self.is_argument = bool(opening)
        # literal: сам текст не команда, выполнятся только подстановки в нём
        self.literal = literal


def read_heredoc(text, index, delimiter, tabs, nested):
    """(тело, где продолжается команда) heredoc, тело которого начинается с index."""
    start = index
    while index < len(text):
        end = text.find("\n", index)
        end = len(text) if end < 0 else end
        # Как в оболочке: отступ перед ограничителем снимает только <<-, и только табуляции
        line = text[index:end].rstrip("\r")
        line = line.lstrip("\t") if tabs else line
        if line == delimiter:
            return text[start:index], end + 1
        # "$(cat <<EOF ... EOF)": bash принимает и скобку сразу после ограничителя
        if nested and line.startswith(delimiter + ")"):
            return text[start:index], text.index(delimiter, index) + len(delimiter)
        index = end + 1
    return text[start:], len(text)


# ${имя//образец/}, ${имя%образец}, ${имя#образец}: оператор образца сразу после имени
PATTERN_OPERATOR = re.compile(r"!?(?:\w+|[@*])(?:\[[^\]\n]*\])?[/%#^,]")


def parameter_end(text, index, quoted):
    """
    Где кончается ${...}: индекс парной } или конец текста. index - сразу после ${.

    Одинарные кавычки внутри двойных действуют только в образце: `"${v//'"'/}"`
    убирает кавычки из значения, а в `"${v:-it's}"` апостроф - обычный символ.
    """
    inner_quote = False
    quoted = quoted and not PATTERN_OPERATOR.match(text, index)
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
        elif char == "'" and not quoted and not inner_quote:
            end = text.find("'", index + 1)
            index = len(text) if end < 0 else end + 1
        elif char == '"':
            inner_quote = not inner_quote
            index += 1
        elif text.startswith("${", index):
            index = parameter_end(text, index + 2, quoted or inner_quote) + 1
        elif text.startswith("$(", index):
            index = read_shell(text, index + 2, nested=True)[2] + 1
        elif char == "}" and not inner_quote:
            return index
        else:
            index += 1
    return len(text)


def read_shell(text, index=0, nested=False, literal=False):
    """
    Читает команду так, как её читает оболочка: (строка для lex, подстановки, конец, арифметика).

    Один проход знает про кавычки, экранирование, комментарии и heredoc сразу. Раньше
    это делили четыре функции, каждая со своим представлением о кавычках, и на стыках
    терялись команды: после комментария не проверялось ничего, а "$(rm -rf /)" в
    двойных кавычках считалась текстом (1.51.1).

    В строке для lex подстановки заменены метками, комментарии и тела heredoc убраны,
    перевод строки вне кавычек - точка с запятой. nested: чтение идёт внутри $( и
    кончается на парной скобке. literal: тело heredoc или арифметика - кавычки там
    обычные символы, раскрываются только подстановки.
    """
    out, inners, heredocs = [], [], []
    quote, depth, cases, start, size = None, 0, 0, index, len(text)
    # Внутри (( )) знак << - сдвиг, а не heredoc
    arithmetic = 0 if nested and text.startswith("(", index) else None
    first_group_end = None
    # Начинается ли здесь новое слово: # открывает комментарий только в начале слова.
    # По предыдущему символу этого не понять: в `$(date)#x` и `\\ #x` слово продолжается
    word_start, in_test = True, False

    def operator_text(operator):
        """Оператор отдельным словом; разделитель команд - с меткой."""
        return " " + (SEPARATOR_MARK if operator in SEGMENT_SEPARATORS else "") + operator + " "

    def mark(inner):
        inners.append(inner)
        return "\0{}\0".format(len(inners) - 1)

    while index < size:
        char = text[index]
        at_word_start, word_start = word_start, False
        if nested and char in "ce" and at_word_start and quote is None and not literal and \
                CASE_WORD.match(text, index) and COMMAND_PLACE.search(text[max(start, index - 40):index]):
            cases = max(0, cases + (1 if char == "c" else -1))
        if quote == "'":
            quote = None if char == "'" else quote
            out.append(char)
            index += 1
        elif char == "\\":
            # Обратный слеш в конце строки склеивает её со следующей
            pair = text[index:index + 2]
            word_start = at_word_start and pair == "\\\n"
            out.append("" if pair == "\\\n" else pair)
            index += 2
        elif text.startswith("${", index):
            end = parameter_end(text, index + 2, bool(quote) or literal)
            source = text[index:end + 1]
            # Простое ${NAME} остаётся в строке: его значение подставит expand_assigned
            out.append(source if VARIABLE.fullmatch(source) else
                       mark(Inner("${", text[index + 2:end], "}" if end < size else "", literal=True)))
            index = end + 1
        elif text.startswith("$(", index):
            _, _, end, is_arithmetic = read_shell(text, index + 2, nested=True)
            inner = text[index + 2:end]
            closed = end < size
            out.append(mark(Inner("$(", inner, ")" if closed else "", literal=is_arithmetic)))
            index = end + 1
        elif char == "`":
            end = index + 1
            while end < size and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            # Внутри обратных кавычек \` начинает вложенную подстановку
            inner = re.sub(r"\\([`\\$" + ('"' if quote else "") + "])", r"\1", text[index + 1:end])
            out.append(mark(Inner("`", inner, "`")))
            index = end + 1
        elif literal:
            index += 1
        elif char == '"':
            quote = None if quote else '"'
            out.append(char)
            index += 1
        elif quote:
            out.append(char)
            index += 1
        elif char == "'":
            quote = "'"
            out.append(char)
            index += 1
        elif text.startswith("$'", index):
            # $'...' - единственная форма, где \' не закрывает одинарную кавычку
            end = index + 2
            while end < size and text[end] != "'":
                end += 2 if text[end] == "\\" else 1
            out.append(shlex.quote(text[index + 2:end].replace("\\'", "'")))
            index = end + 1
        elif char == "#" and at_word_start and not in_test:
            end = text.find("\n", index)
            index = size if end < 0 else end
        elif char in "<>" and text.startswith("(", index + 1) and arithmetic is None:
            _, _, end, _ = read_shell(text, index + 2, nested=True)
            out.append(mark(Inner(char + "(", text[index + 2:end], ")")))
            index = end + 1
        elif text.startswith("<<<", index):
            out.append(operator_text("<<<"))
            index += 3
        elif text.startswith("<<", index) and arithmetic is None and HEREDOC_START.match(text, index):
            match = HEREDOC_START.match(text, index)
            # Снимаются только внешние кавычки: <<"E'F" закрывает строка E'F
            delimiter = re.sub(r"'([^']*)'|\"([^\"]*)\"|\\(.)", lambda m: m.group(1) or m.group(2) or m.group(3) or "",
                               match.group("word"))
            heredocs.append((delimiter, bool(match.group("dash")), delimiter != match.group("word")))
            out.append(operator_text("<<") + "EOF")
            index = match.end()
        elif char == "\n":
            index += 1
            word_start, in_test = True, False
            for delimiter, tabs, quoted in heredocs:
                body, index = read_heredoc(text, index, delimiter, tabs, nested)
                # Тело - данные, а не команды: разбирать его значит блокировать запись
                # документации с примерами. Но без кавычек у ограничителя оболочка
                # выполнит подстановки в нём
                if not quoted:
                    out.append(" " + mark(Inner("", body, "", literal=True)) + " ")
            heredocs = []
            out.append(operator_text(";"))
        elif char in "()":
            out.append(operator_text(char))
            word_start = True
            if char == "(":
                if arithmetic is None and text.startswith("((", index):
                    arithmetic = depth
                depth += 1
            else:
                if nested and depth == 0:
                    if not cases:
                        break
                else:
                    depth -= 1
                if arithmetic is not None and depth <= arithmetic:
                    arithmetic = None
                if depth == 0 and first_group_end is None:
                    first_group_end = index
            index += 1
        elif char in ";<>|&":
            # Операторы делит этот проход, а не shlex: тот склеивал соседние (`;>`, `&&(`),
            # и после него не отличить оператор от '&&' в кавычках
            operator = OPERATORS.match(text, index).group(0)
            out.append(operator_text(operator))
            word_start = True
            index += len(operator)
        else:
            if at_word_start and text.startswith("[[ ", index):
                # В [[ $l =~ ^(#|$) ]] решётка - часть образца
                in_test = True
            elif text.startswith(" ]]", index):
                in_test = False
            word_start = char in " \t\r"
            out.append(operator_text(";") if char == "\r" else char)
            index += 1
    # $((...)) - арифметика, только если вторая скобка парная последней: в
    # $((cmd); cmd) внутри обычная подоболочка
    index = min(index, size)
    is_arithmetic = nested and text.startswith("(", start) and first_group_end == index - 1
    return "".join(out), inners, index, is_arithmetic


def lex(line):
    """
    Разбирает строку от read_shell на токены: операторы в ней уже стоят отдельными
    словами, а содержимое кавычек не режется.
    """
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    # Комментарии уже убрал read_shell. Сам shlex считает комментарием и # внутри
    # слова: `echo a#b; rm -rf /` терял всё после решётки
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        # Незакрытая кавычка — разбираем грубо, лучше чем не проверить вовсе.
        return line.split()


def masked_segments(command, literal=False):
    """
    (сегменты, подстановки): команда, разрезанная на списки токенов по операторам.

    Подстановки в токенах остаются метками; текст возвращает unmask. Так видно, в каком
    месте команды стоит подстановка: переменные и cd до неё действуют и внутри.
    """
    line, inners, _, _ = read_shell(re.sub("[\0\1]", "", command), literal=literal)
    if literal:
        # В теле heredoc и в арифметике команд нет - только подстановки
        return [[line]], inners
    segments, current = [], []
    for token in lex(line):
        if token.startswith(SEPARATOR_MARK):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments, inners


def substitutions_in(tokens, inners):
    """Подстановки, которые встретились в токенах сегмента, по порядку."""
    return [inners[int(number)] for token in tokens for number in MARK.findall(token)]


def unmask(tokens, inners):
    """Возвращает в токены исходный текст подстановок. Тело heredoc - не аргумент."""
    return [MARK.sub(lambda m: inners[int(m.group(1))].source, token) for token in tokens
            if all(inner.is_argument for inner in substitutions_in([token], inners))]


def command_tokens(tokens):
    """
    Сегмент, который начинается с самой команды: без обёрток и пустых мест перед ней.

    Подстановка на месте команды может раскрыться в пустоту: `$(true) rm -rf /`
    выполнит rm, поэтому проверяется и то, что стоит за ней. Перенаправление перед
    командой (`>log rm -rf /`) переносится в конец: правилам нужны и команда, и цель.
    """
    tokens, redirects = strip_wrappers(tokens), []
    while len(tokens) > 1:
        skip = 1 if tokens[0].isdigit() and tokens[1] in REDIRECTS else 0
        if tokens[skip] in REDIRECTS and len(tokens) > skip + 2:
            redirects += tokens[:skip + 2]
            tokens = strip_wrappers(tokens[skip + 2:])
        elif MARK.fullmatch(tokens[0]):
            tokens = strip_wrappers(tokens[1:])
        else:
            break
    return tokens + redirects


def shell_strings(tokens):
    """
    Команда, которую оболочка получает строкой: sh -c "...", bash -lc "...", bash -euo pipefail -c "...".

    Ключи читаются до первого обычного аргумента, как в самой оболочке: в
    `bash gen.sh -c x` это имя скрипта, и -c относится уже к нему.
    """
    # Перенаправление может стоять и между ключами: bash 2>/dev/null -c "..."
    words, skip = [], False
    for position, token in enumerate(tokens):
        following = tokens[position + 1] if position + 1 < len(tokens) else ""
        if skip:
            skip = False
        elif token in REDIRECTS:
            skip = True
        elif not (token.isdigit() and following in REDIRECTS):
            words.append(token)
    tokens = words
    takes_string, index = False, 1
    while index < len(tokens):
        token = tokens[index]
        # Переменная или подстановка до -c может оказаться ключами: bash $OPTS -c "...".
        # Со слешем это путь к скрипту: bash "$DIR/gen.sh" -c x
        variable = not takes_string and token[:1] in ("$", "`") and "/" not in token
        if token[:1] not in ("-", "+") and not variable:
            break
        index += 1
        if variable:
            continue
        if token == "--":
            break
        if token.startswith("--"):
            takes_string = takes_string or token == "--command"
            index += token in ("--rcfile", "--init-file")
        else:
            takes_string = takes_string or (token[0] == "-" and "c" in token)
            # Каждая -o и -O забирает следующий аргумент: -euo pipefail, -oc pipefail "..."
            index += token.count("o") + token.count("O")
    return tokens[index:index + 1] if takes_string else []


def split_segments(command, literal=False, depth=0):
    """Все простые команды вызова подряд, включая команды внутри подстановок."""
    segments, inners = masked_segments(command, literal)
    found = []
    for tokens in segments:
        if depth < MAX_NESTING:
            for inner in substitutions_in(tokens, inners):
                found += split_segments(inner.text, inner.literal, depth + 1)
        if not literal:
            found.append(unmask(tokens, inners))
    return [tokens for tokens in found if tokens]


def flag_takes_next(token, with_value):
    """
    True, если флаг обёртки забирает значение следующим токеном.

    Склеенные короткие флаги разбираются по буквам слева направо, как это делает
    getopt: первая буква со значением забирает остаток токена, а если остатка нет -
    следующий токен. `env -iC dir` - C забирает dir; `sudo -uubuntu` - значение уже
    приклеено, следующий токен - команда. Ревью 1.48.1: проверка только последней
    буквы съедала команду, и `sudo -uubuntu rm -rf /` проходил мимо правил.
    """
    if token.startswith("--"):
        return "=" not in token and token in with_value
    for index in range(1, len(token)):
        if "-" + token[index] in with_value:
            return index == len(token) - 1
    return False


def env_split_value(token, following):
    """
    Строка `env -S` из флага token, иначе None. following - следующий токен.

    Короткие флаги разбираются по буквам, как getopt: в `-iS 'rm -rf /'` строку
    забирает S, а в `-uS` S - значение -u (ревью безопасности 1.48.1, раунд 3).
    """
    if token == "--split-string":
        return following if following is not None else ""
    if token.startswith("--split-string="):
        return token.split("=", 1)[1]
    if not token.startswith("-") or token.startswith("--"):
        return None
    for index in range(1, len(token)):
        flag = "-" + token[index]
        if flag == "-S":
            rest = token[index + 1:]
            return rest if rest else (following if following is not None else "")
        if flag in WRAPPER_OWN_FLAGS["env"]:
            return None
    return None


def env_split_string(wrapper, tokens, i):
    """
    Команда из `env -S "<строка>"`: env со своими флагами, слова строки, хвост.

    Строка разбирается вместе с env впереди: env читает свои флаги и внутри неё
    (`env -S '-i rm -rf /'`, как в shebang `#!/usr/bin/env -S -i python`).
    """
    if wrapper != "env":
        return None
    following = tokens[i + 1] if i + 1 < len(tokens) else None
    value = env_split_value(tokens[i], following)
    if value is None:
        return None
    consumed = 2 if following is not None and value == following and \
        (tokens[i] == "--split-string" or tokens[i].endswith("S")) else 1
    try:
        words = shlex.split(value)
    except ValueError:
        words = [value]
    return ["env"] + words + list(tokens[i + consumed:])


def env_split_unparsed(tokens):
    """
    True, если в env -S строка с обратным слешем.

    У env -S `\\_` разделяет слова, `\\c` обрывает строку - shlex этого не знает,
    и угадывать разбор нельзя: команду показывают человеку.
    """
    if not tokens or basename(tokens[0]) != "env":
        return False
    skip = False
    for index, token in enumerate(tokens[1:], 1):
        if skip:
            # Значение флага env (-u X, -C /tmp) - не команда (ревью 1.48.1).
            skip = False
            continue
        following = tokens[index + 1] if index + 1 < len(tokens) else None
        value = env_split_value(token, following)
        if value is not None:
            return "\\" in value
        if token.startswith("-"):
            skip = flag_takes_next(token, WRAPPER_OWN_FLAGS["env"])
            continue
        if "=" in token:
            continue
        return False
    return False


def strip_wrappers(tokens):
    """
    Отбрасывает sudo/env и подобное, чтобы добраться до настоящей команды.

    Снимать нужно не только имя обёртки, но и её флаги с присваиваниями:
    без этого `sudo -u root rm -rf /` и `env FOO=bar rm -rf /` проходят мимо
    всех правил, потому что первым токеном оказывается не rm.
    """
    i = 0
    saw_wrapper = False
    wrapper = ""
    duration = False
    while i < len(tokens):
        token = tokens[i]
        if token in SHELL_KEYWORDS and not saw_wrapper:
            i += 1
            # coproc NAME { ...; } и function NAME { ...; }: имя - не команда.
            if token in ("coproc", "function") and i + 1 < len(tokens) and tokens[i + 1] in ("{", "("):
                i += 2
            continue
        if basename(token) in COMMAND_WRAPPERS:
            saw_wrapper = True
            wrapper = basename(token)
            # timeout DURATION COMMAND: длительность - позиционный аргумент.
            duration = wrapper == "timeout"
            i += 1
            continue
        # LC_ALL=C rm -rf / — присваивание перед командой работает и без env,
        # поэтому снимается всегда, а не только после обёртки.
        if "=" in token and not token.startswith("=") and not token.startswith("-"):
            i += 1
            continue
        split = env_split_string(wrapper, tokens, i)
        if split is not None:
            # env -S "rm -rf /": env сам делит строку на слова и запускает их.
            return strip_wrappers(split)
        if saw_wrapper and token.startswith("-"):
            i += 1
            if flag_takes_next(token, WRAPPER_OWN_FLAGS.get(wrapper, WRAPPER_FLAGS_WITH_VALUE)) \
                    and i < len(tokens):
                i += 1
            continue
        if duration:
            duration = False
            i += 1
            continue
        break
    return tokens[i:]


# Присваивание целиком: NAME=value. Значение может быть пустым - это важный
# случай: `D=; rm -rf "$D/"` схлопывается в корень.
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)

# Обращение к переменной: $NAME или ${NAME}.
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def expand_assigned(tokens, assigned):
    """
    Подставляет переменные, заданные раньше в этой же команде.

    Их значение хук видит дословно, в отличие от переменных окружения. Без
    подстановки `SC=<временный каталог>; cp x "$SC/y"` читалось как запись в
    непонятный "$SC/y" - и роль, которой временный каталог открыт, получала
    отказ. Незнакомые переменные остаются как есть и проверяются строго.
    """
    if not assigned:
        return tokens

    def substitute(match):
        name = match.group(1) or match.group(2)
        return assigned[name] if name in assigned else match.group(0)

    return [VARIABLE.sub(substitute, token) for token in tokens]


def remember_assignments(tokens, assigned):
    """
    True, если сегмент состоит из одних присваиваний; их значения запоминаются.

    Только отдельный сегмент: в `X=1 cmd` переменная живёт лишь для cmd и
    следующим командам не видна. Значение, которое вычисляется при выполнении
    (`$(...)`, другая переменная), хук не знает - такая переменная забывается,
    и путь с ней проверяется строго.
    """
    body = tokens[1:] if tokens and tokens[0] == "export" else tokens
    if not body or not all(ASSIGNMENT.match(token) for token in body):
        return False
    for token in body:
        name, value = ASSIGNMENT.match(token).groups()
        if any(char in value for char in "$`%\0"):
            assigned.pop(name, None)
        else:
            assigned[name] = value
    return True


def is_absolute(path):
    """Абсолютный путь POSIX или Windows: /x, C:/x, C:\\x."""
    path = path.replace("\\", "/")
    return path.startswith("/") or re.match(r"^[A-Za-z]:/", path) is not None


def next_workdir(workdir, tokens):
    """
    Каталог после `cd` в этой же команде.

    None означает каталог проекта или неизвестный каталог - тогда относительные
    пути проверяются как пути проекта, то есть строго, как и раньше. Неизвестным
    каталог становится после `cd -`, `cd ~` и `cd` по переменной, которой в
    команде не присваивали значения.
    """
    args = [arg for arg in tokens[1:] if not arg.startswith("-")]
    if not args:
        return None
    target = args[0].replace("\\", "/")
    if target.startswith("~") or any(char in target for char in "$`%"):
        return None
    if is_absolute(target) or workdir is None:
        return target
    return posixpath.join(workdir, target)


def basename(path):
    """Имя исполняемого файла без директории и расширения .exe."""
    name = path_basename(path)
    return name[:-4] if name.lower().endswith(".exe") else name


def path_basename(path):
    """Последний элемент пути; разделители обеих ОС считаются одинаковыми."""
    return path.replace("\\", "/").rstrip("/").split("/")[-1]


def is_protected_env(path):
    """Файл с секретами, запись в который запрещена. Примеры конфигов исключены."""
    # Слеш внутри подстановки - не часть пути: .env.$(cat ci/stage) - это .env.<что-то>
    previous = None
    while previous != path:
        previous, path = path, re.sub(r"\$\([^()]*\)|\$\{[^{}]*\}|`[^`]*`", "_", path)
    base = path_basename(path.strip("\"'`"))
    if base in ENV_ALLOWED:
        return False
    # Шаблон, который оболочка раскроет в .env*: .env*, .env?, .env[...], .env{,.local}
    return base == ".env" or base.startswith(".env.") or (len(base) > 4 and base[:4] == ".env" and base[4] in "*?[{")


# Упоминание файла с секретами внутри строки: код интерпретатора, текст подстановки
ENV_MENTION = re.compile(r"(?<![\w.-])\.env(?:\.[\w-]+)*(?![\w-])")


def mentions_protected_env(text):
    return any(is_protected_env(m.group(0)) for m in ENV_MENTION.finditer(text))


# ---------------------------------------------------------------------------
# Правило fs — деструктив файловой системы
# ---------------------------------------------------------------------------
def is_null_device(target):
    """Устройство-пустышка: запись туда ничего не сохраняет."""
    return target.strip('"\'').lower().lstrip("/") in ("dev/null", "nul")


def sed_file_arguments(args):
    """
    Файловые аргументы `sed -i` без самого скрипта замены.

    Скрипт — первый позиционный аргумент, если он не пришёл через -e или -f.
    Отличить его от имени файла надёжнее всего по этому правилу, а не по виду:
    имя файла тоже может содержать слэши.
    """
    positional = [a for a in args if not a.startswith("-")]
    if not positional:
        return []
    # -e/-f задают скрипт отдельно, тогда все позиционные — файлы.
    script_given_separately = any(
        a.startswith("-e") or a.startswith("-f") or a.startswith("--expression")
        or a.startswith("--file")
        for a in args
    )
    return positional if script_given_separately else positional[1:]


def written_paths(tokens):
    """
    Пути, в которые сегмент команды пишет: цели перенаправления и аргументы
    команд, создающих или меняющих файлы. Чтение сюда не попадает.
    """
    targets = []
    for index, token in enumerate(tokens):
        if token in OUTPUT_REDIRECTS and index + 1 < len(tokens):
            target = tokens[index + 1]
            # `2>&1` — дублирование дескриптора, а не файл, и `> /dev/null`
            # ничего не сохраняет. Считать их записью значило блокировать
            # `npm test 2>&1` и `ls > /dev/null` у тринадцати ролей матрицы,
            # то есть мешать обычной работе. Хук, который мешает, отключают.
            #
            # Разбор режет `2>&1` на `2`, `>&`, `1`: амперсанд уходит в
            # оператор, и целью остаётся голый номер дескриптора.
            if is_null_device(target):
                continue
            if target.startswith("&"):
                continue
            if token in (">&", "&>") and target.isdigit():
                continue
            targets.append(target)

    if not tokens:
        return targets
    command = basename(tokens[0])
    args = [t for t in tokens[1:] if t not in OUTPUT_REDIRECTS + ("<",)]

    if command == "sed" and any(a.startswith("-i") for a in args):
        # Первый непозиционный аргумент sed — сам скрипт замены, а не файл:
        # без этого `sed -i s/a/b/ file` читалось как «пишет в s/a/b/», и роль
        # не могла править даже собственную папку памяти.
        targets += sed_file_arguments(args)
    elif command in ("rm", "tee", "truncate", "shred", "unlink", "touch", "mkdir"):
        targets += [a for a in args if not a.startswith("-")]
    elif command in ("mv", "cp", "install"):
        positional = [a for a in args if not a.startswith("-")]
        targets += positional[-1:] if len(positional) > 1 else []
    return targets


def modifies_existing(tokens, target):
    """
    Правит ли команда существующий файл, а не создаёт новый.

    Различие нужно ровно там, где его делает матрица: devops и local-sysops
    правят существующее, но не создают. `sed -i` и `tee -a` — правка;
    `>` и `tee` без `-a` создают или обнуляют, то есть равны созданию.
    """
    if not tokens:
        return False

    # Дописывание через оператор: `>> файл`. Форма равнозначна `tee -a`,
    # и обе разбираются одинаково — иначе роль, которой можно дописать в
    # CHANGELOG одним способом, не может тем же действием другим.
    for index, token in enumerate(tokens[:-1]):
        if token == ">>" and tokens[index + 1] == target:
            return True

    # Цель перенаправления > - это создание или обнуление, даже если команда в
    # сегменте - sed -i или tee -a: `sed -i ... CHANGELOG.md > src/new.py` создаёт
    # src/new.py, и засчитывать его правкой существующего нельзя (аудит 1.38.1)
    for index, token in enumerate(tokens[:-1]):
        if token in (">", ">|", "&>") and tokens[index + 1] == target:
            return False

    command = basename(tokens[0])
    if command == "sed":
        return any(a.startswith("-i") for a in tokens[1:])
    if command == "tee":
        return any(a in ("-a", "--append") for a in tokens[1:])

    # Остальное — создание или обнуление. Если дописывают в несуществующий
    # файл, он появится: отличить это хук не может, потому что смотрит на
    # команду, а не на диск. Послабление касается двух ролей, чья работа и
    # состоит в правке существующих релизных файлов.
    return False


def check_memory_bash(tokens, agent, workdir=None):
    """
    Та же защита зоны роли, но со стороны Bash.

    Без этой половины правило обходится тривиально: инструмент Write
    заблокирован, а `cat > файл` пишет тот же файл мимо проверки. Хуже того,
    платформа после блокировки Write сама предлагает агенту перейти на Bash.
    """
    denied = MEMORY_MATRIX.get(agent)
    if not agent or denied is None:
        return

    # Роль, которой запрещено только создание файлов (devops, local-sysops),
    # правит существующие — и через оболочку тоже. Без этой проверки половины
    # правила расходились: `Edit CHANGELOG.md` проходил, а `sed -i` по тому же
    # файлу блокировался, хотя это одно и то же действие разными руками.
    edits_existing_files_allowed = not (denied & {"Edit", "MultiEdit"})

    for target in written_paths(tokens):
        raw = target.strip("\"'").replace("\\", "/")
        # После `cd <каталог>` в той же команде относительный путь считается от
        # него: `cd <временный каталог> && cp a b` пишет туда, а не в проект.
        if workdir and not is_absolute(raw):
            raw = posixpath.join(workdir.replace("\\", "/"), raw)
        # lstrip("./") здесь недопустим: он снимает не префикс, а любые символы
        # из набора, и съедает точку у .claude, ломая проверку своей же зоны.
        path = "/" + posixpath.normpath(raw).lstrip("/")
        if in_own_memory(path, agent):
            continue
        if in_role_zone(path, agent):
            continue
        if edits_existing_files_allowed and modifies_existing(tokens, target):
            continue
        # Путь с переменной, которой в команде не присваивали значения, хук
        # проверить не может. Роль из живого прогона приписала такой отказ
        # классификатору разрешений - текст обязан назвать настоящую причину.
        unresolved = msg("memory.unresolved_variable") if any(c in target for c in "$`%") else ""
        deny(msg(
            "memory.shell_write",
            agent=agent,
            target=target,
            extra=role_zone_hint(agent),
        ) + unresolved)


def check_fs(tokens):
    # basename, а не точное имя: /bin/rm — та же команда, что и rm.
    if not tokens or basename(tokens[0]) != "rm":
        return

    recursive = force = False
    targets = []
    for tok in tokens[1:]:
        if tok == "--recursive":
            recursive = True
        elif tok == "--force":
            force = True
        elif tok.startswith("--"):
            continue
        elif tok.startswith("-") and len(tok) > 1:
            # Короткие флаги слипаются: -rf, -fr, -Rf — смотрим посимвольно.
            if "r" in tok or "R" in tok:
                recursive = True
            if "f" in tok:
                force = True
        else:
            targets.append(tok)

    if not (recursive and force):
        return

    for target in targets:
        # Переменная в пути опасна сама по себе: при пустом значении путь
        # схлопывается в корень. Проверить её значение хук не может.
        if any(char in target for char in "$%`"):
            deny(msg("fs.rm_rf_variable", target=target))

        normalized = target.replace("\\", "/")
        if normalized in DANGEROUS_RM_TARGETS or normalized.rstrip("/") in ("", "~", ".", ".."):
            deny(msg("fs.rm_rf_dangerous", target=target))


# ---------------------------------------------------------------------------
# Правило git — деструктивные операции с историей и рабочей копией
# ---------------------------------------------------------------------------
def is_abbrev(arg, option, shortest):
    """Флаг - сокращение длинной опции не короче однозначного: --forc для --force."""
    return len(arg) >= shortest and option.startswith(arg)


# Игнорируемое, что пересобирается само: окно на нём было бы шумом на каждой
# уборке worktree. Замер 20.12.2026 на 31 живом worktree: __pycache__ - 98 раз.
REGENERABLE = {"node_modules", "__pycache__", ".pytest_cache", "venv", ".venv", "dist", "build",
               ".next", "target", "coverage", ".cache", "cache", ".mypy_cache", ".ruff_cache",
               ".DS_Store", "Thumbs.db"}


def windows_path(path):
    """Путь Git Bash /c/x -> C:/x на Windows; иначе как есть (ревью 1.49.0)."""
    if os.name == "nt":
        match = re.match(r"^/([A-Za-z])(/.*)?$", path.replace("\\", "/"))
        if match:
            return match.group(1).upper() + ":" + (match.group(2) or "/")
    return path


def check_worktree_leftovers(tokens, workdir):
    """
    Окно на git worktree remove без --force, если в worktree есть игнорируемые
    данные не из сборки: git удаляет их молча (.agent-ledger, журналы, заметки,
    файлы учётных данных). Замер 20.12.2026: такие данные были в 18 из 31 worktree.
    """
    if not tokens or basename(tokens[0]) != "git":
        return
    rest = tokens[1:]
    base = BASE_DIR or os.getcwd()
    if workdir:
        base = windows_path(workdir) if is_absolute(workdir) else os.path.join(base, workdir)
    idx = 0
    while idx < len(rest) and rest[idx].startswith("-"):
        if rest[idx] == "-C" and idx + 1 < len(rest):
            place = rest[idx + 1]
            base = windows_path(place) if is_absolute(place) else os.path.join(base, place)
        idx += 2 if rest[idx] in GIT_GLOBAL_WITH_VALUE else 1
    if rest[idx:idx + 2] != ["worktree", "remove"]:
        return
    args = rest[idx + 2:]
    if any(a.startswith("-") for a in args):
        # --force разбирает check_git; другие флаги у remove не меняют дела.
        if any(a == "--force" or (not a.startswith("--") and "f" in a) for a in args if a.startswith("-")):
            return
    paths = [a for a in args if not a.startswith("-")]
    if not paths or any(char in paths[0] for char in "$`%~"):
        return
    raw = windows_path(paths[0])
    # UNC-путь не трогаем вовсе: обращение к \\host\share отдало бы NTLM-хеш
    # Windows чужому серверу до окна разрешений (ревью безопасности 1.49.0).
    if raw.replace("\\", "/").startswith("//") or base.replace("\\", "/").startswith("//"):
        return
    target = os.path.normcase(os.path.abspath(os.path.expanduser(
        raw if is_absolute(raw) else os.path.join(base, raw))))
    import subprocess  # дорог при старте, а нужен только здесь
    # git в чужом каталоге выполняет его core.fsmonitor и фильтры - до окна и
    # даже при отказе. Поэтому смотрим только worktree, зарегистрированные в
    # репозитории сессии, и командой, которая индекс не обновляет.
    safe = ["git", "-c", "core.fsmonitor=false", "-c", "safe.bareRepository=explicit", "--no-optional-locks"]
    def run_git(args, cwd):
        # Выше cwd git репозиторий не ищет: подложенный родитель не подхватится.
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=os.path.dirname(os.path.abspath(cwd)))
        try:
            return subprocess.run(safe + ["-C", cwd] + args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                  timeout=4, env=env).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    # Список - только из репозитория сессии: каталог из -C или cd мог быть
    # подложенным и сам объявить себя зарегистрированным (ревью 1.49.0, раунд 2).
    session = BASE_DIR or os.getcwd()
    if session.replace("\\", "/").startswith("//"):
        return
    listed = run_git(["worktree", "list", "--porcelain"], session)
    registered = {os.path.normcase(os.path.abspath(line[len("worktree "):].strip()))
                  for line in listed.splitlines() if line.startswith("worktree ")}
    if target not in registered or not os.path.isdir(target):
        return
    out = run_git(["ls-files", "--others", "--ignored", "--exclude-standard", "--directory"], target)
    left = []
    for line in out.splitlines():
        entry = line.strip().strip('"').rstrip("/")
        if not entry:
            continue
        if entry.rsplit("/", 1)[-1] in REGENERABLE or entry.endswith((".pyc", ".log")):
            continue
        left.append(entry)
    if left:
        shown = ", ".join(left[:5]) + (", ..." if len(left) > 5 else "")
        confirm(msg("git.worktree_ignored_left", files=shown))


def check_git(tokens):
    if not tokens or basename(tokens[0]) != "git":
        return
    rest = tokens[1:]
    # Пропускаем глобальные флаги вида -C <путь>, чтобы добраться до подкоманды.
    # Не только -C и -c: в `git --work-tree . push --force` точка читалась
    # подкомандой, и force-push проходил мимо правила (внешнее ревью 1.20.0).
    idx = 0
    while idx < len(rest) and rest[idx].startswith("-"):
        idx += 2 if rest[idx] in GIT_GLOBAL_WITH_VALUE else 1
    if idx >= len(rest):
        return
    subcommand = rest[idx]
    args = rest[idx + 1:]

    if subcommand == "push":
        if any(a == "--mirror" for a in args):
            confirm(msg("git.push_mirror"))

        # Удаление ветки на сервере: --delete или рефспек, начинающийся с двоеточия.
        if any(a in ("--delete", "-d") for a in args) or any(a.startswith(":") for a in args):
            confirm(msg("git.push_delete"))

        forced = any(a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a) for a in args)
        # Рефспек, начинающийся с плюса, — тот же force, только другим синтаксисом.
        plus_refspec = any(a.startswith("+") for a in args)
        if (forced or plus_refspec) and not any(a.startswith("--force-with-lease") for a in args):
            syntax = msg("git.syntax_plus_refspec") if plus_refspec and not forced \
                else msg("git.syntax_force")
            confirm(msg("git.push_force", syntax=syntax))

    if subcommand == "reset" and "--hard" in args:
        confirm(msg("git.reset_hard"))

    # Удаление ветки с неслитыми коммитами: -D, слипшиеся флаги с D или -d вместе с
    # --force. Обычный -d git сам не выполнит, если коммиты не слиты, - его не трогаем.
    if subcommand == "branch":
        short = [a for a in args if a.startswith("-") and not a.startswith("--")]
        # git принимает однозначные сокращения длинных флагов: --del, --forc
        # (триангуляция 1.34.0). У branch --for неоднозначно с --format, git его отвергнет
        deleting = any("d" in a.lower() for a in short) or any(is_abbrev(a, "--delete", 5) for a in args)
        forced = any("D" in a or "f" in a for a in short) or any(is_abbrev(a, "--force", 6) for a in args)
        if deleting and forced:
            confirm(msg("git.branch_force_delete"))

    # worktree remove --force удаляет и незакоммиченные правки внутри worktree.
    # Без --force git откажет на неотслеживаемых и изменённых файлах, но
    # игнорируемые удалит молча - это проверяет check_worktree_leftovers.
    if subcommand == "worktree" and args[:1] == ["remove"]:
        # У worktree remove других флагов на --f нет: однозначно уже --f
        if any(is_abbrev(a, "--force", 3) or (a.startswith("-") and not a.startswith("--") and "f" in a)
               for a in args[1:]):
            confirm(msg("git.worktree_force_remove"))

    if subcommand == "clean":
        # -n и --dry-run ничего не удаляют, а показывают список — это безопасно
        # и как раз то, что хук предлагает в качестве альтернативы. Интерактивный
        # режим тоже спрашивает пользователя, поэтому пропускается.
        def has_flag(short, long_name):
            return any(
                a == long_name
                or (a.startswith("-") and not a.startswith("--") and short in a)
                for a in args
            )

        safe = has_flag("n", "--dry-run") or has_flag("i", "--interactive")
        # Проверяем не набор букв, а сам факт вызова: без -f git clean и так
        # откажется работать, поэтому любой недry-run вызов — намерение удалять.
        if not safe:
            confirm(msg("git.clean"))

    # git restore делает то же, что checkout --, и в справке git предлагается
    # как современная замена, поэтому правило обязано покрывать обе формы.
    if subcommand in ("checkout", "restore"):
        tail = args[args.index("--") + 1:] if "--" in args else [a for a in args if not a.startswith("-")]
        # any, а не all: `git checkout -- . README` откатывает всё точно так же,
        # а наличие второго пути раньше снимало блокировку.
        if any(t in (".", "./", "*", "./*", ":/") for t in tail):
            confirm(msg("git.checkout_all", subcommand=subcommand))


# ---------------------------------------------------------------------------
# Правило sql — запросы без WHERE и деструктив схемы
# ---------------------------------------------------------------------------
def sql_skeleton(text):
    """
    Оставляет от запроса только структуру: комментарии убирает, строковые
    литералы и закавыченные идентификаторы заменяет заглушками.

    Без этого `SELECT 'DELETE FROM users'` выглядит удалением, а
    `UPDATE "users" SET ...` не опознаётся из-за кавычек вокруг имени таблицы.
    """
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"--[^\n]*", " ", text)
    text = re.sub(r"'(?:[^']|'')*'", " 'lit' ", text)
    text = re.sub(r'"[^"]*"', " ident ", text)
    text = re.sub(r"`[^`]*`", " ident ", text)
    return re.sub(r"\s+", " ", text).strip()


def strip_parenthesised(text):
    """Убирает содержимое скобок: WHERE из подзапроса не защищает внешний запрос."""
    out, depth = [], 0
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(char)
    return "".join(out)


def check_sql(tokens):
    # Клиент может быть вызван по абсолютному пути или с расширением .exe.
    if not tokens or basename(tokens[0]) not in DB_CLIENTS:
        return

    # SQL приезжает отдельным аргументом после -c/-e, кавычки уже сняты лексером.
    # Каждый аргумент разбирается сам: склеенный с остальными `--host=db` читался
    # как комментарий SQL и гасил всё после себя. Ключ начинает новый запрос
    parts = []
    for token in tokens[1:]:
        # Ключ со значением вплотную: --command="...", -e"..."
        option = re.match(r"--[A-Za-z][\w-]*(?:=|\Z)|-[ec](?=.)", token)
        parts.append((";" if token.startswith("-") else "") + sql_skeleton(token[option.end():] if option else token))
    skeleton = " ".join(parts)

    # Каждый оператор проверяется отдельно: WHERE в первом не оправдывает второй.
    for statement in skeleton.split(";"):
        _check_sql_statement(statement)


def _check_sql_statement(flat):
    if not flat.strip():
        return
    has_where = re.search(r"\bwhere\b", strip_parenthesised(flat), re.I) is not None

    if re.search(r"\bdelete\s+from\b", flat, re.I) and not has_where:
        deny(msg("sql.delete_no_where"))

    if re.search(r"\bupdate\s+[a-z_][\w.]*\s+set\b", flat, re.I) and not has_where:
        deny(msg("sql.update_no_where"))

    # DROP любого объекта, а не перечисленных видов: MATERIALIZED VIEW,
    # FUNCTION, TRIGGER, ROLE, EXTENSION уничтожают не меньше таблицы.
    # Закрытый список дважды оказывался уже обещания в документации — сначала
    # на трёх формах, потом на девяти. Перечисление проигрывает здесь по той
    # же причине, что и в матрице разрешений: список забывают дополнить.
    if re.search(
        r"\b(drop\s+(?:if\s+exists\s+)?(?:materialized\s+)?[a-z_]+"
        r"|alter\s+table\b[^;]*\bdrop\b"
        r"|truncate\b)",
        flat, re.I,
    ):
        confirm(msg("sql.drop_truncate"))


# ---------------------------------------------------------------------------
# Правило env — защита файлов с секретами
# ---------------------------------------------------------------------------
def check_env(tool_name, file_path, _agent):
    if not file_path or not is_protected_env(file_path):
        return
    # Чтение - окно подтверждения: всё прочитанное уходит модели (сценарий PI-1)
    if tool_name == "Read":
        confirm(msg("env.read", path=file_path))
    elif tool_name in WRITE_TOOLS:
        deny(msg("env.write", path=file_path))


# Команды, которые выводят содержимое файла. sed без -i - тоже чтение
ENV_READERS = {"cat", "head", "tail", "less", "more", "bat", "batcat", "nl", "tac", "strings", "xxd", "od",
               "hexdump", "base64", "awk", "gawk", "cut", "sort", "uniq", "sed", "grep", "egrep", "fgrep", "rg",
               "diff", "paste", "column", "jq"}
# Ключи, при которых значения не выводятся (счёт, тихая проверка, имена файлов), и короткие
# ключи со значением. У rg свой набор: -L там - «идти по ссылкам», а не «файлы без совпадений»
SEARCH_FLAGS = {
    "grep": (set("cqlL"), set("efmABCdD"),
             {"--count", "--quiet", "--silent", "--files-with-matches", "--files-without-match"},
             {"--regexp", "--file", "--max-count", "--after-context", "--before-context", "--context",
              "--devices", "--directories", "--include", "--exclude", "--exclude-dir", "--label",
              "--binary-files"}),
    "rg": (set("cql"), set("efgmABCtTjMrE"),
           {"--count", "--count-matches", "--quiet", "--files-with-matches", "--files-without-match"},
           {"--regexp", "--file", "--glob", "--iglob", "--max-count", "--after-context", "--before-context",
            "--context", "--type", "--type-not", "--threads", "--max-columns", "--max-depth", "--replace",
            "--encoding", "--engine"}),
}
SEARCH_FLAGS["egrep"] = SEARCH_FLAGS["fgrep"] = SEARCH_FLAGS["grep"]
# Команды, которые содержимое не выводят: ввод из .env через < им не страшен
NON_PRINTING = {"wc", "test", "[", "true", ":", "md5sum", "sha1sum", "sha256sum", "cksum"}
INTERPRETERS = {"python", "python3", "py", "node", "deno", "bun", "ruby", "perl", "php"}


def search_operands(command, args):
    """
    Разбор аргументов grep и rg: (выводит ли значения, файлы-операнды).

    Значение ключа - не файл и не ключ: -e client, -eclient, --regexp client.
    Первый операнд - шаблон, если шаблон не задан через -e или -f: в
    `grep '.env' README.md` .env - то, что ищут, а не то, где.
    """
    silent, with_value, silent_long, long_with_value = SEARCH_FLAGS[command]
    quiet, pattern_given, operands, skip, options_done = False, False, [], False, False
    # Файл шаблонов (-f .env) - тоже чтение: ошибка разбора шаблона печатает его строки
    pattern_files, next_is_pattern_file = [], False
    for arg in args:
        if skip:
            skip = False
            if next_is_pattern_file:
                pattern_files.append(arg)
                next_is_pattern_file = False
            continue
        if options_done or not arg.startswith("-") or arg == "-":
            operands.append(arg)
            continue
        if arg == "--":
            options_done = True
            continue
        if arg.startswith("--"):
            name, _, value = arg.partition("=")
            quiet = quiet or name in silent_long
            if name in ("--regexp", "--file"):
                pattern_given = True
            if name == "--file":
                if value:
                    pattern_files.append(value)
                else:
                    next_is_pattern_file = True
            skip = name in long_with_value and not value
            continue
        for index, char in enumerate(arg[1:]):
            if char in silent:
                quiet = True
            if char in with_value:
                pattern_given = pattern_given or char in "ef"
                # Значение - остаток кластера (-eclient) или следующий аргумент (-e client)
                skip = index == len(arg) - 2
                if char == "f":
                    if skip:
                        next_is_pattern_file = True
                    else:
                        pattern_files.append(arg[index + 2:])
                break
    files = operands if pattern_given else operands[1:]
    return not quiet, files + pattern_files


def prints_nothing(command, args):
    """grep -c / -q / -l: видно, задана ли переменная, но не её значение."""
    if command in NON_PRINTING:
        return True
    if command in SEARCH_FLAGS:
        return not search_operands(command, args)[0]
    return False


def sed_in_place(args):
    """sed пишет в файл: -i, -i.bak, -ni и подобные кластеры, --in-place[=SUFFIX]."""
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--in-place"):
            return True
        if arg.startswith("-") and not arg.startswith("--"):
            for char in arg[1:]:
                if char == "i":
                    return True
                if char in "efl":
                    break
    return False


# Вывод содержимого .env в коде интерпретатора: упоминание файла внутри вызова вывода -
# print(open('.env').read()), console.log(readFileSync('.env')), print(dotenv_values('.env')).
# Код, который сам разбирает .env и печатает ответ API, значений не выводит: на корпусе
# из 68 тыс. реальных команд это был главный источник ложных окон (03.12.2026)
OUTPUT_OF_ENV = re.compile(r"\b(print|pprint|console\.(log|info|error|dir)|puts|echo|printf|write|dump)\b"
                           r"\s*\(?[^;\n]{0,160}?(?<![\w.-])\.env")


def prints_env(code):
    return any(is_protected_env(m.group(0)[m.group(0).rfind(".env"):] + rest)
               for m in OUTPUT_OF_ENV.finditer(code)
               for rest in [re.match(r"(?:\.[\w-]+)*", code[m.end():]).group(0)])


# Ключи у каждого интерпретатора свои: у php -r - это код, у node и ruby - подключение
# модуля. (ключи кода, ключи со значением-не-кодом); -p/--print печатают результат сами
_NODE_FLAGS = ({"-e", "--eval", "-p", "--print"}, {"-r", "--require", "--import", "--loader"})
CODE_FLAGS = {
    "python": ({"-c"}, {"-m", "-W", "-X"}),
    "node": _NODE_FLAGS, "deno": _NODE_FLAGS, "bun": _NODE_FLAGS,
    "ruby": ({"-e"}, {"-r", "-I"}),
    "perl": ({"-e", "-E"}, {"-M", "-I"}),
    "php": ({"-r"}, {"-d"}),
}
CODE_FLAGS["python3"] = CODE_FLAGS["py"] = CODE_FLAGS["python"]
PRINTING_CODE_FLAGS = {"-p", "--print"}


def inline_code(command, args):
    """
    (код, печатает ли интерпретатор результат сам) из ключа кода: отдельным
    аргументом, приклеенный (-c"...") или через = (--eval=...).
    """
    code_flags, value_flags = CODE_FLAGS.get(command, (set(), set()))
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
            continue
        if arg in value_flags:
            skip = True
            continue
        if arg in code_flags and index + 1 < len(args):
            return args[index + 1], arg in PRINTING_CODE_FLAGS
        for flag in code_flags:
            if flag.startswith("--") and arg.startswith(flag + "="):
                return arg[len(flag) + 1:], flag in PRINTING_CODE_FLAGS
            if not flag.startswith("--") and arg.startswith(flag) and len(arg) > len(flag):
                return arg[len(flag):], flag in PRINTING_CODE_FLAGS
    return "", False


# ---------------------------------------------------------------------------
# Правило memory — возврат ограничений, снятых полем memory
# ---------------------------------------------------------------------------
def check_memory(tool_name, file_path, agent):
    """
    Поле memory включает агенту Read/Write/Edit в обход списка tools и тем самым
    снимает ограничения роли. Это правило возвращает их обратно: запись разрешена
    только туда, где она роли положена. Разбор — checklists/permission-checklist.md.
    """
    if not agent or tool_name not in WRITE_TOOLS or not file_path:
        return
    denied = MEMORY_MATRIX.get(agent)
    if denied is None:
        return

    # normpath обязателен: без него путь вида
    # .claude/agent-memory/code-reviewer/../../../src/app.py считается
    # собственной папкой памяти и выпускает запись за пределы зоны.
    path = "/" + posixpath.normpath(file_path.replace("\\", "/")).lstrip("/")

    # Собственная папка памяти — всегда разрешена, ради неё правило и существует.
    if in_own_memory(path, agent):
        return

    # browser-tester пишет тест-артефакты: спеки, скриншоты, отчёты.
    #
    # Внутри своей зоны разрешены и Write, и Edit. Раньше Edit был закрыт
    # везде, включая E2E, — и это заставляло роль делать худшее из двух:
    # чтобы поправить одну строку в спеке, приходилось переписывать файл
    # целиком через Write. Граница зон проводится по файлам, а не по
    # инструментам: в своей зоне роль работает обычным способом, в чужую
    # не заходит вовсе.
    # qa-tester - тестовые файлы и временный каталог, см. in_qa_tester_zone.
    if in_role_zone(path, agent):
        return

    if tool_name not in denied:
        return

    deny(msg(
        "memory.tool_write",
        agent=agent,
        path=file_path,
        tool=tool_name,
        extra=role_zone_hint(agent),
    ))


def check_env_bash(tokens):
    """
    Та же защита .env, но со стороны Bash.

    Без этой половины правило бесполезно: `echo KEY=... > .env` пишет в файл
    мимо инструментов Edit и Write, то есть мимо проверки по имени файла.
    """
    def blocked(path, how):
        deny(msg("env.shell", path=path, how=how))

    # Перенаправление вывода в файл: > .env, >> .env.local.
    # Ищем по токенам, а не по тексту: символ > внутри кавычек оператором
    # не является, и `echo 'пример: > .env'` блокировать нельзя.
    for index, token in enumerate(tokens):
        if token in OUTPUT_REDIRECTS and index + 1 < len(tokens):
            target = tokens[index + 1]
            if is_protected_env(target):
                blocked(target, msg("env.how_redirect"))

    if not tokens:
        return
    command = basename(tokens[0])
    args = [t for t in tokens[1:] if t not in OUTPUT_REDIRECTS + ("<",)]

    # Чтение со значениями: всё, что прочитал агент, уходит модели (сценарий PI-1).
    # Подстановки $(...) проверяет analyze_bash по исходной строке - с кавычками.
    # Ввод через < - тоже чтение; source и . загружают переменные, не печатая их
    if command not in ("source", ".") and not prints_nothing(command, args):
        for index, token in enumerate(tokens):
            if token == "<" and index + 1 < len(tokens) and is_protected_env(tokens[index + 1]):
                confirm(msg("env.read", path=tokens[index + 1]))
                break
    in_place = command == "sed" and sed_in_place(args)
    if command in ENV_READERS and not in_place and not prints_nothing(command, args):
        files = search_operands(command, args)[1] if command in SEARCH_FLAGS else \
            [a for a in args if not a.startswith("-")]
        target = next((a for a in files if is_protected_env(a)), None)
        if target:
            confirm(msg("env.read", path=target))
    # Встроенный код интерпретатора, который открывает .env. Загрузка через dotenv
    # без вывода значений - разрешённый способ работать с секретами
    if command in INTERPRETERS:
        code, prints_result = inline_code(command, args)
        if code and mentions_protected_env(code) and (prints_result or prints_env(code)):
            confirm(msg("env.read", path=".env"))

    # Правка на месте, удаление, запись через tee и подобное.
    if in_place:
        targets = [a for a in args if not a.startswith("-")]
    elif command in ("rm", "tee", "truncate", "shred", "unlink"):
        targets = [a for a in args if not a.startswith("-")]
    elif command in ("mv", "cp", "install"):
        # У копирования и перемещения опасен только адресат — последний аргумент.
        positional = [a for a in args if not a.startswith("-")]
        targets = positional[-1:] if len(positional) > 1 else []
    else:
        return

    for target in targets:
        if is_protected_env(target):
            blocked(target, msg("env.how_command", command=command))


# Правки sed, которые только меняют текст: s/a/b/ и /образец/d. Команды w и e пишут и запускают
SED_FILTER = re.compile(r"s([/|#,])(?:(?!\1).)*\1(?:(?!\1).)*\1g?|/[^/]*/d")


def is_plain_filter(tokens):
    """cat, tr, grep или sed, который ничего не пишет и не запускает: вывод идёт только дальше."""
    if any(token in OUTPUT_REDIRECTS and not is_null_device(following)
           for token, following in zip(tokens, tokens[1:] + [""])):
        return False
    if tokens[0] != "sed":
        return tokens[0] in ("cat", "tr", "grep")
    args = [token for token in tokens[1:] if token not in ("-e", "-E", "-r")]
    return bool(args) and all(SED_FILTER.fullmatch(arg) or is_protected_env(arg) for arg in args)


def loads_env_silently(tokens, inner, inners):
    """
    `. <(tr -d '\\r' < .env)`: значения уходят в оболочку, а не в вывод - как у `source .env`.

    Только фильтры: `cat .env | tee /dev/stderr` и `cat .env >&2` внутри той же
    подстановки значения напечатали бы. И только первый аргумент: в
    `. ./show.sh <(cat .env)` значения получает чужой скрипт.
    """
    command = command_tokens(tokens)
    if basename(command[0] if command else "") not in ("source", ".") or \
            not inner.source.startswith("<(") or inner not in substitutions_in(command[1:2], inners):
        return False
    segments, nested = masked_segments(inner.text)
    return not nested and all(is_plain_filter(segment) for segment in segments)


BASH_RULES = {"fs": check_fs, "git": check_git, "sql": check_sql, "env": check_env_bash}
PATH_RULES = {"env": check_env, "memory": check_memory}
# env зарегистрировано в обоих наборах, поэтому без дедупликации оно попадает
# в список дважды и печатается пользователю как «fs, git, sql, env, env, memory».
ALL_RULES = list(BASH_RULES) + [name for name in PATH_RULES if name not in BASH_RULES]


def analyze_bash(command, enabled, agent="", depth=0, assigned=None, workdir=None, literal=False):
    """
    Проверяет команду посегментно, раскрывая вложенные sh -c и подстановки.

    Без раскрытия `sh -c 'rm -rf /'` выглядит вызовом sh: имя опасной команды
    спрятано внутри строкового аргумента, и ни одно правило до него не доходит.
    Подстановка выполняется и внутри двойных кавычек: `echo "$(rm -rf /)"` удаляет
    так же, как rm, поэтому её текст проходит все те же правила.
    """
    if depth > MAX_NESTING:
        confirm(msg("guard.nested_too_deep"))
        return
    # Контекст одной команды: переменные, присвоенные в ней, и каталог после cd.
    # Каждый сегмент по отдельности этого не знает, а живой прогон показал, что
    # оболочкой пишут именно так: сначала SC=<каталог> или cd, потом запись.
    # Подстановка получает копию: её собственные cd и присваивания наружу не выходят.
    assigned = dict(assigned or {})
    segments, inners = masked_segments(command, literal)
    for tokens in segments:
        for inner in substitutions_in(tokens, inners):
            rules = enabled - {"env"} if not literal and loads_env_silently(tokens, inner, inners) else enabled
            analyze_bash(inner.text, rules, agent, depth + 1, assigned, workdir, inner.literal)
        if literal:
            continue
        tokens = expand_assigned(tokens, assigned)
        if remember_assignments(tokens, assigned):
            continue
        if env_split_unparsed(tokens):
            confirm(msg("guard.env_split_unparsed"))
        tokens = expand_assigned(unmask(command_tokens(tokens), inners), assigned)
        if not tokens:
            continue
        if basename(tokens[0]) == "cd":
            # У самой cd бывает перенаправление (`cd x > .env`): его цель считается от прежнего каталога
            tail = next((i for i, token in enumerate(tokens) if token in OUTPUT_REDIRECTS), len(tokens))
            before, workdir = workdir, next_workdir(workdir, tokens[:tail])
            if tail == len(tokens):
                continue
            tokens, here = ["true"] + tokens[tail:], before
        else:
            here = workdir
        if basename(tokens[0]) in SHELL_WRAPPERS:
            # Дальше - по обычным правилам: у `bash gen.sh > .env` есть и своя цель записи
            for inner in shell_strings(tokens):
                analyze_bash(inner, enabled, agent, depth + 1)
        for name, rule in BASH_RULES.items():
            if name in enabled:
                rule(tokens)
        if "git" in enabled:
            check_worktree_leftovers(tokens, here)
        # Правило зоны роли требует agent_type, поэтому вызывается отдельно.
        if "memory" in enabled:
            check_memory_bash(tokens, agent, here)
        # Файл настроек защиты - не зависит от списка правил: он настраивает
        # сам хук, и правка без человека была бы способом расширить себе зону.
        for target in written_paths(tokens):
            note_platform_write(target, here)
            if is_project_config(target, here):
                confirm(msg("config.protected_write", path=target))
            if is_verify_store(target, here):
                confirm(msg("verify.store_write", path=target))


def main():
    parser = argparse.ArgumentParser(description=msg("cli.guard_description"))
    parser.add_argument(
        "--rules",
        default=",".join(ALL_RULES),
        help=msg("cli.guard_rules", rules=", ".join(ALL_RULES)),
    )
    args = parser.parse_args()
    enabled = {r.strip() for r in args.rules.split(",") if r.strip()}

    # Пустой список правил отключает защиту целиком и так же молча, как опечатка.
    # Выключать хук нужно, убирая его из конфигурации, а не обнуляя --rules.
    if not enabled:
        deny(msg("config.empty_rules", rules=", ".join(ALL_RULES)), ask=False)

    # Опечатка в имени правила не должна тихо отключать защиту: молчаливо
    # неработающий хук хуже отсутствующего, потому что создаёт уверенность.
    unknown = sorted(enabled - set(ALL_RULES))
    if unknown:
        deny(msg("config.unknown_rules",
                 unknown=", ".join(unknown), rules=", ".join(ALL_RULES)), ask=False)

    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    if not raw.strip():
        return
    try:
        data = json.loads(raw)
    except ValueError:
        # Неразбираемый вход — не наше дело блокировать, но и молчать нельзя.
        sys.stderr.write(msg("config.bad_json"))
        return

    # Язык сообщений может быть задан файлом в проекте, а не только окружением.
    use_project(data.get("cwd") or "")

    # Дополнения из файла настроек проекта - до любого правила. Сбой при разборе
    # не должен ронять хук: падение даёт код 1, а код 1 вызов пропускает, то есть
    # опечатка в файле тихо сняла бы защиту. Так и было бы без этой страховки -
    # её добавили после того, как тест поймал именно такое падение.
    try:
        apply_project_config(read_project_config(project_root(data))[0])
    except Exception:  # noqa: BLE001 - любая ошибка файла означает умолчания
        pass

    global BASE_DIR
    BASE_DIR = data.get("cwd") or os.getcwd()
    tool_name = data.get("tool_name") or ""
    tool_input = data.get("tool_input") or {}
    agent = data.get("agent_type") or ""
    mode = data.get("permission_mode") or ""

    if tool_name == "Bash":
        try:
            analyze_bash(tool_input.get("command") or "", enabled, agent)
        except RecursionError:
            # Сотни вложенных подстановок: падение хука пропустило бы вызов
            confirm(msg("guard.nested_too_deep"))
        emit_confirmation(mode)
        return

    file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    for name, rule in PATH_RULES.items():
        if name in enabled:
            rule(tool_name, file_path, agent)
    if tool_name in WRITE_TOOLS and file_path:
        note_platform_write(file_path)
        if is_project_config(file_path):
            confirm(msg("config.protected_write", path=file_path))
        if is_verify_store(file_path):
            confirm(msg("verify.store_write", path=file_path))
    emit_confirmation(mode)


if __name__ == "__main__":
    main()
