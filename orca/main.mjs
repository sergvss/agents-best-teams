// Плагин Orca: в строке состояния - насколько методология настроена в проекте в фокусе.
// Считает не сам: вызывает hooks/team_health.py, тот же разбор, что у хуков.
// Пишет только по кнопке панели: одна настройка через team_health.py --fix или новый чат агента.
import { execFile } from 'node:child_process'
import { existsSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { findAction, findScript, langArgs as langFor, statusFor } from './status.mjs'

const STATUS_ID = 'health'
// Настройку меняют правкой файлов, события на это нет - перечитываем раз в полминуты
const POLL_MS = 30_000
const PYTHON = process.platform === 'win32' ? 'python' : 'python3'
const HERE = dirname(fileURLToPath(import.meta.url))

let timer = null

// CLI Orca: открыть свою панель плагин может только через `orca plugin open`
function orcaBin() {
  const candidates = [
    process.env.ORCA_CLI_COMMAND,
    join(dirname(process.execPath), 'resources', 'bin', 'orca.exe'),
    join(dirname(process.execPath), '..', 'Resources', 'bin', 'orca'),
  ]
  return candidates.find((path) => path && existsSync(path)) ?? 'orca'
}

function runOrca(args) {
  return new Promise((resolve, reject) => {
    execFile(orcaBin(), [...args, '--json'], { timeout: 20_000, windowsHide: true }, (error, stdout) => {
      let reply = null
      try {
        reply = JSON.parse(stdout)
      } catch {
        // ниже - ошибка процесса или нечитаемый ответ
      }
      if (reply?.ok) return resolve(reply.result)
      reject(new Error(reply?.error?.message ?? error?.message ?? 'unreadable reply from the orca CLI'))
    })
  })
}

// Ключ этого плагина: local.* при загрузке из папки, <владелец>.* при установке из GitHub
async function ownKey() {
  const { plugins } = await runOrca(['plugin', 'list'])
  const mine = plugins.filter((p) => p.pluginKey.endsWith('.agents-best-teams'))
  return (mine.find((p) => p.isDev) ?? mine[0])?.pluginKey
}

// Отчёт скрипта по одному проекту или null при любой ошибке. args - режим: --json или --fix
function runScript(script, args, project) {
  return new Promise((resolve) => {
    execFile(PYTHON, ['-X', 'utf8', script, ...args, project], { timeout: 20_000, windowsHide: true },
      (error, stdout) => {
        if (error) return resolve(null)
        try {
          resolve(JSON.parse(stdout))
        } catch {
          resolve(null)
        }
      })
  })
}

export default function activate(orca) {
  const status = (fields) => orca.host.call('statusBar.update', { id: STATUS_ID, ...fields })
  let inflight = null
  let again = false
  let last = null
  let key = null

  // Путь проекта в фокусе: readContext даёт id, путь есть только в workspace.list
  async function focusedPath() {
    const context = await orca.host.call('workspace.readContext')
    if (!context?.workspaceId) return null
    const { workspaces } = await orca.host.call('workspace.list')
    const row = workspaces.find((w) => w.id === context.workspaceId)
    if (!row) orca.log(`focused ${context.workspaceId} (${context.displayName}) is not in workspace.list`)
    // Проект на другой машине (ssh, runtime) отсюда не прочитать
    return row && (row.hostId === 'local' || row.hostId === null) ? row.path : null
  }

  async function update() {
    const project = await focusedPath()
    if (!project) {
      publish(null)
      return status({ visible: false })
    }
    const script = findScript(HERE, homedir())
    if (!script) orca.log('team_health.py not found: no working copy and no installed agents-best-teams')
    const report = script ? await runScript(script, [...(await langArgs()), '--json'], project) : null
    publish(report)
    return status(statusFor(report))
  }

  // Отчёт - открытым панелям; лог - только при смене, чтобы видеть переключение проектов
  function publish(report) {
    const line = report ? `${report.name} ${report.score}/${report.total}` : 'no local workspace'
    if (line !== (last ? `${last.name} ${last.score}/${last.total}` : 'no local workspace')) orca.log(line)
    last = report
    orca.panels.post('health.changed', report)
  }

  // Язык из настройки плагина: только язык текстов, выбор языка в проекте он не меняет.
  // Язык Orca сообщает панель; он хранится, чтобы пережить перезапуск плагина
  async function langArgs() {
    const locale = await orca.storage.get('orcaLocale')
    return langFor(await orca.settings.get('language'), typeof locale === 'string' ? locale : null)
  }

  // Подряд идущие события сливаются в один пересчёт; пришедшее во время пересчёта не теряется
  function refresh() {
    if (inflight) {
      again = true
      return inflight
    }
    inflight = update()
      .catch((error) => orca.log(`update failed: ${error?.message ?? error}`))
      .finally(() => {
        inflight = null
        if (again) {
          again = false
          refresh()
        }
      })
    return inflight
  }

  orca.events.on('workspace.changed', () => refresh())
  orca.settings.onDidChange(() => refresh())
  orca.panels.handle('health.get', () => last)

  // Панель при открытии сообщает язык интерфейса Orca: самому плагину он не виден
  orca.panels.handle('health.locale', async (input) => {
    const locale = typeof input?.locale === 'string' ? input.locale.slice(0, 35) : null
    if (locale && locale !== (await orca.storage.get('orcaLocale'))) {
      await orca.storage.set('orcaLocale', locale)
      await refresh()
    }
    return last
  })

  // Кнопка «настроить сразу»: скрипт меняет одно значение и отвечает новым отчётом
  orca.panels.handle('health.fix', async (input) => {
    const report = last
    const action = findAction(report, input?.check, 'fix', input?.value)
    if (!action) throw Object.assign(new Error('this button is not in the current report'), { code: 'invalid_params' })
    const script = findScript(HERE, homedir())
    const fixed = script && (await runScript(script, [...(await langArgs()), '--fix', input.check, '--value', action.value], report.project))
    if (!fixed) orca.log(`fix ${input.check}=${action.value} failed in ${report.project}`)
    await refresh()
    return last
  })

  // Кнопка «поручить агенту»: чат Claude в этом проекте с заданием из отчёта
  orca.panels.handle('health.agent', async (input) => {
    const report = last
    const action = findAction(report, input?.check, 'agent')
    if (!action) throw Object.assign(new Error('this button is not in the current report'), { code: 'invalid_params' })
    await runOrca(['agent', 'launch', '--agent', 'claude', '--worktree', `path:${report.project}`,
      '--prompt', action.prompt, '--focus'])
    orca.log(`agent started in ${report.name} for ${input.check}`)
    return { started: true }
  })
  // Клик по строке состояния: пересчитать и показать панель с девятью пунктами
  orca.commands.register('refresh', async () => {
    await refresh()
    try {
      key ??= await ownKey()
      await runOrca(['plugin', 'open', key, '--panel', 'health'])
    } catch (error) {
      orca.log(`panel did not open: ${error?.message ?? error}`)
    }
    return last ? last.summary : 'No focused local workspace.'
  })
  timer = setInterval(refresh, POLL_MS)
  refresh()
}

export function deactivate() {
  clearInterval(timer)
  timer = null
}
