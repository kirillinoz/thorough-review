// `orca plugin test .` runs this in Node with the same runtime and checks Orca uses.
import { assert, mockHost, mount, test } from 'orca/testing'
import * as panel from './panel'

const focused = { workspaceId: 'ws-1', branch: 'feat/cart', displayName: 'Cart totals', terminals: [] }

test('shows the workspace and starts a review of the typed PR', async () => {
  const asked: unknown[] = []
  const host = mockHost({
    results: { 'workspace.readContext': focused },
    requests: {
      'review.start': (input) => {
        asked.push(input)
        return {
          ok: true,
          message: 'Review of PR 812 is starting in Cart totals (claude-opus-5-6, xhigh).',
          workspace: 'Cart totals',
          target: '812'
        }
      }
    }
  })
  const view = await mount(panel, { host })
  assert.deepEqual(view.find({ type: 'KeyValue' })?.props.items, [
    { label: 'Workspace', value: 'Cart totals' },
    { label: 'Branch', value: 'feat/cart', code: true },
    { label: 'Main reviewer', value: 'claude-opus-5-6 · xhigh' }
  ])

  await view.type({ label: 'PR number or URL' }, '812')
  await view.press({ text: 'Review PR' })
  assert.deepEqual(asked, [{ target: '812' }])
  assert.ok(view.find({ text: /Review of PR 812 is starting/ }))
  assert.equal(view.valueOf({ label: 'PR number or URL' }), '')
  assert.deepEqual(view.errors, [])
  assert.deepEqual(view.refusals, [])
  await view.unmount()
})

test('shows why a review did not start and keeps what was typed', async () => {
  const host = mockHost({
    results: { 'workspace.readContext': focused },
    requests: {
      'review.start': { ok: false, message: 'Enter a PR number or a pull request URL, or leave it empty.' }
    }
  })
  const view = await mount(panel, { host })
  await view.type({ label: 'PR number or URL' }, 'abc', { submit: true })
  assert.ok(view.find({ text: /Enter a PR number/ }))
  assert.equal(view.valueOf({ label: 'PR number or URL' }), 'abc')
  await view.unmount()
})

test('asks for a workspace when none is focused', async () => {
  const host = mockHost({ results: { 'workspace.readContext': null } })
  const view = await mount(panel, { host })
  assert.ok(view.find({ text: /Open a workspace of the repository/ }))
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('opens the review in the app and says why when it cannot', async () => {
  let answer = { ok: true, message: 'Opening Cart totals in Reven.' }
  const host = mockHost({
    results: { 'workspace.readContext': focused },
    requests: { 'reviewer.open': () => answer }
  })
  const view = await mount(panel, { host })
  await view.press({ text: 'Open in Reven' })
  assert.equal(view.find({ type: 'Callout' }), null)
  answer = { ok: false, message: 'Open a workspace first.' }
  await view.press({ text: 'Open in Reven' })
  assert.equal(view.find({ type: 'Callout' })?.props.title, 'Not opened')
  await view.unmount()
})
