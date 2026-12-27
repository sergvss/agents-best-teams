#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
memory_cap.py — потолок памяти на каждую команду Bash вместе с её детьми (Windows).

28.12.2026 зависшие тесты наращивали список без конца, съели всю память и уронили
ноутбук вместе с другими сессиями. Правило в тексте агент может забыть, потолок — нет.

Как работает. session_start.py дописывает в CLAUDE_ENV_FILE строку, которую Claude Code
выполняет перед каждой командой Bash. Строка запускает этот файл, а он сажает оболочку
команды в Job Object с пределом памяти. Дети наследуют предел, поэтому он общий на всё
дерево: лишнее выделение памяти получает отказ, и падает сама программа, а не система.

Только Windows. На Linux и macOS простого общего предела на дерево нет: `ulimit -v`
считает зарезервированные адреса, а не память, и ломает node и Java.

Запуск: python memory_cap.py <PID оболочки в Windows> <предел в байтах>
Любой сбой молчит: команда важнее потолка.

Зависимости: только стандартная библиотека Python 3.8+.
"""

import sys

GB = 1024 ** 3
DEFAULT_GB = 8

JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
EXTENDED_LIMIT_INFORMATION = 9
# Имя переменной в строке для оболочки; по нему же строка узнаёт себя в файле
OWN_VARIABLE = "_abt_pid"
PROCESS_SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001


def total_memory():
    """Физическая память компьютера в байтах; 0 - узнать не удалось."""
    import ctypes  # нужен только здесь, а модуль импортируют и другие хуки

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in
            ("total", "available", "total_page", "available_page", "total_virtual",
             "available_virtual", "available_extended")]

    status = Status()
    status.length = ctypes.sizeof(status)
    return status.total if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else 0


def limit_bytes(project_gb, total):
    """
    Предел на команду: из файла проекта, иначе 8 ГБ, но не больше половины памяти.

    0 в файле проекта выключает потолок.
    """
    if project_gb is not None:
        return int(project_gb * GB)
    return min(DEFAULT_GB * GB, total // 2) if total else DEFAULT_GB * GB


def current_limit(project_gb):
    """Действующий предел в байтах; 0 - потолка нет."""
    return limit_bytes(project_gb, total_memory()) if sys.platform == "win32" else 0


def shell_line(limit):
    """
    Строка для CLAUDE_ENV_FILE.

    /proc/$$/winpid - номер процесса в Windows: $$ в Git Bash это номер внутри MSYS.
    Читает его read, а не $(cat ...): лишний процесс стоит 50 мс на каждой команде.
    Ввод и вывод закрыты, код возврата погашен: команда пользователя не должна
    заметить строку ни под `set -e`, ни когда читает stdin.
    """
    import shlex
    script = shlex.quote(__file__.replace("\\", "/"))
    python = shlex.quote(sys.executable.replace("\\", "/"))
    return ('{{ read -r {0} </proc/$$/winpid; {1} -I -S {2} "${{{0}-}}" {3}; unset {0}; }} '
            '</dev/null >/dev/null 2>&1 || true'.format(OWN_VARIABLE, python, script, limit))


def write_line(env_file, limit):
    """
    Ставит в файл одну свою строку, а при limit == 0 убирает прежнюю.

    Хук начала сессии срабатывает и после сжатия, и при возврате, а предел за это время
    могли поменять. Две строки рядом оставили бы меньший: группы вкладываются.
    """
    try:
        with open(env_file, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        text = ""
    kept = [line for line in text.splitlines() if not (OWN_VARIABLE in line and "memory_cap.py" in line)]
    wanted = "".join(line + "\n" for line in kept + ([shell_line(limit)] if limit else []))
    if wanted.splitlines() == text.splitlines():
        return
    with open(env_file, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(wanted)


def cap(pid, limit):
    """Сажает процесс в Job Object с общим пределом памяти на всё дерево."""
    import ctypes
    from ctypes import wintypes

    size = ctypes.c_size_t

    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("min_set", size), ("max_set", size),
                    ("active", wintypes.DWORD), ("affinity", size),
                    ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("process_memory", size),
                    ("job_memory", size), ("peak_process", size), ("peak_job", size)]

    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateJobObjectW.restype = kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    info = Extended()
    info.basic.flags = JOB_OBJECT_LIMIT_JOB_MEMORY
    info.job_memory = limit
    job = kernel.CreateJobObjectW(None, None)
    process = kernel.OpenProcess(PROCESS_SET_QUOTA_AND_TERMINATE, False, pid)
    # Предел живёт, пока в группе есть процессы, поэтому дескриптор можно не беречь
    return bool(job and process
                and kernel.SetInformationJobObject(job, EXTENDED_LIMIT_INFORMATION,
                                                   ctypes.byref(info), ctypes.sizeof(info))
                and kernel.AssignProcessToJobObject(job, process))


if __name__ == "__main__":
    sys.exit(0 if cap(int(sys.argv[1]), int(sys.argv[2])) else 1)
