// Чистая логика строки состояния: из отчёта team_health.py - текст, значок, цвет, подсказка.
// Без Orca и без файлов, чтобы проверять её тестом.
import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'

// Отчёт скрипта -> поля statusBar.update. null - скрипт не найден или упал
export function statusFor(report) {
  if (!report) {
    return {
      text: 'Best Teams ?',
      icon: 'warning',
      tone: 'neutral',
      tooltip: 'agents-best-teams: the Claude Code plugin was not found, or its check failed. See `orca plugin logs`.',
      visible: true,
    }
  }
  const { score, total } = report
  // Всё настроено - зелёный; не хватает до четырёх пунктов - жёлтый; больше - красный
  const tone = score === total ? 'success' : score >= total - 4 ? 'warning' : 'danger'
  const icon = score === total ? 'check' : tone === 'warning' ? 'warning' : 'error'
  // Имя проекта в самой строке: иначе при одинаковом счёте не видно, что проект сменился.
  // Пределы Orca - 64 и 256 символов: длиннее - и statusBar.update отклоняется целиком
  const name = report.name.length > 32 ? `${report.name.slice(0, 31)}…` : report.name
  const tooltip = `${report.summary}. ${report.hint}`
  return {
    text: `Best Teams · ${name} ${score}/${total}`,
    icon,
    tone,
    // Список недостающего - в панели справа: подсказка Orca склеивает строки в одну
    tooltip: tooltip.length > 256 ? `${tooltip.slice(0, 255)}…` : tooltip,
    visible: true,
  }
}

// Путь к team_health.py: сначала рабочая копия репозитория (папка orca/ рядом с hooks/),
// затем установленный плагин Claude Code - тогда счёт обновляется вместе с ним
export function findScript(here, home, exists = existsSync, read = (p) => readFileSync(p, 'utf8')) {
  const local = join(here, '..', 'hooks', 'team_health.py')
  if (exists(local)) return local
  let plugins = {}
  try {
    plugins = JSON.parse(read(join(home, '.claude', 'plugins', 'installed_plugins.json'))).plugins ?? {}
  } catch {
    return null
  }
  for (const [key, entries] of Object.entries(plugins)) {
    if (!key.startsWith('agents-best-teams@') || !Array.isArray(entries)) continue
    for (const entry of entries) {
      const path = entry?.installPath && join(entry.installPath, 'hooks', 'team_health.py')
      if (path && exists(path)) return path
    }
  }
  return null
}

// Кнопка из последнего отчёта или null. Плагин выполняет только то, что отчёт сам предложил:
// панель не может попросить другое значение или своё задание агенту
export function findAction(report, checkId, kind, value) {
  const check = report?.checks?.find((c) => c.id === checkId)
  const action = check?.actions?.find((a) => a.kind === kind && (kind !== 'fix' || a.value === value))
  return action ?? null
}

// Язык текстов отчёта: настройка плагина, по умолчанию - язык интерфейса Orca.
// Язык Orca видит только панель; пока она не сообщила его, остаётся язык проекта
export function langArgs(setting, orcaLocale) {
  if (setting === 'ru' || setting === 'en') return ['--lang', setting]
  if (setting === 'project' || !orcaLocale) return []
  return ['--lang', orcaLocale.toLowerCase().startsWith('ru') ? 'ru' : 'en']
}
