# Установка на разных платформах

Установка плагином для Claude Code — в [README](../README.ru.md#установка). Здесь всё остальное: ручное копирование и другие платформы.

---

### Claude Code — вручную

> ⚠ **Способ установки ровно один.** Если плагин уже стоит, копировать хуки в проект нельзя, и наоборот. При двух установках **каждый хук срабатывает дважды**, и это не безобидно: счётчик правила трёх попыток растёт вдвое быстрее, поэтому слепой повтор блокируется уже на третьей попытке, а не на четвёртой, а каждая запись журнала задваивается и считать по нему становится нельзя. Обе установки при этом по отдельности исправны, и никаких других признаков поломка не подаёт — замерено на живой сборке.
>
> Начиная с версии 1.11.0 `session_start.py` обнаруживает такое сочетание и говорит о нём в начале сессии. Убрать: либо `.claude/hooks/` вместе с блоком `hooks` из `.claude/settings.json`, либо сам плагин — `/plugin uninstall agents-best-teams@sergvss`.

Если плагины не подходят: склонируй репозиторий и скопируй нужное.

```bash
git clone https://github.com/sergvss/agents-best-teams.git
cd agents-best-teams

PROJECT=/path/to/your-project
mkdir -p "$PROJECT/.claude/agents" "$PROJECT/.claude/skills" "$PROJECT/.claude/hooks"

# Шаблоны агентов — адаптировать под проект после копирования.
# Маской "все .md" здесь копировать нельзя: в каталоге лежат два файла,
# которые ролями не являются. README.md — оглавление каталога, а
# external-llm-reviewer.md — паттерн вызова внешней модели, у него нет
# поля tools, зато есть name: попав в .claude/agents/, он зарегистрируется
# как роль без единого инструмента, которую оркестратору некуда позвать.
for f in templates/*.md; do
  case "$(basename "$f")" in README.md|external-llm-reviewer.md) continue ;; esac
  cp "$f" "$PROJECT/.claude/agents/"
done

# Принципы и чек-листы: роли ссылаются на них относительным путём
# ../principles/..., и после копирования в .claude/agents/ этот путь
# указывает на .claude/principles/. Без них ссылки внутри ролей ведут в никуда.
cp -r principles checklists "$PROJECT/.claude/"

# Чек-листы как скиллы
cp -r skills/* "$PROJECT/.claude/skills/"

# Защитные хуки — копировать все .py разом, а не выборочно.
# settings.example.json объявляет девять хуков, и каждому нужен свой файл;
# messages.py нужен всем — в нём текст сообщений, без него ничего не стартует.
cp hooks/*.py "$PROJECT/.claude/hooks/"
```

Маска `*.py` здесь не лень, а защита от самой частой ошибки установки: скопировать `guard.py` и решить, что готово. Конфигурация ссылается на `guard.py`, `approval_log.py`, `ledger_log.py`, `branch_hint.py`, `retry_guard.py`, `session_start.py`, `denial_guidance.py` и `review_gate.py`; недостающий файл хука на `PreToolUse` — `guard.py`, `review_gate.py`, `retry_guard.py`, `branch_hint.py` — останавливает работу: `guard.py` без `messages.py` отвечает отказом сразу на обоих языках и выходит с кодом 2, отсутствующий скрипт даёт «can't open file» и тот же код 2. Для `PreToolUse` код 2 — блокирующая ошибка, то есть работа встанет. Так и задумано: раньше в первом из этих двух случаев был код 1, а он хук роняет, но вызов пропускает — защита снималась тихо, и об этом никто не узнавал. Громкий отказ хуже незаметно снятой защиты только на вид. Хуки на событиях, которые ничего не блокируют, — `approval_log.py`, `ledger_log.py`, `session_start.py`, `denial_guidance.py`, — без своего файла работу не останавливают: не появятся журналы и подсказки, а ошибку видно в выводе хука.

Девятый, `verify.py`, подключён на событие `Stop`, но молчит, пока для проекта нет команды тестов в файле пользователя `~/.claude/agents-best-teams/verify.json`. Подробно — [hooks/README.md](../hooks/README.md).

Конфигурацию хуков переноси вручную:

```bash
# Если .claude/settings.json ещё нет
cp hooks/settings.example.json "$PROJECT/.claude/settings.json"
# macOS и Linux: интерпретатор там называется python3, а в конфигурации - python
sed -i 's/"command": "python"/"command": "python3"/g' "$PROJECT/.claude/settings.json"
```

Без этой замены на macOS и Linux хуки молча не запускаются и защиты нет — ошибки никто не покажет. Проверка `python3 --version` и подробности — [hooks/README.md](../hooks/README.md#требования).

⚠ Если `settings.json` уже существует — **не копируй поверх**, иначе потеряешь свои настройки. Открой оба файла и перенеси в свой только блок `"hooks"`, оставив остальные ключи как были.

Язык сообщений хуков по умолчанию английский. Русский:

```bash
printf 'ru\n' > "$PROJECT/.claude/.abt-lang"
```

После установки обязательно проверь, что хуки действительно работают — [hooks/README.md](../hooks/README.md#проверь-что-защита-встала--это-обязательный-шаг). Незапустившийся хук неотличим от отсутствующего.

> **Android и Termux.** Хуки Claude Code этот раздел не затрагивает: конфигурация вызывает `python` явно, и бит исполнения файлу не нужен. Но если рядом с методологией ты ставишь **git-хуки** в репозитории на `/storage/emulated/0`, git их молча игнорирует: файлы там не могут быть исполняемыми (`hook was ignored because it's not set as executable`). Нужна обёртка вне `/storage` — например, `~/.config/git-hooks/<проект>/pre-commit` с `exec sh <репозиторий>/scripts/githooks/pre-commit` — и `git config core.hooksPath` на эту папку.

### Codex

Для Codex есть отдельный плагин - только слой процесса. Он лежит в [codex/agents-best-teams/](../codex/agents-best-teams/), каталог для Codex - [.agents/plugins/marketplace.json](../.agents/plugins/marketplace.json).

```bash
# Каталог прямо из GitHub (или локальный путь к клону: codex plugin marketplace add ./agents-best-teams)
codex plugin marketplace add sergvss/agents-best-teams
codex plugin add agents-best-teams@sergvss
# Проверка: у плагина статус installed, enabled
codex plugin list --marketplace sergvss
```

**Подтверди хук старта, без него скиллы почти не работают.** Открой Codex, введи `/hooks` (в настольном приложении - **Settings > Hooks**) и доверь хук `SessionStart` от `agents-best-teams`. Он только выводит файл [hooks/process.md](../codex/agents-best-teams/hooks/process.md) - подсказку, какой скилл когда открыть. Codex с версии 0.176 показывает модели одни имена скиллов, без описаний, и сама она их не открывала: 0 из 5 прогонов, с подсказкой - 14 из 15 (Codex 0.179, `gpt-6-luna`). После обновления плагина Codex может попросить подтвердить хук снова.

Не хочешь хук - скопируй текст этого файла в `AGENTS.md` проекта. Ещё путь - вернуть описания: `omit_skill_descriptions = false` в разделе `[features]` файла `~/.codex/config.toml`, но это слабее: 3 из 5.

Обновить: `codex plugin marketplace upgrade sergvss`. Удалить: `codex plugin remove agents-best-teams@sergvss`.

**Что входит.** Девять скиллов процесса: `clarify-task`, `test-first`, `debug-root-cause`, `start-branch`, `finish-branch`, `implementation-path`, `planning-checklist`, `context-checklist`, `tool-checklist`. Какой скилл когда открыть, говорит хук старта. Полный чек-лист лежит рядом со скиллом, в `references/`. Текст переписан там, где механика Claude Code в Codex не работает: работа роли - отдельному агенту через `spawn_agent`, вместо окна хука - вопрос пользователю, `rg` и `apply_patch` вместо инструментов Grep, Read и Edit, worktree - через `codex --worktree` или `git worktree add`.

**Чего нет.**
- **Защитных хуков.** В Codex у хука нет окна подтверждения `ask`: правила «спроси человека» пришлось бы переделать в отказ, а это другая защита. Замер на 4 742 командах Codex из истории сопровождающего: `guard.py` не остановил бы ни одной опасной, три срабатывания - ложные. Защиту в Codex дают его песочница и правила одобрения.
- **Ролей.** У роли Codex нельзя задать свои права: ревьюер получил бы запись наравне с разработчиком, а матрица прав - основа ролей методологии.
- **Скиллов про роли и хуки:** `setup-agent-team`, `diagnose-hooks`, `permission-checklist`.

Пакет генерируется из `skills/` и `checklists/`. После их правки или смены `VERSION` пересобери его: `python -X utf8 scripts/build_codex_plugin.py`. Тест `hooks/tests/test_codex_package.py` падает, если пакет устарел.

### Orca

Плагин для [Orca](https://github.com/stablyai/orca) показывает, насколько методология настроена в проекте. Он лежит в [orca/](../orca/) и ставится отдельно от плагина Claude Code:

```bash
# Клон держите на месте: из него ставится и обновляется плагин
git clone https://github.com/sergvss/agents-best-teams
orca plugin install <путь-к-клону>/agents-best-teams/orca
```

Ссылка на подпапку в GitHub (`.../tree/v1.48.0/orca`) не подходит: Orca 1.4.287 принимает `v1.48.0/orca` за имя тега, а плагин из подпапки ставит только из папки или из каталога плагинов. Orca покажет, какой доступ просит плагин, и команду с `--approve <отпечаток>` - повторите её. Обновить: `git pull` в клоне и та же команда `orca plugin install`. Плагин просит чтение рабочих пространств, свои настройки и своё хранилище. Он запускает `python` с `hooks/team_health.py` и, по кнопке «Поручить агенту», `orca agent launch`.

**Что он показывает.** В строке состояния - имя проекта в фокусе и счёт вида `6/9`. Клик открывает панель справа: что не настроено, а ниже зелёным - что уже готово. Девять проверок: роли развёрнуты, роли адаптированы, шлюз ревью, язык сообщений, политика веток, команда тестов для `verify.py`, внешние модели в `agents.config`, `PROJECT_MAP.md`, нет двойной установки.

**Кнопки.** Простые пункты панель настраивает сама: включить шлюз ревью, выбрать политику веток и язык. Остальные кнопка «Поручить агенту» отдаёт новому чату Claude в этом проекте с готовым заданием.

**Язык панели** - как у Orca. Сменить: Settings → Plugins → Best Teams → Language.

**Нужен плагин Claude Code 1.48.0 или новее.** Проверки делает `hooks/team_health.py`: панель ищет его рядом с собой, а иначе - в установленном плагине `agents-best-teams@sergvss`. В 1.47.0 его нет, и строка покажет `Best Teams ?`. Нужен Python 3.8+.

### Cursor

```bash
# Cursor читает .cursor/rules/ — копируй принципы туда как контекст-правила
cp principles/*.md /path/to/your-project/.cursor/rules/
# Шаблоны агентов используй через @-mention при разговоре или сохрани в docs/agents/
cp -r templates /path/to/your-project/docs/agents/
```

### Любая другая agent-платформа

Положи `../templates/` в директорию, где твоя платформа подгружает определения агентов (обычно `<project>/.agents/`, `<platform>/agents/` или эквивалент). `../principles/` — как общий контекст или CLAUDE.md-like файл.

> **Заметка про пути в шаблонах:** в `../templates/*.md` пути persistent memory указаны как `.claude/agent-memory/<agent>/` — это конвенция Claude Code. Для других платформ замени `.claude/` на эквивалентную директорию (Cursor → `.cursor/`, Codex → `~/.codex/`, и т.д.). Сама механика memory (что хранить, как обновлять) не зависит от платформы — см. `../principles/06-memory-hygiene.md`.
