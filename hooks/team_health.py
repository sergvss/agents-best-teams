#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
team_health.py - насколько методология настроена в проекте: девять проверок.

Не хук: его вызывают человек (сводка по проектам) и плагин Orca (строка
состояния). Читает те же файлы, что и хуки, и теми же функциями - правило
одно, и разбор один, иначе счёт разойдётся с тем, что хуки делают на деле.

Запуск:
    python -X utf8 hooks/team_health.py --json <проект>
    python -X utf8 hooks/team_health.py --html <файл.html> <проект> [<проект> ...]
    python -X utf8 hooks/team_health.py --fix <проверка> --value <значение> <проект>

Вывод --json: {"project", "name", "score", "total", "checks": [{"id", "ok", "title", "note"}]}.
--json и --html только читают. --fix меняет одну настройку кнопки панели:
файл .claude/.review-gate, .claude/.abt-lang или git config abt.branches.

Зависимости: только стандартная библиотека Python 3.8+.
"""

import argparse
import html
import json
import os
import re
import subprocess
import sys

from messages import LANG_FILE, SUPPORTED, msg, set_lang, use_project
from guard import read_verify_command
from review_gate import SWITCH, team_has_reviewer

TEMPLATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "templates")
PLACEHOLDERS = ("<your-project>", "<your-agent-dir>")
PLUGIN_PREFIX = "agents-best-teams@"
NAME = re.compile(r"^name:\s*([\w-]+)\s*$", re.M)


def frontmatter_name(path):
    """Имя роли из frontmatter: по нему роль зовут, даже если файл переименовали."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            match = NAME.search(fh.read(2048))
    except OSError:
        return ""
    return match.group(1) if match else ""


def methodology_roles():
    """Имена ролей из шаблонов плагина: список не расходится с templates/."""
    try:
        files = os.listdir(TEMPLATES)
    except OSError:
        return set()
    return {frontmatter_name(os.path.join(TEMPLATES, f)) for f in files if f.endswith(".md")} - {""}


def role_files(project):
    """Файлы ролей методологии в .claude/agents проекта."""
    agents = os.path.join(project, ".claude", "agents")
    try:
        files = sorted(f for f in os.listdir(agents) if f.endswith(".md"))
    except OSError:
        return []
    known = methodology_roles()
    return [os.path.join(agents, f) for f in files if frontmatter_name(os.path.join(agents, f)) in known]


