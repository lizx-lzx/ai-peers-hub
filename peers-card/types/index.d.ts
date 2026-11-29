export type PeerCall = {
  id: string
  mode: string
  target: string
  task: string
  // The call's workdir as peers.py records it (real path, no trailing slash); '' for a text-only ask.
  workdir: string
  startedMs: number
  seconds: number
  status: 'running' | 'done' | 'error'
  model: string
  elapsed: string
  steps: string[]
  stepCount: number
  phase: string
  // The latest non-empty line the peer has streamed so far.
  liveText: string
  // The live snapshot this card locked onto, `id` of live/<id>.json; '' until it is known.
  snapshotId: string
  sessionTurn?: number
  answer: string
}

declare module 'claude-code' {
  interface PluginState {
    'peers-card': { calls: PeerCall[] }
  }
}
