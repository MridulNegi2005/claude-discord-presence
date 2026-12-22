import { expect, mock, test } from 'claude-code/testing'

const slashes = (path: string) => path.replace(/\\/g, '/')

async function open($: any, on: any) {
  const files = new Map<string, string>()
  mock.env(on, { CLAUDE_CONFIG_DIR: 'X:\\cfg' })
  mock.clock(on)
  on('session.id', () => ({ value: 's1' }))
  on('session.surfaces', () => ({ value: ['desktop'] }))
  on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
  on('turn.start', (_: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: '' }))
  on('command.register', () => ({ value: { command: 'private' } }))
  on('process.spawn', async function* () {
    return { value: { code: 0 } }
  })
  on('ui.log', () => ({ value: undefined }))
  on('fs.exists', (_: any, e: any) => ({ value: files.has(slashes(e.path)) }))
  on('fs.read', (_: any, e: any) => ({ value: files.get(slashes(e.path)) }))
  on('fs.write', (_: any, e: any) => {
    files.set(slashes(e.path), e.data ?? e.text ?? e.content)
    return { value: undefined }
  })
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  return {
    files,
    state: () => JSON.parse(files.get('X:/cfg/discord-presence/s1.json') ?? '{}').state,
    begin: (agentId?: string) => $.turn.start({ text: '', turnId: agentId ?? 'm', agentId }),
    end: (agentId?: string) =>
      $.turn.complete({ answer: '', turnId: agentId ?? 'm', agentId, reason: 'answer', durationMs: 1 }),
  }
}

test('a background agent keeps the state busy and then lets it go idle', async ($, on) => {
  const chat = await open($, on)
  await chat.begin()
  await chat.begin('a1')
  await chat.end()
  expect(chat.state()).toBe('thinking')
  await chat.end('a1')
  expect(chat.state()).toBe('idle')
})

// Holds each tool call open until the test ends it.
function holdCalls(on: any) {
  const arrived = new Map<string, (finish: () => void) => void>()
  on('tool.call', (_: any, e: any) =>
    new Promise(resolve => arrived.get(e.tool)?.(() => resolve({ result: {} }))))
  return (tool: string) => new Promise<() => void>(resolve => arrived.set(tool, resolve))
}

test('waiting ends when the approved command starts', async ($, on) => {
  const seen: string[] = []
  let state = () => ''
  on('tool.check', () => ({ decision: 'ask' }))
  on('classic.PermissionRequest', () => {
    seen.push(`asked: ${state()}`)
    return { decision: { behavior: 'allow' } }
  })
  on('tool.run', () => {
    seen.push(`runs: ${state()}`)
    return { result: {} }
  })
  const chat = await open($, on)
  state = chat.state
  await chat.begin()
  await $.tool.call({ tool: 'Bash', command: 'ls', tool_use_id: 't1' })
  expect(seen).toEqual(['asked: waiting', 'runs: tools'])
  expect(chat.state()).toBe('thinking')
})

test('a tool of an agent does not hide an open question', async ($, on) => {
  const holding = holdCalls(on)
  const chat = await open($, on)
  await chat.begin()
  const asked = holding('AskUserQuestion')
  const question = $.tool.call({ tool: 'AskUserQuestion', questions: [], tool_use_id: 't1' })
  const answer = await asked
  const read = holding('Read')
  const reading = $.tool.call({ tool: 'Read', file_path: 'x', agentId: 'a1', tool_use_id: 't2' })
  const finish = await read
  expect(chat.state()).toBe('waiting')
  finish()
  await reading
  expect(chat.state()).toBe('waiting')
  answer()
  await question
  expect(chat.state()).toBe('thinking')
})

test('/private hides, shows and toggles the title', async ($, on) => {
  const chat = await open($, on)
  const file = 'X:/cfg/discord-presence/private/s1'
  await $.command.run({ command: 'private', args: 'on' })
  expect(chat.files.get(file)).toBe('on')
  await $.command.run({ command: 'private', args: 'off' })
  expect(chat.files.get(file)).toBe('off')
  await $.command.run({ command: 'private', args: '' })
  expect(chat.files.get(file)).toBe('on')
  const { text } = await $.command.run({ command: 'private', args: 'maybe' })
  expect(text).toMatch(/private on/)
  expect(chat.files.get(file)).toBe('on')
})
