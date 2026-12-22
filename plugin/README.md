# Thorough Review (Orca plugin)

The button for the `/thorough-review` skill. It adds:

- a **Review PR** item in the status bar and the palette command **Thorough Review: Review PR in
  This Workspace**, which review the change checked out in the focused workspace;
- a **Thorough Review** sidebar panel with a field for a PR number or URL;
- **Open in Reven** in that panel, and the palette command **Thorough Review: Open in Reven**,
  which show the workspace's latest review in the [Reven](https://github.com/kirillinoz/reven)
  desktop app.

The first two start a Claude agent in the focused workspace with the prompt `/thorough-review [PR]`, on
the model and effort set under Settings → Plugins → Thorough Review (default `claude-opus-5-6`,
`xhigh`). Everything else is the skill's work; see the repository README.

The plugin opens a short-lived terminal that runs `orca agent launch`, because the plugin host's
own `agent.launch` cannot choose a model or effort. That is why it asks for `terminal:send`.

## Develop

```sh
orca plugin validate .
orca plugin test .        # src/worker.test.ts, src/panel.test.tsx
orca plugin check .       # renders the panel in each src/panel.check.ts scenario
orca plugin dev watch .   # loads this folder into Orca; needs your approval the first time
```
