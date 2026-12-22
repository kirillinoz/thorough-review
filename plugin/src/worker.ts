// Starts the /thorough-review skill in the focused workspace, from the status bar button, the
// palette command or the panel. All review logic lives in the skill; this only launches it.
//
// Why a terminal runs the orca CLI instead of the host's agent.launch: agent.launch takes no
// model or effort, and the main reviewer must run on the configured model at the configured
// effort. `orca agent launch` takes both and opens the agent the way a new agent tab does.
import type { OrcaWorkerApi } from 'orca/worker'
import type { RevenOpened, ReviewStart } from './protocol'

const DEFAULT_MODEL = 'claude-opus-5-6'
const DEFAULT_EFFORT = 'xhigh'
const EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max']
// Everything interpolated into the shell command is checked against one of these first.
const MODEL = /^[A-Za-z0-9._:/@[\]-]{1,80}$/
const PR_NUMBER = /^#?(\d{1,9})$/
const PR_URL = /^(https:\/\/[A-Za-z0-9.-]+\/[A-Za-z0-9._-]+\/[A-Za-z0-9._-]+\/pull\/\d{1,9})(?:[/?#].*)?$/

/** A PR number or URL as the skill takes it, '' for "this workspace", or null when unreadable. */
export function reviewTarget(raw: string | undefined): string | null {
  const text = (raw ?? '').trim()
  if (text === '') return ''
  const number = PR_NUMBER.exec(text)
  if (number) return number[1]
  const url = PR_URL.exec(text)
  return url ? url[1] : null
}

export function launchCommand(model: string, effort: string, target: string): string {
  const prompt = target === '' ? '/thorough-review' : `/thorough-review ${target}`
  // The helper terminal closes itself once the agent has started, and stays open on an error
  // so the person can read it.
  return (
    `"\${ORCA_CLI_COMMAND:-orca}" agent launch --agent claude --model '${model}' ` +
    `--effort '${effort}' --prompt '${prompt}' --focus && exit`
  )
}

async function start(orca: OrcaWorkerApi, rawTarget: string | undefined): Promise<ReviewStart> {
  const target = reviewTarget(rawTarget)
  if (target === null) {
    return { ok: false, message: 'Enter a PR number or a pull request URL, or leave it empty.' }
  }
  const context = await orca.host.call('workspace.readContext')
  if (!context?.workspaceId) {
    return { ok: false, message: 'Open a workspace of the repository first.' }
  }
  const model = String((await orca.settings.get('model')) ?? DEFAULT_MODEL).trim()
  const effort = String((await orca.settings.get('effort')) ?? DEFAULT_EFFORT).trim()
  if (!MODEL.test(model) || !EFFORTS.includes(effort)) {
    return {
      ok: false,
      message: 'The model or effort in Settings → Plugins → Thorough Review is not valid.'
    }
  }
  await orca.host.call('terminal.create', {
    workspaceId: context.workspaceId,
    title: 'Review PR',
    command: launchCommand(model, effort, target)
  })
  orca.log(`review started in ${context.displayName} (${target || 'current change'}) on ${model}`)
  const what = target === '' ? 'this workspace’s change' : `PR ${target}`
  return {
    ok: true,
    message: `Review of ${what} is starting in ${context.displayName} (${model}, ${effort}).`,
    workspace: context.displayName,
    target: target === '' ? null : target
  }
}

// The helper terminal starts in the workspace, which is what the app is given. `-n` because a
// running app gets no arguments otherwise; the second start hands them over and ends.
export const OPEN_REVEN = 'open -n -a "Reven" --args "$PWD" && exit'

async function openReven(orca: OrcaWorkerApi): Promise<RevenOpened> {
  const context = await orca.host.call('workspace.readContext')
  if (!context?.workspaceId) return { ok: false, message: 'Open a workspace first.' }
  await orca.host.call('terminal.create', {
    workspaceId: context.workspaceId,
    title: 'Open in Reven',
    command: OPEN_REVEN
  })
  return { ok: true, message: `Opening ${context.displayName} in Reven.` }
}

export default function activate(orca: OrcaWorkerApi): void {
  // The status bar button and the palette entry: review what is checked out here.
  orca.commands.register('review-pr', async () => (await start(orca, '')).message)
  orca.commands.register('open-reven', async () => (await openReven(orca)).message)
  orca.panels.handle('reviewer.open', () => openReven(orca))
  orca.panels.handle('review.start', ({ target }) => start(orca, target))
}
