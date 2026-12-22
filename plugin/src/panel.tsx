// The Thorough Review sidebar panel: pick what to review, press Review PR.
import {
  atom,
  Button,
  Callout,
  host,
  Input,
  KeyValue,
  on,
  plugin,
  read,
  set,
  settings,
  Stack,
  Text,
  type PanelContext
} from 'orca'
import type { ReviewStart } from './protocol'

type Workspace = { name: string; branch: string } | null

const workspace = atom<Workspace>(null)
/** Kept while the panel is closed, so a half-typed PR number is still there. */
const target = atom('target', '', { persist: 'workspace' })
const busy = atom(false)
const result = atom<ReviewStart | null>(null)
/** Why the app did not open. */
const problem = atom('')
const reviewer = atom('claude-opus-5-5 · xhigh')

async function loadReviewer(): Promise<void> {
  const [model, effort] = await Promise.all([settings.get('model'), settings.get('effort')])
  set(reviewer, `${model ?? 'claude-opus-5-5'} · ${effort ?? 'xhigh'}`)
}

async function start(): Promise<void> {
  if (read(busy)) return
  set(busy, true)
  set(result, null)
  try {
    const answer = await plugin.request('review.start', { target: read(target) })
    set(result, answer)
    if (answer.ok) set(target, '')
  } catch (error) {
    set(result, { ok: false, message: error instanceof Error ? error.message : String(error) })
  } finally {
    set(busy, false)
  }
}

async function openReven(): Promise<void> {
  try {
    const answer = await plugin.request('reviewer.open', {})
    set(problem, answer.ok ? '' : answer.message)
  } catch (error) {
    set(problem, error instanceof Error ? error.message : String(error))
  }
}

export function setup(ctx: PanelContext): void {
  ctx.subscriptions.push(
    // Fires once with the current workspace, then whenever focus moves.
    on('workspace.changed', ({ context }) => {
      set(workspace, context ? { name: context.displayName, branch: context.branch } : null)
    }),
    settings.onDidChange(() => void loadReviewer())
  )
  void loadReviewer()
  void host.call('workspace.readContext').then((context) => {
    set(workspace, context ? { name: context.displayName, branch: context.branch } : null)
  })
}

export default function Panel() {
  const here = read(workspace)
  const outcome = read(result)
  return (
    <Stack gap="md">
      <Text muted size="sm">
        Claude and Codex each look for bugs on their own. The main agent merges what they found,
        reproduces every finding on this machine and drafts PR comments. Nothing is posted.
      </Text>
      {here ? (
        <KeyValue
          items={[
            { label: 'Workspace', value: here.name },
            { label: 'Branch', value: here.branch, code: true },
            { label: 'Main reviewer', value: read(reviewer) }
          ]}
        />
      ) : (
        <Callout tone="warning" title="No workspace open">
          Open a workspace of the repository whose PR you want reviewed.
        </Callout>
      )}
      <Input
        label="PR number or URL"
        placeholder="Empty: the change checked out here"
        value={read(target)}
        disabled={!here || read(busy)}
        onChange={(value) => set(target, value)}
        onSubmit={start}
      />
      <Button icon="bug" disabled={!here || read(busy)} onPress={start}>
        {read(busy) ? 'Starting…' : 'Review PR'}
      </Button>
      <Button icon="open-external" variant="outline" disabled={!here} onPress={openReven}>
        Open in Reven
      </Button>
      {read(problem) ? (
        <Callout tone="danger" title="Not opened">
          {read(problem)}
        </Callout>
      ) : null}
      {outcome ? (
        <Callout
          tone={outcome.ok ? 'success' : 'danger'}
          title={outcome.ok ? 'Review started' : 'Not started'}
        >
          {outcome.message}
        </Callout>
      ) : null}
      <Text muted size="xs">
        A PR that is checked out elsewhere continues in its own workspace; one that is checked
        out nowhere gets a new workspace from the PR head. The Reven app shows the review as a
        map, in steps, and next to the diff.
      </Text>
    </Stack>
  )
}
