// `orca plugin check` renders the panel once per scenario, each with the worker on a fresh host.
import { defineCheck } from 'orca/testing'

export default defineCheck({
  workspace: {
    results: {
      'workspace.readContext': {
        workspaceId: 'ws-1',
        branch: 'feat/cart-totals',
        displayName: 'Cart totals',
        terminals: []
      }
    }
  },
  noWorkspace: { results: { 'workspace.readContext': null } }
})
