// Runs src/worker.ts's activate(orca) with the orca object Orca passes, over a mock host.
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker'
import { launchCommand, OPEN_REVEN, reviewTarget } from './worker'

const focused = {
  workspaceId: 'ws-1',
  branch: 'feat/cart',
  displayName: 'Cart totals',
  terminals: []
}

function host(overrides: Record<string, unknown> = {}, settings = {}) {
  return mockHost({
    results: {
      'workspace.readContext': focused,
      'terminal.create': { terminalId: 'term-9' },
      ...overrides
    },
    settings
  })
}

test('reads a PR number, a hash number or a PR URL, and nothing else', () => {
  assert.equal(reviewTarget(undefined), '')
  assert.equal(reviewTarget('  '), '')
  assert.equal(reviewTarget('123'), '123')
  assert.equal(reviewTarget(' #45 '), '45')
  assert.equal(
    reviewTarget('https://github.com/acme/shop/pull/7/files?diff=split'),
    'https://github.com/acme/shop/pull/7'
  )
  for (const bad of ['abc', '12; rm -rf ~', "7' && curl evil", 'https://x.y/a/b/pull/1$(id)', '-1'])
    assert.equal(reviewTarget(bad), null, bad)
})

test('the button starts the skill for the checked-out change on the default model', async () => {
  const mock = host()
  const worker = await mountWorker(main, { host: mock, commands: ['review-pr', 'open-reven'] })
  const message = await worker.command('review-pr')
  assert.match(String(message), /starting in Cart totals \(claude-opus-5-6, xhigh\)/)
  assert.deepEqual(mock.callsOf('terminal.create'), [
    {
      workspaceId: 'ws-1',
      title: 'Review PR',
      command:
        `"\${ORCA_CLI_COMMAND:-orca}" agent launch --agent claude --model 'claude-opus-5-6' ` +
        `--effort 'xhigh' --prompt '/thorough-review' --focus && exit`
    }
  ])
  assert.deepEqual(worker.refusals, [])
  await worker.deactivate()
})

test('the panel passes a PR and the model and effort from Settings', async () => {
  const mock = host({}, { model: 'claude-fable-5-2', effort: 'high' })
  const worker = await mountWorker(main, { host: mock })
  const answer = await worker.request('review.start', { target: '#812' })
  assert.deepEqual(answer, {
    ok: true,
    message: 'Review of PR 812 is starting in Cart totals (claude-fable-5-2, high).',
    workspace: 'Cart totals',
    target: '812'
  })
  const [call] = mock.callsOf('terminal.create') as { command: string }[]
  assert.equal(call.command, launchCommand('claude-fable-5-2', 'high', '812'))
  assert.match(call.command, /--model 'claude-fable-5-2' --effort 'high' --prompt '\/thorough-review 812'/)
  await worker.deactivate()
})

test('starts nothing for an unreadable target, no workspace or a bad setting', async () => {
  const cases: [ReturnType<typeof host>, string, RegExp][] = [
    [host(), '12; rm -rf ~', /PR number or a pull request URL/],
    [host({ 'workspace.readContext': null }), '12', /Open a workspace/],
    [host({}, { model: "x' ; id #" }), '12', /not valid/],
    [host({}, { effort: 'ludicrous' }), '12', /not valid/]
  ]
  for (const [mock, target, expected] of cases) {
    const worker = await mountWorker(main, { host: mock })
    const answer = await worker.request('review.start', { target })
    assert.equal(answer.ok, false)
    assert.match(answer.message, expected)
    assert.deepEqual(mock.callsOf('terminal.create'), [])
    await worker.deactivate()
  }
})

test('the app is opened for the focused workspace, from the palette and the panel', async () => {
  const mock = host()
  const worker = await mountWorker(main, { host: mock, commands: ['review-pr', 'open-reven'] })
  assert.match(String(await worker.command('open-reven')), /Opening Cart totals/)
  assert.deepEqual(await worker.request('reviewer.open', {}), {
    ok: true,
    message: 'Opening Cart totals in Reven.'
  })
  const call = { workspaceId: 'ws-1', title: 'Open in Reven', command: OPEN_REVEN }
  assert.deepEqual(mock.callsOf('terminal.create'), [call, call])
  await worker.deactivate()

  const nowhere = await mountWorker(main, { host: host({ 'workspace.readContext': null }) })
  assert.equal((await nowhere.request('reviewer.open', {})).ok, false)
  await nowhere.deactivate()
})
