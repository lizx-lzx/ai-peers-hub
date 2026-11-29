import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, Timer, ToolCallInput, ToolCallResult } from 'claude-code'

import type { PeerCall } from '../types'

// One card per workbench-peers call made in this session. Live progress comes from the
// snapshots peers.py writes for every running call; the final line from the tool's own result.
const calls = atom({ plugin: 'peers-card', key: 'calls' } as const, [] as PeerCall[])

const PEER_TOOL = /^mcp__workbench-peers__(ask|run)_(codex|antigravity|claude)$/
// The tail peers.py ends every answer with: an optional process section, then the receipt line.
const TAIL = /\n\n---\n(?:\[协作过程[^\n]*\n[\s\S]*?\n)?\[协作回执\] target=([^\s|]+) \| model=(.+?) \| effort=.+? \| 耗时=(\S+?)(?: \| 续聊第(\d+)轮)?(?: \| session=\S+)?\s*$/y
const TAIL_START = '\n\n---\n'
const NAMES: Record<string, string> = { claude: 'Claude', codex: 'Codex', antigravity: 'Antigravity' }
const LIVE_DIR = '/.local/share/rheometer/peers-logs/live'
// A snapshot started this long before its card went up is an earlier call's leftover.
const STALE_MS = 5000

export type LiveSnapshot = {
  id?: string
  host?: string
  target?: string
  mode?: string
  workdir?: string
  task?: string
  startedAt?: string
  model?: string
  sessionTurn?: number
  livePhase?: string
  liveText?: string
  trace?: string[]
}

const oneLine = (text: string) => text.split(/\s+/).join(' ').trim()
const lastLine = (text: string) => oneLine(text.split('\n').filter(line => line.trim()).pop() ?? '')
// A directory as peers.py records it: no repeated or trailing slashes, '' for none.
const normDir = (dir: string) => dir.trim().replace(/\/+/g, '/').replace(/(.)\/$/, '$1')

// The answer without its tail, and what the tail says; the text whole when it ends in no receipt
// of this target's (an error, an interruption). Read from the end, as the answer may quote one.
export function readReceipt(
  text: string,
  target: string,
): { answer: string; model?: string; elapsed?: string; sessionTurn?: number } {
  for (let at = text.lastIndexOf(TAIL_START); at >= 0; at = at > 0 ? text.lastIndexOf(TAIL_START, at - 1) : -1) {
    TAIL.lastIndex = at
    const tail = TAIL.exec(text)
    if (!tail) continue
    if (tail[1] !== target) return { answer: text }
    const out: { answer: string; model?: string; elapsed?: string; sessionTurn?: number } = {
      answer: text.slice(0, at),
      model: tail[2],
      elapsed: tail[3],
    }
    if (tail[4]) out.sessionTurn = Number(tail[4])
    return out
  }
  return { answer: text }
}

// The snapshot of this card's call: the one of its route, folder and task started since the card
// went up and held by no other card; none while two could be it.
function bindable(c: PeerCall, snapshots: readonly LiveSnapshot[], taken: readonly string[]) {
  const since = c.startedMs - STALE_MS
  const route = snapshots.filter(
    s => !!s.id && !taken.includes(s.id)
      && s.host === 'claude' && s.target === c.target && s.mode === c.mode
      && normDir(String(s.workdir ?? '')) === c.workdir
      // An unreadable time is no proof of age.
      && !(Date.parse(String(s.startedAt ?? '')) < since),
  )
  const exact = route.filter(s => String(s.task ?? '').trim() === c.task.trim())
  const same = exact.length ? exact : route.filter(s => oneLine(String(s.task ?? '')) === oneLine(c.task))
  return same.length === 1 ? same[0] : undefined
}

export function withLive(
  c: PeerCall,
  snapshots: readonly LiveSnapshot[],
  now: number,
  taken: readonly string[] = [],
): PeerCall {
  if (c.status !== 'running') return c
  const live = c.snapshotId ? snapshots.find(s => s.id === c.snapshotId) : bindable(c, snapshots, taken)
  const seconds = Math.round((now - c.startedMs) / 1000)
  // Between snapshots (one replaced mid-read, none yet) the card keeps what it last showed.
  if (!live?.id) return { ...c, seconds }
  const trace = live.trace ?? []
  return {
    ...c,
    snapshotId: live.id,
    seconds,
    model: live.model ?? c.model,
    sessionTurn: live.sessionTurn ?? c.sessionTurn,
    steps: trace.slice(-2),
    stepCount: trace.length,
    phase: live.livePhase ?? c.phase,
    liveText: lastLine(String(live.liveText ?? '')),
  }
}

// Every card against one read of the snapshots: a snapshot belongs to one call, so one a card
// holds, or takes earlier in the pass, is no other card's.
export function liveCards(list: readonly PeerCall[], snapshots: readonly LiveSnapshot[], now: number): PeerCall[] {
  const taken = list.flatMap(c => (c.snapshotId ? [c.snapshotId] : []))
  return list.map(c => {
    const next = withLive(c, snapshots, now, taken)
    if (next.snapshotId && !c.snapshotId) taken.push(next.snapshotId)
    return next
  })
}

async function loadSnapshots($: EngineInterface): Promise<LiveSnapshot[]> {
  const home = await $.env.get('HOME')
  if (!home) return []
  const dir = home + LIVE_DIR
  let entries
  try {
    entries = await $.fs.list(dir)
  } catch {
    return []
  }
  const out: LiveSnapshot[] = []
  for (const entry of entries) {
    if (entry.kind !== 'file' || entry.name.startsWith('.') || !entry.name.endsWith('.json')) continue
    try {
      // Each file is live/<id>.json; the id inside, when there, is the one that counts.
      out.push({ id: entry.name.slice(0, -'.json'.length), ...JSON.parse(String(await $.fs.read(`${dir}/${entry.name}`))) })
    } catch {
      // A snapshot replaced mid-read is picked up on the next tick.
    }
  }
  return out
}

let ticker: Timer | undefined
let refreshing = false
// The calls this module waits on: the poll runs while there is one.
const waiting = new Set<string>()

function stopTicker() {
  const timer = ticker
  ticker = undefined
  try {
    timer?.cancel()
  } catch {
    // A timer that will not stop finds nothing waiting on its next tick.
  }
}

async function refresh($: EngineInterface) {
  if (!waiting.size) {
    stopTicker()
    return
  }
  // A slow disk must not stack one second's read on the last.
  if (refreshing) return
  refreshing = true
  try {
    const snapshots = await loadSnapshots($)
    const now = await $.clock.now()
    await update($, calls, list => liveCards(list, snapshots, now))
  } catch {
    // The next tick tries again.
  } finally {
    refreshing = false
  }
}

// The call's workdir as peers.py records it: `~` expanded, the real path where the file system tells it.
async function workdirOf($: EngineInterface, e: ToolCallInput) {
  const raw = 'workdir' in e ? String(e.workdir ?? '').trim() : ''
  const home = /^~(\/|$)/.test(raw) ? await $.env.get('HOME') : undefined
  const dir = normDir(home ? home + raw.slice(1) : raw)
  if (!dir) return ''
  try {
    return (await $.fs.stat(dir, { resolve: true })).realPath ?? dir
  } catch {
    return dir
  }
}

// Puts up the call's card and starts the poll; false when no card went up.
async function open($: EngineInterface, e: ToolCallInput, mode: string, target: string): Promise<boolean> {
  const id = e.tool_use_id
  try {
    const card: PeerCall = {
      id,
      mode,
      target,
      task: 'task' in e ? String(e.task ?? '') : '',
      workdir: await workdirOf($, e),
      startedMs: await $.clock.now(),
      seconds: 0,
      status: 'running',
      model: '',
      elapsed: '',
      steps: [],
      stepCount: 0,
      phase: '',
      liveText: '',
      snapshotId: '',
      answer: '',
    }
    await update($, calls, list => [...list.filter(c => c.id !== id), card])
  } catch {
    return false
  }
  waiting.add(id)
  try {
    ticker ??= $.clock.every(1000, () => void refresh($))
  } catch {
    // Without the poll the card still shows the answer once the call ends.
  }
  return true
}

// Closes the call's card on what next(e) settled to: its result, or undefined when it threw.
// Never throws, so what the call settled to is what the hook settles to.
async function close($: EngineInterface, id: string, result: ToolCallResult | undefined) {
  waiting.delete(id)
  if (!waiting.size) stopTicker()
  try {
    const text = result === undefined ? '已中断' : result.deny ?? result.text ?? ''
    const failed = result === undefined || result.deny !== undefined || result.isError === true
    const end = await $.clock.now()
    await update($, calls, list =>
      list.map((c): PeerCall => {
        if (c.id !== id) return c
        const receipt = readReceipt(text, c.target)
        return {
          ...c,
          status: failed ? 'error' : 'done',
          seconds: Math.round((end - c.startedMs) / 1000),
          model: receipt.model ?? c.model,
          elapsed: receipt.elapsed ?? '',
          sessionTurn: receipt.sessionTurn ?? c.sessionTurn,
          answer: oneLine(receipt.answer),
        }
      }),
    )
  } catch {
    // The card stays as it last stood; the call's own result is untouched.
  }
}

export const register: Register = on => {
  on('prompt.submit', async ($, e, next) => {
    await update($, calls, list => list.filter(c => c.status === 'running'))
    return next(e)
  })

  on('tool.call', async ($, e, next) => {
    const match = PEER_TOOL.exec(e.tool)
    if (!match) return next(e)

    // The card is this plugin's alone: open and close swallow their own failures, so the one
    // next(e) below runs the call once (a run_* call edits files) and its answer or its error
    // goes on as it came.
    const isOpen = await open($, e, match[1] ?? 'ask', match[2] ?? '')
    let result: ToolCallResult | undefined
    try {
      result = await next(e)
      return result
    } finally {
      if (isOpen) await close($, e.tool_use_id, result)
    }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (e.surface !== 'terminal' || e.props.hasSurvey) return next(e)
    const list = await read($, calls)
    if (!list.length) return next(e)

    const { Box, Text } = $.ui.resolve(e)
    const framed = list.length * 5 <= e.props.maxRows

    return (
      <Box flexDirection="column" width={e.props.bodyColumns}>
        {list.map(c => {
          const icon = c.status === 'running' ? '✈' : c.status === 'done' ? '✓' : '✗'
          const color = c.status === 'running' ? 'claude' : c.status === 'done' ? 'success' : 'error'
          const state =
            c.status === 'running'
              ? `进行中 ${c.seconds} 秒`
              : c.status === 'done'
                ? `完成 ${c.elapsed || `${c.seconds}s`}`
                : '出错'
          const head = [
            `${icon} Claude → ${NAMES[c.target] ?? c.target}`,
            c.mode === 'run' ? '改文件' : '只读',
            c.sessionTurn && c.sessionTurn > 1 ? `续聊第${c.sessionTurn}轮` : '',
            state,
            c.model,
          ].filter(Boolean).join(' · ')
          const progress = c.steps.length
            ? c.steps.map(step => `↳ ${oneLine(step)}`)
            : [`↳ ${c.liveText || c.phase || '等待对方开始…'}`]
          if (c.stepCount > c.steps.length) progress[0] += `（共 ${c.stepCount} 步）`

          return (
            <Box
              key={c.id}
              flexDirection="column"
              paddingX={framed ? 1 : 0}
              borderStyle={framed ? 'round' : undefined}
              borderColor={framed ? color : undefined}
            >
              <Text bold color={color} wrap="truncate-end">{head}</Text>
              <Text dimColor wrap="truncate-end">问：{oneLine(c.task)}</Text>
              {c.status === 'running'
                ? progress.map((line, i) => (
                    <Text key={`step-${i}`} dimColor wrap="truncate-end">{line}</Text>
                  ))
                : <Text wrap="truncate-end">答：{c.answer}</Text>}
            </Box>
          )
        })}
      </Box>
    )
  })
}
