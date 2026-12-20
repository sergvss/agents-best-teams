// Панель справа: девять проверок проекта в фокусе и кнопки у ненастроенных. Данные и действия -
// в плагине (main.mjs), панель только показывает и передаёт нажатие.
// Сборки нет: Orca сама убирает типы и собирает JSX.
import {
  atom,
  Badge,
  Button,
  EmptyState,
  env,
  Heading,
  IconButton,
  plugin,
  read,
  Row,
  Separator,
  set,
  Stack,
  Text,
  type PanelContext
} from 'orca'

type Action = { kind: 'fix' | 'agent'; label: string; value?: string }
type Check = { id: string; ok: boolean; title: string; note: string; actions: Action[] }
type Report = { name: string; score: number; total: number; done_title: string; missing_title: string; checks: Check[] }

/** Последний отчёт по проекту в фокусе; null - проекта нет или он не на этой машине. */
const report = atom<Report | null>(null)
/** Пока кнопка работает - её пункт; остальные кнопки неактивны, чтобы не запустить дважды. */
const busy = atom<string | null>(null)
/** Ошибка последнего нажатия: молча проглоченный отказ выглядел бы как «ничего не произошло». */
const failure = atom<string | null>(null)

/** Подписка на пересчёт и первый запрос; всё, что в subscriptions, закрывается вместе с панелью. */
export function setup(ctx: PanelContext): void {
  ctx.subscriptions.push(plugin.on('health.changed', (payload) => set(report, payload as Report | null)))
  // Язык Orca видит только панель: сообщаем его плагину, он отвечает отчётом на этом языке
  void plugin.request('health.locale', { locale: env.locale }).then((answer) => set(report, answer as Report | null))
}

async function press(check: Check, action: Action): Promise<void> {
  set(busy, check.id)
  set(failure, null)
  try {
    if (action.kind === 'fix') {
      await plugin.request('health.fix', { check: check.id, value: action.value })
    } else {
      await plugin.request('health.agent', { check: check.id })
    }
  } catch (error) {
    set(failure, `${check.title}: ${(error as Error)?.message ?? error}`)
  } finally {
    set(busy, null)
  }
}

/** Одна строка ненастроенного пункта: название и пояснение слева, маленькие кнопки справа. */
function MissingRow({ check, running }: { check: Check; running: string | null }) {
  return (
    <Row justify="between" align="center" gap="sm">
      <Stack gap="none">
        <Text size="sm" weight="medium">{check.title}</Text>
        <Text size="xs" muted>{check.note}</Text>
      </Stack>
      <Row gap="xs">
        {check.actions.map((a) =>
          a.kind === 'agent' ? (
            // Агент - значком: подпись «Поручить агенту» одинакова у всех и видна при наведении
            <IconButton key="agent" icon="agent" label={a.label} size="sm" variant="ghost"
              disabled={running !== null} onPress={() => press(check, a)} />
          ) : (
            <Button key={a.value} size="xs" variant="outline"
              disabled={running !== null} onPress={() => press(check, a)}>
              {a.label}
            </Button>
          )
        )}
      </Row>
    </Row>
  )
}

/** Строка настроенного пункта: зелёная галочка, название и пояснение - тот же размер, что у ненастроенных. */
function DoneRow({ check }: { check: Check }) {
  return (
    <Row gap="sm" align="start">
      <Text tone="success" weight="semibold">✓</Text>
      <Stack gap="none">
        <Text size="sm" weight="medium">{check.title}</Text>
        <Text size="xs" muted>{check.note}</Text>
      </Stack>
    </Row>
  )
}

export default function Panel() {
  const r = read(report)
  const running = read(busy)
  const error = read(failure)
  if (!r) {
    return <EmptyState title="Best Teams" icon="info" description="Open a local project: its nine checks show here." />
  }
  // Цвет - как у строки состояния: всё зелёное, до четырёх пробелов жёлтое, больше - красное
  const tone = r.score === r.total ? 'success' : r.score >= r.total - 4 ? 'warning' : 'danger'
  const missing = r.checks.filter((c) => !c.ok)
  const done = r.checks.filter((c) => c.ok)
  return (
    <Stack gap="sm">
      <Row justify="between" align="center">
        <Heading>{r.name}</Heading>
        <Badge tone={tone}>{`${r.score}/${r.total}`}</Badge>
      </Row>
      {error ? <Text tone="danger" size="xs">{error}</Text> : null}
      {missing.length ? <Text size="xs" muted weight="semibold">{r.missing_title}</Text> : null}
      {missing.map((c, i) => (
        <Stack key={c.id} gap="sm">
          {i > 0 ? <Separator /> : null}
          <MissingRow check={c} running={running} />
        </Stack>
      ))}
      {/* Настроенное - ниже, отделено линией и подписью: видно сразу, но не мешает недостающему */}
      {done.length ? (
        <Stack gap="sm">
          {missing.length ? <Separator /> : null}
          <Text size="xs" muted weight="semibold">{r.done_title}</Text>
          {done.map((c) => (
            <DoneRow key={c.id} check={c} />
          ))}
        </Stack>
      ) : null}
    </Stack>
  )
}
