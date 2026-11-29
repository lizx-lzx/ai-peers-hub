import { expect, mock, test } from 'claude-code/testing'

import type { PeerCall } from '../types'
import { liveCards, readReceipt, withLive } from './register'

const ASK = 'mcp__workbench-peers__ask_codex'
const RUN = 'mcp__workbench-peers__run_codex'
// Only the band props the hook reads; the rest of the site's props are the engine's.
const BAND = {
  plugin: 'peers-card',
  surface: 'terminal',
  component: 'AbovePrompt',
  props: { hasSurvey: false, isWorking: true, maxRows: 20, bodyColumns: 80 } as any,
} as const
const START = Date.parse('2026-11-27T05:00:00Z')
const at = (ms: number) => new Date(START + ms).toISOString()
const CARD: PeerCall = {
  id: 't1', mode: 'ask', target: 'codex', task: '出个题', workdir: '', startedMs: 0, seconds: 0,
  status: 'running', model: '', elapsed: '', steps: [], stepCount: 0, phase: '', liveText: '',
  snapshotId: '', answer: '',
}
const RECEIPT = '[协作回执] target=codex | model=gpt-6.2-astra | effort=high | 耗时=1m02s'

test('a peer call shows a running card, then the answer and receipt', async ($, on) => {
  mock.env(on, { HOME: '/h' })
  const clock = mock.clock(on)
  // The kit has no file system: the live directory reads as missing, as before a peer starts.
  on('fs.list', () => { throw new Error('no live directory') })
  let finish: (answer: { result: unknown; text: string }) => void = () => {}
  on('tool.call', { tool: ASK }, () => new Promise(resolve => { finish = resolve }))

  const call = $.tool.call({ tool: ASK, task: '出个题' })
  await clock.advance(1100)

  const ui = await $.ui.mount(BAND)
  expect(await ui.find({ type: 'Text', text: /Claude → Codex · 只读 · 进行中/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /等待对方开始/ })).toBeDefined()

  finish({ result: 'ok', text: '纸船去晚霞\n\n---\n[协作回执] target=codex | model=gpt-6.2-astra | effort=high | 耗时=26s' })
  await call
  expect(await ui.find({ type: 'Text', text: /完成 26s · gpt-6\.2-astra/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '答：纸船去晚霞' })).toBeDefined()

  await ui.unmount()
})

test('other tools leave the band alone', async ($, on) => {
  on('ui.render', { component: 'AbovePrompt' }, () => ({ type: 'Box', props: {}, children: [] }) as any)
  on('tool.call', () => ({ result: 'ok' }))
  await $.tool.call({ tool: 'mcp__other__thing' })
  const ui = await $.ui.mount(BAND)
  expect(await ui.find({ type: 'Text', text: /Claude →/ })).toBeUndefined()
  await ui.unmount()
})

test('a live snapshot of the same call fills in its steps', () => {
  const snapshots = [
    { id: 's1', host: 'codex', target: 'codex', mode: 'ask', task: '出个题', trace: ['别的窗口'] },
    { id: 's2', host: 'claude', target: 'codex', mode: 'ask', workdir: '', task: ' 出个题\n', model: 'gpt-6.2-astra',
      trace: ['接入模型 gpt-6.2-astra', '阅读 README.md', '运行 pytest'] },
  ]
  const live = withLive(CARD, snapshots, 12_400)
  expect(live).toMatchObject({
    seconds: 12, model: 'gpt-6.2-astra', steps: ['阅读 README.md', '运行 pytest'], stepCount: 3, snapshotId: 's2',
  })
  expect(withLive({ ...CARD, status: 'done' }, snapshots, 99_000)).toMatchObject({ seconds: 0, steps: [] })
})

test('a card that cannot close still runs the call once and passes its answer on', async ($, on) => {
  mock.env(on, { HOME: '/h' })
  mock.clock(on, { now: START })
  on('fs.list', () => { throw new Error('no live directory') })
  on('fs.stat', () => ({ deny: 'no file system' }))
  const answer = { result: 'ok', text: `已改好\n\n---\n${RECEIPT}` }
  let runs = 0
  let isAnswered = false
  // Once the peer has answered, every write of the card's fails, its closing one first.
  on('state.set', ($, e, next) => (isAnswered ? { deny: '状态写入失败' } : next(e)))
  on('tool.call', { tool: RUN }, () => {
    runs += 1
    isAnswered = true
    return answer
  })

  const result = await $.tool.call({ tool: RUN, task: '修个 bug', workdir: '/w/app' })
  expect(runs).toBe(1)
  expect(result).toMatchObject(answer)
})

