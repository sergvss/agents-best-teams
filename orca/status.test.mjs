// Тесты чистой логики строки состояния. Запуск: node --test orca/status.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { join } from 'node:path'
import { findAction, findScript, langArgs, statusFor } from './status.mjs'

const check = (id, ok) => ({ id, ok, title: `T-${id}`, note: `N-${id}` })
const report = (okCount, name = 'proj') => ({
  name,
  hint: 'Click for details',
  score: okCount,
  total: 9,
  summary: `${name}: ${okCount} of 9 set up`,
  missing_title: 'Missing:',
  checks: Array.from({ length: 9 }, (_, i) => check(`c${i}`, i < okCount)),
})

test('all nine - green, the project is named in the bar', () => {
  const s = statusFor(report(9))
  assert.equal(s.text, 'Best Teams · proj 9/9')
  assert.equal(s.tone, 'success')
  assert.equal(s.icon, 'check')
  assert.equal(s.tooltip, 'proj: 9 of 9 set up. Click for details')
})

test('five of nine - yellow, one short line; the list is in the panel', () => {
  const s = statusFor(report(5))
  assert.equal(s.tone, 'warning')
  assert.equal(s.icon, 'warning')
  assert.equal(s.tooltip, 'proj: 5 of 9 set up. Click for details')
})

test('limits of Orca: text up to 64, tooltip up to 256 - else the whole update is refused', () => {
  const s = statusFor(report(5, 'x'.repeat(300)))
  assert.ok(s.text.length <= 64, s.text.length)
  assert.ok(s.tooltip.length <= 256, s.tooltip.length)
})

test('four of nine - red', () => {
  assert.equal(statusFor(report(4)).tone, 'danger')
})

test('no report - a visible question mark, not a silent gap', () => {
  const s = statusFor(null)
  assert.equal(s.text, 'Best Teams ?')
  assert.equal(s.visible, true)
})

test('script: working copy wins over the installed plugin', () => {
  const here = join('repo', 'orca')
  const local = join(here, '..', 'hooks', 'team_health.py')
  assert.equal(findScript(here, 'home', (p) => p === local, () => '{}'), local)
})

test('script: installed plugin from installed_plugins.json', () => {
  const installed = join('cache', '1.48.0', 'hooks', 'team_health.py')
  const read = () => JSON.stringify({ plugins: { 'other@x': [{ installPath: 'nope' }],
    'agents-best-teams@sergvss': [{ scope: 'user', installPath: join('cache', '1.48.0') }] } })
  assert.equal(findScript('x', 'home', (p) => p === installed, read), installed)
})

test('script: nothing installed - null', () => {
  assert.equal(findScript('x', 'home', () => false, () => { throw new Error('no file') }), null)
})

const withActions = {
  checks: [
    { id: 'branches', ok: false, actions: [{ kind: 'fix', value: 'auto' }, { kind: 'fix', value: 'off' }] },
    { id: 'roles', ok: false, actions: [{ kind: 'agent', prompt: 'deploy' }] },
    { id: 'language', ok: true, actions: [] },
  ],
}

test('button: only one the report offers', () => {
  assert.equal(findAction(withActions, 'branches', 'fix', 'off').value, 'off')
  assert.equal(findAction(withActions, 'roles', 'agent').prompt, 'deploy')
  // Значение, которого в отчёте нет, и пункт без кнопок - отказ
  assert.equal(findAction(withActions, 'branches', 'fix', 'always'), null)
  assert.equal(findAction(withActions, 'language', 'fix', 'ru'), null)
  assert.equal(findAction(withActions, 'roles', 'fix', 'x'), null)
  assert.equal(findAction(null, 'roles', 'agent'), null)
})

test('language: Orca by default, the setting wins, project when nothing is known', () => {
  assert.deepEqual(langArgs(undefined, 'ru-RU'), ['--lang', 'ru'])
  assert.deepEqual(langArgs('orca', 'en-US'), ['--lang', 'en'])
  // Языка, которого у плагина нет, - английский, а не язык проекта
  assert.deepEqual(langArgs('orca', 'de'), ['--lang', 'en'])
  // Панель ещё не открывалась - язык Orca неизвестен: остаётся язык проекта
  assert.deepEqual(langArgs('orca', null), [])
  assert.deepEqual(langArgs('project', 'ru-RU'), [])
  assert.deepEqual(langArgs('en', 'ru-RU'), ['--lang', 'en'])
})
