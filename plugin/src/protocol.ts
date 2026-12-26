// The panel <-> worker contract, declared once: src/panel.tsx and src/worker.ts both read it.

/** What a Review PR press led to. `message` is written for the person who pressed. */
export type ReviewStart =
  | { ok: true; message: string; workspace: string; target: string | null }
  | { ok: false; message: string }

declare module 'orca' {
  interface PluginRequests {
    /** Starts the review agent in the focused workspace. `target` is a PR number, a PR URL, or
     *  empty for the change checked out there. */
    'review.start': { input: { target?: string }; output: ReviewStart }
  }
}
