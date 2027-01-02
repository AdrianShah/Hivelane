# Hivelane dashboard

The spectator dashboard: live agent lanes, conflict alerts and analytics for a
room, at `/r/<ROOM>`, plus the landing page. Built with React, TypeScript, Vite
and Tailwind CSS.

## Run it

You need Node.js 22.12+ (or 20.19+ on the 20.x line) and a relay to connect
to. The [project README](../README.md#development) shows how to start one
locally.

```bash
npm ci
npm run dev        # http://localhost:5173
```

## Check your changes

```bash
npm run lint
npm run build            # type-checks, then builds into dist/
npm run test:unit
npm run test:e2e-crypto  # decoding in end-to-end encrypted rooms
```

## Configuration

| Build-time variable | Default | Purpose |
|---------------------|---------|---------|
| `VITE_WS_URL` | unset | Relay to use when the dashboard is hosted apart from it, such as `wss://relay.example.com/ws`. |
| `HIVELANE_BASE` | `/` | Path the dashboard is served under. The GitHub Pages build sets it. |

A relay given in the URL (`?relay=wss://...`) takes priority over
`VITE_WS_URL`. With neither, the dev server uses `ws://localhost:8000/ws`, and
a build served by a relay uses that relay. `src/relayUrl.ts` has the full
rules.

## Where things are

| Path | What |
|------|------|
| `src/main.tsx` | Routes, and which pages are downloaded only when opened |
| `src/App.tsx`, `src/v3/` | The room dashboard |
| `src/dashboard/` | Dashboard state and logic |
| `src/dashboard/relayConnection.ts` | The live connection to the relay: joining, reconnecting, reading frames |
| `src/site/` | Site pages, such as the security and legal pages |
| `src/types.ts` | The dashboard's copy of the wire models; see [Changing the wire protocol](../CONTRIBUTING.md#changing-the-wire-protocol) |
| `tests/` | Unit and encryption tests |
