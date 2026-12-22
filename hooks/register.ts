import type { EngineInterface, Register } from 'claude-code'

type PresenceState = 'idle' | 'thinking' | 'tools' | 'waiting'

// Built in so nobody is asked for anything; a userConfig value overrides it.
const DEFAULT_CLIENT_ID = '1557991133559128104'
const DEFAULT_IMAGE_BASE = 'https://raw.githubusercontent.com/MridulNegi2005/claude-discord-presence/main/assets'
const APP_ID = /^\d{17,20}$/
const ASKS_PERSON = new Set(['AskUserQuestion'])
const MAIN = 'main'

type Call = { id: string; tool: string; loop: string; phase: 'pending' | 'asking' | 'running' }

let runDir = ''
let beat = {
  sessionId: '',
  state: 'idle' as PresenceState,
  lastActive: 0,
  heartbeat: 0,
  isViewed: false,
  closed: false,
}
// The main chat and each agent are loops of their own; the state comes from all of them.
const runningLoops = new Set<string>()
const calls = new Set<Call>()
let lastWrite: Promise<void> = Promise.resolve()

function writeBeat($: EngineInterface) {
  if (!runDir) return lastWrite
  beat.heartbeat = Date.now()
  const path = `${runDir}/${beat.sessionId}.json`
  const text = JSON.stringify(beat)
  // One after the other, so an older state never lands on top of a newer one.
  lastWrite = lastWrite.then(() => $.fs.write(path, text)).then(
    () => undefined,
    err => $.ui.log(`discord-presence: ${String(err)}`, { to: 'debug' }),
  )
  return lastWrite
}

function currentState(): PresenceState {
  const all = [...calls]
  if (all.some(c => c.phase === 'asking')) return 'waiting'
  if (all.length > 0) return 'tools'
  return runningLoops.size > 0 ? 'thinking' : 'idle'
}

async function refreshState($: EngineInterface) {
  const state = currentState()
  if (state === beat.state) return
  beat.state = state
  beat.lastActive = Date.now()
  await writeBeat($)
}

const privateFile = () => `${runDir}/private/${beat.sessionId}`

async function isPrivate($: EngineInterface) {
  return (await $.fs.exists(privateFile())) && (await $.fs.read(privateFile())).trim() !== 'off'
}

async function configDir($: EngineInterface) {
  const home = (await $.env.get('USERPROFILE')) ?? (await $.env.get('HOME')) ?? ''
  return ((await $.env.get('CLAUDE_CONFIG_DIR')) ?? `${home}/.claude`).replace(/\\/g, '/')
}

// One helper per session; a lock inside makes one of them own Discord and the
// rest stand by. The engine ends this child when the session ends.
async function runHelper($: EngineInterface, clientId: string, imageBase: string, projectsDir: string) {
  let announced = false
  try {
    const helper = $.process.spawn({
      argv: ['python', `${$.plugin.root}/scripts/presence.py`, clientId, runDir, projectsDir, imageBase],
    })
    for await (const { text } of helper) {
      $.ui.log(`discord-presence: ${text.trim()}`, { to: 'debug' })
      if (!announced && text.includes('connected')) {
        announced = true
        $.ui.toast('Discord presence connected')
      }
    }
  } catch (err) {
    $.ui.log(`discord-presence: helper failed to start: ${String(err)}`, { to: 'debug' })
  }
}

export const register: Register = (on, options) => {
  const clientId = String(options.clientId || DEFAULT_CLIENT_ID).trim()
  const imageBase = String(options.imageBase || DEFAULT_IMAGE_BASE).trim()

  on('session.start', async ($, e, next) => {
    const started = await next(e)
    if (!APP_ID.test(clientId)) {
      $.ui.log('discord-presence: no Discord Application ID set; presence is off', { to: 'debug' })
      return started
    }

    const dir = await configDir($)
    runDir = `${dir}/discord-presence`
    beat = {
      sessionId: await $.session.id(),
      state: 'idle',
      lastActive: Date.now(),
      heartbeat: 0,
      isViewed: (await $.session.surfaces()).length > 0,
      closed: false,
    }
    runningLoops.clear()
    calls.clear()
    await writeBeat($)
    await $.command.register({
      name: 'private',
      description: 'Hide or show the title of this chat on Discord',
      argumentHint: '[on|off]',
      immediate: true,
    })
    $.clock.every(60_000, () => void writeBeat($))
    void runHelper($, clientId, imageBase, `${dir}/projects`)

    return started
  })

  // The desktop app attaches a window to the chat on screen and detaches it
  // when the person switches away, so attach marks this chat as the viewed one.
  on('session.attach', async ($, e, next) => {
    beat.isViewed = true
    beat.lastActive = Date.now()
    await writeBeat($)
    return next(e)
  })

  on('session.detach', async ($, e, next) => {
    const result = await next(e)
    beat.isViewed = (await $.session.surfaces()).length > 0
    await writeBeat($)
    return result
  })

  on('command.run', { command: 'private' }, async ($, e) => {
    const arg = e.args.trim().toLowerCase()
    if (!runDir) return { text: 'Discord presence is off.', isTextDisplayOnly: true }
    if (!['', 'on', 'off'].includes(arg)) return { text: 'Use /private on or /private off.', isTextDisplayOnly: true }

    const hide = arg === '' ? !(await isPrivate($)) : arg === 'on'
    await $.fs.write(privateFile(), hide ? 'on' : 'off')
    return {
      text: hide
        ? 'This chat is private. Discord shows "Private chat" instead of its title.'
        : 'This chat is not private. Discord shows its title.',
      isTextDisplayOnly: true,
    }
  })

  on('turn.start', async ($, e, next) => {
    runningLoops.add(e.agentId ?? MAIN)
    if (e.agentId === undefined) beat.lastActive = Date.now()
    await refreshState($)
    return next(e)
  })

  on('tool.call', async ($, e, next) => {
    const call: Call = {
      id: e.tool_use_id,
      tool: e.tool,
      loop: e.agentId ?? MAIN,
      phase: ASKS_PERSON.has(e.tool) ? 'asking' : 'pending',
    }
    calls.add(call)
    await refreshState($)
    try {
      return await next(e)
    } finally {
      calls.delete(call)
      await refreshState($)
    }
  }).catch(($, e, next) => next(e))

  on('classic.PermissionRequest', async ($, e, next) => {
    const loop = e.agent_id ?? MAIN
    const asked = [...calls].find(c => c.phase === 'pending' && c.tool === e.tool_name && c.loop === loop)
    if (asked) asked.phase = 'asking'
    await refreshState($)
    return next(e)
  }).catch(($, e, next) => next(e))

  // Runs once the person has approved the call, so "waiting" ends here.
  on('tool.run', async ($, e, next) => {
    const call = [...calls].find(c => c.id === e.tool_use_id)
    // A question to the person is still open while its tool runs.
    if (call && !ASKS_PERSON.has(call.tool)) call.phase = 'running'
    await refreshState($)
    return next(e)
  }).catch(($, e, next) => next(e))

  on('turn.complete', async ($, e, next) => {
    const loop = e.agentId ?? MAIN
    runningLoops.delete(loop)
    for (const call of calls) if (call.loop === loop) calls.delete(call)
    await refreshState($)
    return next(e)
  })

  on('session.end', async ($, e, next) => {
    beat.closed = true
    await writeBeat($)
    return next(e)
  })
}
