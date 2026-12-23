#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Релизы на GitHub из CHANGELOG.md.

Тег без релиза не виден на странице Releases, и человек не находит описания версии.
Описание берётся из раздела CHANGELOG, руками его не пишут.

    python -X utf8 scripts/github_release.py              # релиз для версии из VERSION
    python -X utf8 scripts/github_release.py --missing    # для всех тегов без релиза
    python -X utf8 scripts/github_release.py --dry-run    # показать, ничего не создавая

Тег должен уже быть на GitHub: скрипт теги не создаёт (gh --verify-tag).
"""
import argparse
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = "sergvss/agents-best-teams"
HEADING = re.compile(r"^## \[(\d+\.\d+\.\d+)\].*$", re.M)
# Ссылка Markdown на файл репозитория: не адрес с протоколом и не якорь
RELATIVE_LINK = re.compile(r"\]\((?![a-z][a-z0-9+.-]*:|#)([^)\s]+)\)", re.I)
# GitHub ограничивает создание записей (80 в минуту): пауза между релизами
PAUSE = 1.0


def notes(changelog, version):
    """Текст раздела версии со ссылками на файлы её тега; None, если раздела нет."""
    headings = list(HEADING.finditer(changelog))
    for index, heading in enumerate(headings):
        if heading.group(1) != version:
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(changelog)
        text = re.sub(r"\n-{3,}\s*\Z", "", changelog[heading.end():end].rstrip()).strip()
        # В описании релиза относительная ссылка никуда не ведёт
        base = "https://github.com/{}/blob/v{}/".format(REPO, version)
        return RELATIVE_LINK.sub(lambda m: "](" + base + m.group(1) + ")", text)
    return None


def order(version):
    return tuple(int(part) for part in version.split("."))


def missing(changelog, tags, released):
    """Версии с тегом и разделом CHANGELOG, но без релиза - от старых к новым."""
    known = set(HEADING.findall(changelog))
    return sorted((v for v in known if "v" + v in tags and "v" + v not in released), key=order)


def refusal(changelog, tags, version):
    """Почему релиз версии создать нельзя; None - можно."""
    if "v" + version not in tags:
        return "тег v{} не отправлен на GitHub".format(version)
    if not notes(changelog, version):
        return "в CHANGELOG нет раздела {}".format(version)
    return None


def call(*cmd, data=None):
    # Байты, а не text=True: в Windows текстовый stdin превращает переводы строк в CRLF
    done = subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True,
                          input=None if data is None else data.encode("utf-8"))
    return done.stdout.decode("utf-8")


def main():
    parser = argparse.ArgumentParser(description="Релизы на GitHub из CHANGELOG.md")
    parser.add_argument("--missing", action="store_true", help="создать релизы для всех тегов без релиза")
    parser.add_argument("--dry-run", action="store_true", help="показать, ничего не создавая")
    args = parser.parse_args()
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as fh:
        changelog = fh.read()
    with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as fh:
        current = fh.read().strip()
    # Теги - с GitHub, а не местные: релиз без отправленного тега не создать
    tags = re.findall(r"refs/tags/(\S+?)(?:\^\{\})?$", call("git", "ls-remote", "--tags", "origin"), re.M)
    released = call("gh", "release", "list", "-R", REPO, "--limit", "1000", "--json", "tagName",
                    "--jq", ".[].tagName").split()
    versions = missing(changelog, tags, released)
    if not args.missing:
        reason = refusal(changelog, tags, current)
        if reason:
            sys.exit(reason)
        versions = [v for v in versions if v == current]
    if not versions:
        print("создавать нечего: релизы уже есть")
    for index, version in enumerate(versions):
        text = notes(changelog, version)
        if args.dry_run:
            print("v{}: {} символов".format(version, len(text)))
            continue
        if index:
            time.sleep(PAUSE)
        # Latest - только у версии из VERSION: у задним числом созданных релизов метки быть не должно
        print(call("gh", "release", "create", "v" + version, "-R", REPO, "--verify-tag", "--title", version,
                   "--notes-file", "-", "--latest=" + ("true" if version == current else "false"),
                   data=text).strip(), flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit("{}: {}".format(" ".join(error.cmd[:4]), (error.stderr or b"").decode("utf-8", "replace").strip()))