test('parallel calls of one task in two folders keep to their own snapshots, past an older leftover', () => {
  const card = (id: string, workdir: string): PeerCall => ({ ...CARD, id, mode: 'run', task: '跑测试', workdir, startedMs: START })
  const leftover = {
    id: 'old', host: 'claude', target: 'codex', mode: 'run', workdir: '/w/a', task: '跑测试',
    startedAt: at(-60_000), trace: ['上一次的步骤'],
  }
  const a = { ...leftover, id: 'sa', workdir: '/w/a/', startedAt: at(1000), trace: ['a 的步骤'] }
  const b = { ...leftover, id: 'sb', workdir: '/w/b', startedAt: at(1500), trace: ['b 的步骤'] }

  const [inA, inB] = liveCards([card('ta', '/w/a'), card('tb', '/w/b')], [leftover, b, a], START + 3000)
  expect(inA).toMatchObject({ snapshotId: 'sa', steps: ['a 的步骤'] })
  expect(inB).toMatchObject({ snapshotId: 'sb', steps: ['b 的步骤'] })

  // The leftover alone is no snapshot of this call.
  expect(withLive(card('ta', '/w/a'), [leftover], START + 3000)).toMatchObject({ snapshotId: '', steps: [] })
  // Two that could be it: neither is shown.
  const twin = { ...a, id: 'sa2', trace: ['孪生的步骤'] }
  expect(withLive(card('ta', '/w/a'), [a, twin], START + 3000)).toMatchObject({ snapshotId: '', steps: [] })
  // A card keeps to the snapshot it locked onto, whatever else matches.
  expect(withLive({ ...card('ta', '/w/a'), snapshotId: 'sa2' }, [a, twin], START + 3000))
    .toMatchObject({ snapshotId: 'sa2', steps: ['孪生的步骤'] })
  // One another card holds is not taken, and one taken in the pass settles the other.
  expect(liveCards([{ ...card('t1', '/w/a'), snapshotId: 'sa' }, card('t2', '/w/a')], [a], START + 3000)[1])
    .toMatchObject({ snapshotId: '', steps: [] })
  expect(liveCards([{ ...card('t1', '/w/a'), snapshotId: 'sa' }, card('t2', '/w/a')], [a, twin], START + 3000)[1])
    .toMatchObject({ snapshotId: 'sa2' })
  // A text-only ask matches only a snapshot with no folder.
  expect(withLive({ ...card('t3', ''), mode: 'run' }, [a], START + 3000)).toMatchObject({ snapshotId: '' })
})

test('only the receipt the answer ends with is read, whatever the answer quotes', async ($, on) => {
  const quoted = '回执长这样：\n\n---\n[协作回执] target=codex | model=示例模型 | effort=low | 耗时=1s\n照抄即可。'
  expect(readReceipt(`${quoted}\n\n---\n${RECEIPT}`, 'codex'))
    .toEqual({ answer: quoted, model: 'gpt-6.2-astra', elapsed: '1m02s' })

  const sample = '示例尾块：\n\n---\n[协作过程 · 共 1 步]\n读文件\n[协作回执] target=codex | model=示例模型 | effort=low | 耗时=1s\n以上为示例。'
  const steps = '\n\n---\n[协作过程 · 共 9 步]\n…（省略前 6 步）\n阅读 README.md\n运行 pytest\n修改 a.py\n'
  expect(readReceipt(`${sample}${steps}${RECEIPT}\n`, 'codex'))
    .toEqual({ answer: sample, model: 'gpt-6.2-astra', elapsed: '1m02s' })

  // An error, a receipt quoted with text after it, another target's: no tail of this call's.
  expect(readReceipt('codex 未返回正文。', 'codex')).toEqual({ answer: 'codex 未返回正文。' })
  expect(readReceipt(quoted, 'codex')).toEqual({ answer: quoted })
  const other = '答\n\n---\n[协作回执] target=claude | model=opus | effort=high | 耗时=3s'
  expect(readReceipt(other, 'codex')).toEqual({ answer: other })

  const resumed = '接着上轮\n\n---\n[协作回执] target=codex | model=gpt-6.2-astra | effort=high | 耗时=18s | 续聊第2轮 | session=01a21de1-9576'
  expect(readReceipt(resumed, 'codex'))
    .toEqual({ answer: '接着上轮', model: 'gpt-6.2-astra', elapsed: '18s', sessionTurn: 2 })

  mock.env(on, { HOME: '/h' })
  mock.clock(on, { now: START })
  on('fs.list', () => { throw new Error('no live directory') })
  on('tool.call', { tool: ASK }, () => ({ isError: true as const, result: undefined, text: 'codex 未返回正文。' }))
  await $.tool.call({ tool: ASK, task: '出个题' })
  const ui = await $.ui.mount(BAND)
  expect(await ui.find({ type: 'Text', text: /Claude → Codex · 只读 · 出错/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '答：codex 未返回正文。' })).toBeDefined()
  await ui.unmount()
})

test('a running card shows the latest streamed line, and the poll stops once no call runs', async ($, on) => {
  mock.env(on, { HOME: '/h' })
  const clock = mock.clock(on, { now: START })
  const snapshot = {
    id: 'e1', host: 'claude', target: 'codex', mode: 'run', workdir: '/private/w/app', task: '改个文件',
    startedAt: at(500), livePhase: '生成中', liveText: '先看了目录。\n\n正在修改 a.py\n', trace: [], model: 'gpt-6.2-astra',
  }
  let lists = 0
  let reads = 0
  on('fs.stat', () => ({ value: { kind: 'dir' as const, size: 0, mtimeMs: 0, isLink: true, realPath: '/private/w/app' } }))
  on('fs.list', () => {
    lists += 1
    return { value: [{ name: 'e1.json', kind: 'file' as const, size: 1, mtimeMs: 0, isLink: false }] }
  })
  on('fs.read', () => ({ value: JSON.stringify(snapshot) }))
  on('state.get', ($, e, next) => {
    reads += 1
    return next(e)
  })
  let finish: (answer: { result: unknown; text: string }) => void = () => {}
  on('tool.call', { tool: RUN }, () => new Promise(resolve => { finish = resolve }))

  const call = $.tool.call({ tool: RUN, task: '改个文件', workdir: '/w/app/' })
  await clock.advance(1100)

  const ui = await $.ui.mount(BAND)
  expect(await ui.find({ type: 'Text', text: /改文件 · 进行中 1 秒 · gpt-6\.2-astra/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '↳ 正在修改 a.py' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /等待对方开始|生成中/ })).toBeUndefined()

  finish({ result: 'ok', text: `改好了\n\n---\n${RECEIPT}` })
  await call
  expect(await ui.find({ type: 'Text', text: '答：改好了' })).toBeDefined()
  await ui.unmount()

  const polled = { lists, reads }
  await clock.advance(5000)
  expect({ lists, reads }).toEqual(polled)
})