def git_policy(project):
    """(репозиторий ли, значение abt.branches)."""
    def git(*args):
        try:
            proc = subprocess.run(["git", "-C", project] + list(args), capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout.strip() if proc.returncode == 0 else None
    if git("rev-parse", "--git-dir") is None:
        return False, ""
    return True, (git("config", "--get", "abt.branches") or "").lower()


def side_models(project):
    """Модели [side_a] и [side_b] из agents.config; пустой словарь, если файла нет."""
    try:
        with open(os.path.join(project, "agents.config"), encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return {}
    models, section = {}, ""
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        head = re.match(r"^\[(\w+)\]$", line)
        if head:
            section = head.group(1)
            continue
        value = re.match(r'^model\s*=\s*"([^"]+)"', line)
        if value and section in ("side_a", "side_b"):
            models[section] = value.group(1)
    return models


def plugin_installed_for(project):
    """True, если плагин стоит для всех проектов или именно для этого."""
    path = os.path.join(os.path.expanduser("~"), ".claude", "plugins", "installed_plugins.json")
    try:
        with open(path, encoding="utf-8") as fh:
            plugins = json.load(fh).get("plugins") or {}
    except (OSError, ValueError, AttributeError):
        return False
    wanted = os.path.normcase(os.path.realpath(project))
    for key, entries in plugins.items():
        if not key.startswith(PLUGIN_PREFIX) or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("scope") == "user":
                return True
            where = entry.get("projectPath") or ""
            if where and os.path.normcase(os.path.realpath(where)) == wanted:
                return True
    return False


def chosen_language(project):
    """Язык сообщений, заданный явно: переменная ABT_LANG или файл проекта."""
    value = (os.environ.get("ABT_LANG") or "").strip().lower()[:2]
    if value in SUPPORTED:
        return value
    try:
        with open(os.path.join(project, LANG_FILE), encoding="utf-8") as fh:
            value = fh.read().strip().lower()[:2]
    except OSError:
        return ""
    return value if value in SUPPORTED else ""


def check(check_id, title, ok, note, actions=()):
    # Кнопки - только у ненастроенного пункта: у готового делать нечего
    return {"id": check_id, "ok": bool(ok), "title": title, "note": note, "actions": [] if ok else list(actions)}


def fix(label, value):
    """Кнопка, которую плагин выполняет сам: python team_health.py --fix <id> --value <value>."""
    return {"kind": "fix", "label": label, "value": value}


def agent(prompt):
    """Кнопка, которая запускает агента в проекте с этим заданием."""
    return {"kind": "agent", "label": msg("health.btn_agent"), "prompt": prompt}


def evaluate(project):
    """Девять проверок одного проекта."""
    project = os.path.abspath(project)
    checks = []

    roles = role_files(project)
    checks.append(check("roles", msg("health.roles"), roles, msg("health.roles_ok", count=len(roles)) if roles
                        else msg("health.roles_no"), [agent(msg("health.ask_roles"))]))

    # Заглушки ищутся во всех ролях методологии: недописанная роль врёт агенту о проекте
    left = []
    for path in roles:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        if any(p in text for p in PLACEHOLDERS):
            left.append(os.path.basename(path))
    if not roles:
        # Кнопка одна - у пункта «роли»: два агента на одну сборку команды не нужны
        checks.append(check("adapted", msg("health.adapted"), False, msg("health.adapted_no_roles")))
    else:
        checks.append(check("adapted", msg("health.adapted"), not left, msg("health.adapted_left", files=", ".join(left))
                            if left else msg("health.adapted_ok"),
                            [agent(msg("health.ask_adapted"))]))

    # Шлюз действует, только когда есть и включатель, и роль ревьюера - как в review_gate.py
    switch = os.path.exists(os.path.join(project, SWITCH))
    reviewer = team_has_reviewer(project)
    if switch and reviewer:
        checks.append(check("review_gate", msg("health.review_gate"), True, msg("health.review_gate_ok")))
    else:
        # Без ревьюера включатель ничего не даст: сначала роль, а это работа агента
        actions = [fix(msg("health.btn_gate_on"), "on")] if reviewer else [agent(msg("health.ask_reviewer"))]
        note = msg("health.review_gate_no_reviewer") if switch else msg("health.review_gate_off")
        checks.append(check("review_gate", msg("health.review_gate"), False, note, actions))

    language = chosen_language(project)
    checks.append(check("language", msg("health.language"), language, msg("health.language_ok", value=language) if language
                        else msg("health.language_no"),
                        [fix(msg("health.btn_lang_ru"), "ru"), fix(msg("health.btn_lang_en"), "en")]))

    # Политика off - тоже выбор человека: агент работает в основной и не спрашивает
    is_repo, policy = git_policy(project)
    if not is_repo:
        checks.append(check("branches", msg("health.branches"), True, msg("health.branches_no_git")))
    elif policy in ("auto", "off"):
        checks.append(check("branches", msg("health.branches"), True, msg("health.branches_ok", value=policy)))
    else:
        checks.append(check("branches", msg("health.branches"), False, msg("health.branches_no"),
                            [fix(msg("health.btn_branches_auto"), "auto"), fix(msg("health.btn_branches_off"), "off")]))

    command = read_verify_command(project)
    checks.append(check("verify", msg("health.verify"), command, msg("health.verify_ok", value=command) if command
                        else msg("health.verify_no"), [agent(msg("health.ask_verify"))]))

    models = side_models(project)
    both = "side_a" in models and "side_b" in models
    checks.append(check("models", msg("health.models"), both, msg("health.models_ok", value=", ".join(
        models[k] for k in ("side_a", "side_b"))) if both else msg("health.models_no"),
        [agent(msg("health.ask_models"))]))

    has_map = os.path.isfile(os.path.join(project, "PROJECT_MAP.md"))
    checks.append(check("project_map", msg("health.project_map"), has_map, msg("health.project_map_ok") if has_map
                        else msg("health.project_map_no"), [agent(msg("health.ask_project_map"))]))

    # Копия хуков в проекте - дубль, только если плагин тоже стоит для этого проекта
    copy = os.path.exists(os.path.join(project, ".claude", "hooks", "guard.py"))
    duplicate = copy and plugin_installed_for(project)
    checks.append(check("single_install", msg("health.single_install"), not duplicate, msg("health.single_install_no") if duplicate
                        else msg("health.single_install_ok"), [agent(msg("health.ask_single_install"))]))

    name = os.path.basename(project.rstrip("\\/")) or project
    score = sum(c["ok"] for c in checks)
    # Заголовок и подпись списка - для подсказки Orca: она показывает текст как есть
    return {"project": project, "name": name, "score": score, "total": len(checks), "checks": checks,
            "summary": msg("health.summary", name=name, score=score, total=len(checks)),
            "missing_title": msg("health.missing_title"), "hint": msg("health.click_hint"),
            "done_title": msg("health.done_title", count=score)}


def safe_to_write(project, relative):
    """
    False, если .claude или сам файл - символическая ссылка.

    Репозиторий чужого автора мог подложить ссылку на файл пользователя, и
    кнопка «язык» затирала бы его содержимое (ревью безопасности 1.48.0).
    """
    claude = os.path.join(project, ".claude")
    target = os.path.join(project, relative)
    if os.path.islink(claude) or os.path.islink(target):
        return False
    real = os.path.normcase(os.path.realpath(os.path.dirname(target)))
    root = os.path.normcase(os.path.realpath(project))
    # Сравнение с разделителем: C:/a/b не должен считаться внутри C:/a/bc.
    return real == root or real.startswith(root.rstrip(os.sep) + os.sep)


def apply_fix(project, check_id, value):
    """
    Настройка в один клик. Пустая строка - сделано, иначе - почему отказ.

    Кнопкой меняется только то, где решение - одно значение: включатель шлюза,
    политика веток, язык. Остальное требует работы агента и здесь не делается.
    """
    project = os.path.abspath(project)
    if check_id in ("review_gate", "language") and not safe_to_write(project, SWITCH if check_id == "review_gate" else LANG_FILE):
        return "symlink"
    if check_id == "review_gate" and value == "on":
        # Тот же запрет, что в отчёте: без ревьюера включатель ничего не включит
        if not team_has_reviewer(project):
            return "no code-reviewer role"
        os.makedirs(os.path.join(project, ".claude"), exist_ok=True)
        open(os.path.join(project, SWITCH), "a", encoding="utf-8").close()
        return ""
    if check_id == "branches" and value in ("auto", "off"):
        is_repo, _ = git_policy(project)
        if not is_repo:
            return "not a git repository"
        proc = subprocess.run(["git", "-C", project, "config", "abt.branches", value],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        return "" if proc.returncode == 0 else proc.stderr.strip() or "git config failed"
    if check_id == "language" and value in SUPPORTED:
        os.makedirs(os.path.join(project, ".claude"), exist_ok=True)
        with open(os.path.join(project, LANG_FILE), "w", encoding="utf-8") as fh:
            fh.write(value + "\n")
        return ""
    return "agent work or unknown value"


def render_html(reports):
    """Сводная страница: проект, счёт, чего не хватает. Всё из файлов экранируется."""
    rows = []
    for r in reports:
        missing = "<br>".join(html.escape(c["title"] + ": " + c["note"]) for c in r["checks"] if not c["ok"])
        tone = "ok" if r["score"] == r["total"] else ("mid" if r["score"] >= r["total"] - 3 else "low")
        rows.append('<tr><td title="{path}">{name}</td><td class="{tone}">{score}/{total}</td>'
                    "<td>{missing}</td></tr>".format(
                        path=html.escape(r["project"]), name=html.escape(r["name"]), tone=tone,
                        score=r["score"], total=r["total"], missing=missing or "-"))
    return """<!doctype html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>
body {{ font: 14px/1.5 "Segoe UI", system-ui, sans-serif; margin: 24px; color: #222; }}
table {{ border-collapse: collapse; }}
th, td {{ border-bottom: 1px solid #ddd; padding: 6px 12px; text-align: left; vertical-align: top; }}
th {{ background: #f4f4f2; }}
.ok {{ color: #1e8c46; font-weight: 600; }} .mid {{ color: #b06400; font-weight: 600; }}
.low {{ color: #c62828; font-weight: 600; }}
</style></head><body>
<h1>{title}</h1>
<table><tr><th>{project}</th><th>{score}</th><th>{missing}</th></tr>
{rows}
</table></body></html>
""".format(title=html.escape(msg("health.html_title")), project=html.escape(msg("health.html_project")),
           score=html.escape(msg("health.html_score")), missing=html.escape(msg("health.html_missing")),
           rows="\n".join(rows))


def main():
    parser = argparse.ArgumentParser(description="agents-best-teams setup checks")
    parser.add_argument("--json", metavar="PROJECT", help="one project as JSON")
    parser.add_argument("--html", metavar="FILE", help="summary page for the projects given")
    parser.add_argument("--fix", metavar="CHECK", help="set up one check that needs no agent, then print the report")
    parser.add_argument("--value", default="", help="the value for --fix: on, auto/off, ru/en")
    parser.add_argument("--lang", choices=SUPPORTED, help="report language; does not count as the project's choice")
    parser.add_argument("projects", nargs="*")
    args = parser.parse_args()

    if args.fix and len(args.projects) == 1:
        project = args.projects[0]
        use_project(project)
        set_lang(args.lang)
        reason = apply_fix(project, args.fix, args.value)
        if reason:
            sys.stderr.write(msg("health.fix_refused", check=args.fix, reason=reason) + "\n")
            return 2
        sys.stdout.write(json.dumps(evaluate(project), ensure_ascii=False))
        return 0
    if args.json:
        # Язык ответа - язык этого проекта: строка состояния Orca показывает его тексты
        use_project(args.json)
        set_lang(args.lang)
        sys.stdout.write(json.dumps(evaluate(args.json), ensure_ascii=False))
        return 0
    if args.html and args.projects:
        set_lang(args.lang)
        reports = [evaluate(p) for p in args.projects if os.path.isdir(p)]
        with open(args.html, "w", encoding="utf-8") as fh:
            fh.write(render_html(reports))
        print(args.html)
        return 0
    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
