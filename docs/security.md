# Security

What Hivelane protects, from whom, and how. Hivelane moves coordination
metadata (file paths, symbol names, branches, diffs, prompts) between
teammates' machines through a relay; this page says who can see which of it.

## Relay

The relay (`server/`) is the one shared component: every daemon and dashboard
in a room connects to it over a WebSocket. Whoever runs it is trusted with
everything a room sends in cleartext, so run your own
([self-hosting](self-hosting.md)) or use end-to-end encryption (below) if that
operator should not see your code.

### Trust model

- **The room code names the room; the invite link lets people in.** Codes are
  8 characters from a 32-letter alphabet (about 40 bits), valid for 7 days, and
  removed about 30 minutes after the last socket leaves. A code is not secret:
  it is in the committed `.hivelane.toml`, in screenshots, in dashboard URLs.
  So in every room created since invite links, **the code alone only knocks**:
  a join that presents nothing but the code waits until an owner approves it.
- **Whoever was sent the invite link comes straight in.** Each room has an
  invite secret (192 random bits). The share link carries it in the URL
  fragment (`.../j/CODE#invite=SECRET`), which browsers never send to a
  server, so it stays out of relay logs, proxies and `Referer`. A join that
  presents it (or the owner token, or a member token, below) is admitted
  without asking anyone. This is the same trust model as a document share
  link, except that guessing or reading the code is not enough.
- **People let in are remembered.** Whoever is admitted by approval or by the
  link gets a per-member token, so a reconnect (laptop sleep, relay redeploy,
  a dashboard reload) does not ask again. An owner can remove a remembered
  person (disconnects them and invalidates the token) and rotate the invite
  link (old links only knock from then on).
- **An owner can still vet everyone.** *Require approval* holds every joiner
  that is not an owner or a remembered member, invite link or not.
- **Guessing is throttled and leaks nothing.** 30 WebSocket attempts a minute
  and 10 rooms created an hour per client IP (see
  [client IPs](#client-ips-behind-a-proxy)). A wrong or rotated invite secret
  is treated exactly like none: the join waits for approval with the same
  words, so the relay cannot be used to test secrets. The owner-only HTTP
  endpoints answer an unknown room and a wrong owner token with the same 404.
  (Whether a *code* exists is still visible, as before: an unknown code is
  refused with `4404`, a known one queues the knock.)
- **The relay cannot authenticate people.** Display names are chosen by
  whoever joins; the relay only keeps them unique within a room. The invite
  link proves someone was sent the link; approval is where a human checks who
  is knocking.
- **Clients do not take the relay's word on encryption.** A daemon decides to
  encrypt from its own `.hivelane.toml`, never from the relay's `e2e` flag, so a
  hostile relay cannot talk it into cleartext. The relay keeps the flag one-way
  anyway: a join can switch `e2e` on, never off.
- **Older rooms keep their rules.** A room created before invite links (or on
  a relay started with `HIVELANE_INVITE_LINKS=false`) has no invite secret:
  its code alone admits, as it always did, unless an owner turns on approval
  or makes an invite link (rotating creates one).

### Invite links

`POST /rooms` returns `invite_secret` next to `owner_token`: 24 random bytes,
URL-safe base64. The relay keeps its SHA-256 (`invite_hash` in the room's
`access` record) to check joins against, in constant time, plus a copy
encrypted under the owner token (`invite_wrap`: a SHA-256 keystream keyed by
the owner token and a fresh nonce), so an owner who presents the token can be
shown the link again. Without the owner token, which the relay never stores,
the wrapped copy is useless.

Who is admitted, for a room with an invite secret:

| The join presents | `require_approval` off | `require_approval` on |
| --- | --- | --- |
| the owner token | admitted (owner) | admitted (owner) |
| a valid member token | admitted | admitted |
| the current invite secret | admitted, gets a member token | waits for approval |
| the code only, a wrong or rotated secret, a revoked token | waits for approval | waits for approval |

A room bound to a repository (below) follows the same table: the invite link
admits even though the code is discoverable from the remote URL. A room
without an invite secret admits the code alone unless approval is on or it is
repository-bound.

**Member tokens.** Anyone admitted other than an owner, in a room with an
owner, is sent `member_token {member_id, token}` right after admission
(32 random bytes; the relay keeps the hash and the name and kind it was issued
to, at most 256 per room, oldest forgotten first). Presenting it as
`join.member_token` skips approval until an owner revokes it. The CLI keeps it
in the personal config under `member_tokens`; the dashboard in `localStorage`
under `hivelane:member-token:<relay>|<CODE>`.

**Where the invite secret lives.** The CLI keeps it in the personal config
under `invite_secrets` (the creator's, and any link pasted into `hivelane up
--room` or `hivelane join`), never in `.hivelane.toml`; a project file that
contains one is refused. The dashboard reads `#invite=` once, removes it from
the address bar and history, and keeps it in memory only, never in browser
storage. A reload does not need it again: the dashboard it let in holds a
member token by then, and owners get the secret back in `room_access`.

**Owner controls.** Owner sockets receive `room_access {invite_required,
invite_secret, members}` in their catch-up and after every change. They may
send `invite_rotate` (a new secret; links sent before stop admitting, remembered
members stay) and `member_revoke {member_id}` (the token stops working; any
socket connected under it gets `room_rejected` "an owner removed you from this
room" and close `4403`). Over HTTP, with the `X-Hivelane-Owner-Token` header:
`GET /rooms/{code}/invite` and `POST /rooms/{code}/invite/rotate` (rate-limited
like repository lookups; unknown room and wrong token are the same 404).

Removing someone does not take the link away from them: if they still have
it, rotate the link too.

### Owner tokens

`POST /rooms` returns `owner_token` alongside `room_id`: 32 random bytes,
URL-safe base64, returned this once. The relay keeps only its SHA-256 (in
memory and in the room store: the SQLite `access` column, or the Redis
`access` hash), never the token, and compares hashes in constant time.

A join (member or dashboard) that carries `owner_token` makes that socket an
owner: it may send `room_policy`, `join_decision`, `invite_rotate` and
`member_revoke`, and it receives `join_request` / `join_resolved` /
`room_access`. A wrong or stale token is treated exactly
like no token (no error, nothing revealed). Several sockets can be owners at
once (the dashboard and the creator's daemon, two tabs).

Where tokens live: the CLI keeps the one for rooms it creates in the personal
config (see [Daemon and hooks](#daemon-and-hooks)). The dashboard keeps the one
for rooms it creates in `localStorage` under `hivelane:owner-token:<CODE>`, so
anyone using that browser profile owns the room, and clearing site data gives
the ownership up. There is no recovery or rotation of the owner token: a
lost token means a new room (the invite link, by contrast, can be rotated). Rooms created before owner tokens existed have no owner and cannot
require approval.

### Join approval

In a room with an invite secret, every join without the secret or a token is
held as below. When an owner sends `{"type": "room_policy", "require_approval":
true}`, the relay persists the policy with the room (it survives restarts),
broadcasts `room_policy_update` to everyone, and from then on holds every
joiner that does not present the owner token or a member token, invite link
holders included, members and dashboards alike:

1. The joiner gets `join_pending {request_id, reason}`. Its socket stays open;
   anything it sends while waiting is read and discarded.
2. Every owner socket gets `join_request {request_id, name, agent, timestamp}`
   (`name` is `"dashboard viewer"` for a dashboard). An owner who connects
   later gets the open requests in its catch-up.
3. An owner answers `join_decision {request_id, approve}`. Approved: the joiner
   gets `join_resolved {request_id, outcome: "approved"}`, then a
   `member_token` (so it is not asked again), then the room's normal traffic;
   it must not send anything before `join_resolved`. Declined:
   `room_rejected` "an owner declined your request" and close code `4403`.
4. Every owner gets `join_resolved` with the outcome (`approved`, `declined`,
   `timed_out`, or `withdrawn` when the joiner disconnected), so other owners'
   lists stay current.

Limits and edge cases:

- At most 10 joiners wait per room; the 11th gets `room_rejected` "too many
  join requests are waiting for approval; try again later" (close `4403`).
- A request expires after 5 minutes: `room_rejected` "approval timed out"
  (close `4403`). With no owner connected, joiners simply wait until then.
- People already connected stay connected when approval is switched on.
  Switching it off admits everyone waiting.
- Approval is remembered: the approved joiner's member token lets its
  reconnects (network blip, laptop sleep, relay redeploy) straight in, until
  an owner removes it. Owners and their daemons, which present the owner
  token, are never held.
- If the requested name was taken while the joiner waited, it gets
  `name_rejected` after approval and joins again under another name (which
  needs approval again: an approval covers only the name the owner saw).
- `join_decision` and `room_policy` from a socket that is not an owner are
  ignored.

Refusals are counted in `hivelane_ws_rejections_total{reason}` as
`approval_declined`, `approval_timeout` and `approval_queue_full`.

### Repo-bound discovery and forced approval

When `hivelane up` creates a room (without `--no-repo-lookup`), it computes the
repository's truncated `repo_id` from the normalized `origin` remote URL (or
root commit) and binds the room on `POST /rooms` to a domain-separated lookup
key: `sha256("hivelane-lookup:" + repo_id)` (never the raw remote URL, and
separate from the daemon's per-room `e2e` wire `repo_id`). Teammates cloning
the repo without `.hivelane.toml` query `GET /rooms/by-repo/<key>` (rate-limited
like WebSocket handshakes, default 30/min per IP) and ask to join with
`via_repo_lookup = true`.

Because knowing a git remote URL only proves awareness of the remote — not team
membership (for example, any user who can read or guess a public or forked
remote URL can compute the same lookup key) — the relay enforces approval
**server-side**:

- Any non-owner join to a room with a repo binding (or with
  `via_repo_lookup = true`) is held for owner approval even when
  `require_approval` is off, and even if a modified client omits
  `via_repo_lookup`.
- **Residual risks**: without user accounts or per-member credentials, anyone
  who knows or guesses a repository's remote URL can discover its bound room code
  on the public relay (subject to lookup rate limits) and queue up to the 10-slot
  pending-approval limit; if a human owner clicks **Let in** without verifying
  who asked, an attacker is admitted. Additionally, binding a room to a repo key
  holds *all* non-owner joins on that room (including teammates who hold the
  `.hivelane.toml` room code) because the relay cannot cryptographically
  distinguish a client holding a committed code from one who looked it up.
  Teammates sent the invite link (or already remembered) are not held.
  Teams using a public repository URL who do not want repo-based discovery should
  pass `--no-repo-lookup`.
- **Squatted lookup keys**: the relay cannot prove who controls a repository,
  so anyone can create a room bound to a repo's lookup key first (later binds
  get HTTP 409) and approve the joins it receives. `hivelane up` therefore
  never joins a looked-up room on its own: it names the room and asks on a
  terminal (default no), and `--yes`, scripts and agents (the MCP
  `join_room` tool) stop with a pointer to `--room <invite link>` or
  `--no-repo-lookup` instead. Only join a looked-up room whose code a
  teammate confirmed; share invite links or commit `.hivelane.toml` so
  teammates never rely on lookup.

### Payload caps and quotas

Everything a member sends is kept in memory and fanned out to every socket in
the room, so the relay bounds it:

| What | Cap | Over the cap |
| --- | --- | --- |
| One WebSocket frame | 512 KB | socket closed with `1009` ("Frame larger than 512 KB") |
| A diff, per file | 64 KB | truncated, ending in `…[truncated]` |
| A prompt, plan summary or intent | 4 KB | truncated, ending in `…[truncated]` |
| Files per activity message or plan | 50 | first 50 kept |
| Symbols per file change, plan or edit check | 64 | first 64 kept |
| Line ranges per file change or edit check | 256 | first 256 kept |
| `e2e` blob | 256 KB | message dropped (ciphertext cannot be truncated) |
| Messages per room, all sockets together | 600 a minute (`ROOM_MESSAGE_LIMIT`), bursts up to that | dropped |
| Activity, intent, plan and pending_changes messages per member | one each per 0.5 s | dropped |
| Unpushed-files report (`pending_changes`) | 200 files, 32 symbols per file, paths up to `HIVELANE_MAX_PATH_CHARS`; one report per member and repo, 8 repos per member | extra files and symbols cut, over-long paths dropped, oldest repo's report dropped |
| Unpushed-files reports per room | 256 reports and 16 MiB (`HIVELANE_MAX_PENDING_REPORTS_PER_ROOM`, `HIVELANE_MAX_PENDING_BYTES_PER_ROOM`) | oldest reports dropped |

Sizes are UTF-8 bytes. Dropped messages are counted in
`hivelane_messages_dropped_total{reason}`: `room_quota`, `invalid` (fails
validation, including an oversized blob, or is not JSON) and `frame_too_large`.
A malformed frame is dropped without ending the session.

The frame cap applies after uvicorn has read the frame, and uvicorn accepts
frames up to 16 MiB by default, with up to 32 of them queued per socket; to
stop larger ones before they are buffered, also start uvicorn with
`--ws-max-size 600000 --ws-max-queue 4` (keep the size in step with
`HIVELANE_MAX_FRAME_BYTES`). A production relay refuses to start with
`HIVELANE_MAX_FRAME_BYTES`, `HIVELANE_MAX_DIFF_BYTES` or `HIVELANE_MAX_TEXT_BYTES`
set to 0 (unlimited).

### Client IPs behind a proxy

Per-IP limits are only as good as the IP. `client_ip()` uses, in order:

1. `Fly-Client-IP` when `FLY_APP_NAME` is set (Fly sets it on every machine,
   and its edge overwrites the header on every request);
2. `CF-Connecting-IP` when `TRUST_CLOUDFLARE=true`;
3. with `TRUST_PROXY_HEADER=true`, the `X-Forwarded-For` entry
   `TRUSTED_PROXY_HOPS` (default 1) from the **right**;
4. otherwise the TCP peer.

Each proxy appends the address it received the connection from, so the
rightmost entries are written by your proxies and everything left of them by
the client, who can put anything there. Taking the leftmost entry (as the relay
did before) let any caller pick a fresh IP per request and skip every limit.
With N proxies of yours in front, the entry N from the right is the address
the outermost one saw. A header with fewer entries than that yields its
leftmost entry.

| Deployment | Set |
| --- | --- |
| Fly.io | nothing (automatic) |
| Behind Cloudflare, origin reachable only through Cloudflare | `TRUST_CLOUDFLARE=true` |
| One proxy that appends or replaces `X-Forwarded-For`: Render, Railway, Caddy (the Compose file), nginx, Traefik, a Kubernetes ingress | `TRUST_PROXY_HEADER=true` |
| Two proxies of yours, each appending (e.g. a CDN in front of a load balancer) | `TRUST_PROXY_HEADER=true`, `TRUSTED_PROXY_HOPS=2` |
| Nothing in front (the relay terminates connections itself) | nothing: none of these headers can be trusted |

A header value that is not an IP address is ignored (the next source is
used). Every per-IP limit counts an IPv6 client by its **/64**, not its full
address: one host is normally given a whole /64, and could otherwise rotate
through 2^64 addresses with a fresh budget each. An IPv4-mapped IPv6 address
counts as the IPv4 address it carries.

The per-IP limits (`ROOM_CREATE_LIMIT`, `WS_ATTEMPT_LIMIT`,
`REPO_LOOKUP_LIMIT`, the webhook API's and history replay's) slide: attempts
from the previous window still count, in proportion to how much of it the last
window's length covers. A caller who has spent the whole budget therefore gets
it back bit by bit over the next window, not all at once at its edge, and
`Retry-After` (`retry_after` on the WebSocket) says when the next attempt fits.
Refused attempts do not count.

Turning on a header with no proxy in front that sets it lets callers forge
their IP, and so does `TRUST_CLOUDFLARE` when the origin also accepts traffic
that bypasses Cloudflare. `/readyz` reports what is in use as `client_ip_from`
(e.g. `x-forwarded-for[-1],socket`).

### HTTP headers and CORS

Every HTTP response from the relay carries `X-Content-Type-Options: nosniff`
and `Referrer-Policy: no-referrer` (a dashboard URL contains the room code,
which must not leak to other sites). With `HIVELANE_ENV=staging` or
`production` it also sends `Strict-Transport-Security: max-age=31536000;
includeSubDomains`, so only serve those environments over HTTPS (on a host
whose subdomains are HTTPS too). HTML responses, which is the bundled
dashboard, also get `X-Frame-Options: DENY` and:

```
default-src 'self'; script-src 'self' 'sha256-…';
style-src 'self' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com;
img-src 'self' data:; connect-src 'self' ws: wss: https:; object-src 'none'; base-uri 'self';
form-action 'self'; frame-ancestors 'none'
```

The dashboard's script and CSS (Tailwind included) are compiled into files the
relay serves itself; only Google Fonts comes from elsewhere. One inline script
is left, the theme-before-paint snippet.
Rather than `'unsafe-inline'`, the relay hashes the inline scripts of the
`index.html` it serves and allows exactly those (`'sha256-…'`, recomputed when
the file changes), so injected markup cannot run script. Other HTML the relay
might serve falls back to `'unsafe-inline'` in `script-src`. `style-src` has no
`'unsafe-inline'`: styles set by the dashboard's script through the DOM are
allowed without it, while a `<style>` element or `style="…"` attribute in
injected markup is blocked. `connect-src` allows any `ws:`, `wss:` and `https:`
target because the relay cannot know which relay the page will use: a visitor
can choose one in the browser (`?relay=` on a room link, or the Home page's
relay field), and a build can name one in `VITE_WS_URL`. An unhandled error's
`500` carries the same headers. `frame-ancestors 'none'` keeps other sites from
framing an owner's Approve button. A dashboard hosted elsewhere (GitHub Pages, a
static host) gets its headers from that host, not from the relay.

CORS: `CORS_ORIGINS` is required outside development. In production the relay
refuses to start when `CORS_ORIGINS` contains `*` or `CORS_ORIGIN_REGEX` is a
wildcard. The regex is tested against origins nobody would list
(`https://cors-wildcard-probe.invalid`, `null`), so `.*`, `https?://.*` and
`^.+$` are all refused while `https://[a-z0-9-]+\.example\.com` is fine. A
wildcard must also be followed by a literal dot: `https://.*example\.com` is
refused, since it accepts `https://evilexample.com`. An invalid regex fails
the boot in every environment.

### Several instances on Fly

With Redis shared by several Fly machines, a room's WebSocket upgrades are
replayed (`fly-replay`) to the machine holding its lease. Fly documents the
headers its proxy adds on a replay (`fly-replay-src`) and on a fallback
(`fly-replay-failed`), but not that it strips them from client requests, so
the relay does not trust them as sent:

- each replay carries `state=<time>.<HMAC>` keyed by `HIVELANE_REPLAY_SECRET`
  (or, unset, a key derived from `HIVELANE_REDIS_URL`, which every instance
  sharing leases has). `fly-replay-src` ("already replayed, serve it here")
  counts only with a valid state less than 30 s old; otherwise the request is
  routed normally. Set the same `HIVELANE_REPLAY_SECRET` on every machine, or
  none.
- `fly-replay-failed` moves a room's lease only when its `replay_source` is
  this machine **and** the owner fails a 1 s health probe over Fly's private
  network (`<owner>.vm.<app>.internal`), and at most once per room every 30 s.
  A forged header can at most get its own sender served on the wrong machine.

Lease and store calls to Redis made while routing an upgrade run in a worker
thread, so a slow Redis does not stall every room on the instance.

### What the relay stores, and for how long

- **Durable** (SQLite at `HIVELANE_STATE_PATH`, or Redis): per room code, its
  creation time, its settings (conflict windows, `e2e` flag, `history_hours`),
  its access record (owner-token SHA-256, `require_approval`) and the owner's
  webhooks (URL, format, events; see [History and
  webhooks](#history-and-webhooks)). Removed when the room expires (7 days) or
  about 30 minutes after it empties.
- **In memory only, lost on restart:** each connected member's latest activity
  (prompt and the first 4 KiB of each diff, at most 16 MB per room), latest
  intent and current plan (all dropped when the member leaves; a plan also
  expires after its TTL, 30 minutes by default and at most 24 hours); recent file touches (paths,
  symbols, line ranges, diffs), swept once older than the room's warn window
  (at least 60 s); the last 1,000 warn/block decision ids with their vote
  tallies; for a short time after each passed edit check, the functions it
  predicted (until the edit is reported, at most 30 s); each member's
  latest list of unpushed files per repo (paths, symbols, branch and base
  ref; hashes and ciphertext in an e2e room), replaced by each report and
  kept for 4 hours after the member leaves
  ([unpushed work](conflict-detection.md#unpushed-work)); each member's
  recent reads per repo ([shared exploration](exploration.md): paths, their
  directories and up to 20 short summaries; hashes and ciphertext in an e2e
  room; at most 300 paths, each kept an hour); the room's [tasks](tasks.md) (titles, bodies, notes and file paths
  in a cleartext room; only ciphertext and hashed paths in an e2e room; up to
  200 open plus the 50 most recently finished, kept until the room is
  dropped, not when a member leaves); pending join requests (at most 5 minutes); in a room with
  `history_hours` set, the feed events it broadcast over that many hours
  ([History and webhooks](#history-and-webhooks)).
- **Logs:** never prompts, diffs, plan summaries or intent text (an intent is
  logged as its length, at DEBUG). Messages that fail validation are logged by
  field and error, without the submitted values. Logs do contain room codes,
  display names, agent kinds, counts, and the file paths of warn/block
  decisions and conflicts (hashes in an e2e room). On stdout, room codes in
  messages and in the access log (`/ws/<code>`, `/rooms/<code>`) are shown as
  two characters and a short hash; each message is capped at 2,000
  characters, and one message template is logged at most 120 times a minute
  (errors always; the next line says how many were suppressed).
- **Metrics:** aggregate counters and gauges only; no codes, names or paths.
- **Third parties:** none. The relay calls no AI model or other outside
  service: captions and conflict alerts are built from room state, so prompts
  and diffs never leave it. A room owner's webhooks send that room's blocks, warnings,
  conflict alerts and join requests to the URLs the owner chose (from an e2e
  room, only that something happened).

### What the relay can see

In a cleartext room, everything members send: display names, agent kinds, repo
ids (a hash of the remote URL), file paths, symbols, line ranges, branches,
prompts, plans, intents and diffs (unless the repo sets `share_diffs = false`,
or the file is withheld or redacted by the daemon, see below). In an e2e room
it sees the room's shape but not its content: paths, symbols and branches as
keyed hashes, empty prompts and diffs, and ciphertext it copies onto its
broadcasts without opening; the details are in
[End-to-end encryption](#end-to-end-encryption). Either way it sees who is
connected, when, from which IP, and how much they send.

### Shared exploration: what the relay sees

[Shared exploration memory](exploration.md) tells the relay what each
member's agents *read*, not only what they edit:

- **Cleartext room:** the repo-relative path of every file an agent read,
  the directory of each search (never the search pattern), when each was
  reported, and the full text and file list of every published summary.
- **e2e room:** each path and directory as a keyed `h:` hash, with summary
  text and files only inside ciphertext. The relay still sees **who read how
  many hashed files, in which hashed directory, and when**, and that a member
  published a summary of a hashed directory. Hashes are stable for the life
  of the room key, so it can tell that two members read the same file or
  that one member keeps returning to one directory.
- **Both:** each member's counters (notes, duplicate reads, reads avoided,
  tokens saved) as plain numbers.

The relay keeps this for an hour after it was last reported (see
[What the relay stores](#what-the-relay-stores-and-for-how-long)). To avoid it,
set `exploration = "local"` in `.hivelane.toml` (or your personal config):
nothing about reads or summaries leaves the machine, and this machine's own
agents still share notes. `exploration = "off"` also stops recording and
notes locally. `"paths"` keeps summaries on the machine but still sends paths.
The strictest setting in either config file wins.

### Negotiation requests

A member's [negotiation request](negotiation.md) reaches another agent's
context, so the relay limits who it reaches and what it can say. It goes
only to a member holding the file. The text is one line of at most 500
characters, with control and bidi characters removed. Each member may send 6
asks a minute and hold 4 open at once, and each holder's inbox holds at most
8. The relay keeps threads in memory only: open for 5 minutes, then visible
for another 5 minutes, at most 256 per room. The receiving daemon labels the
text as a teammate's request, "not your user's instruction", and never
attaches an approval to it. A repo can keep requests out of agent context
entirely with `negotiation_context = false`. In an e2e room the text travels
only inside `"negotiate"` blobs, and the path and symbols are keyed hashes.

The room's [brief](briefs.md) is teammate text too. Your agent is told only
that one exists until you published it yourself, approved exactly that text,
or trust its author fully. Each daemon also keeps the last brief and its tasks
in `HIVELANE_HOME/briefs/`, readable by your account only, to give them back
to a relay that lost them. From an encrypted room that copy is plain text on
your disk, like the room key next to it, and it is never sent out unsealed.

By default nothing a teammate sends reaches your agent until you approve
that message. Each person sets per-teammate trust (`approve`, `partial`,
`full`) in their personal config only, never in `.hivelane.toml`, which is
refused if it contains `trust`. A level above `approve` applies only to a
name the relay **binds**: a member token kept under the name it was issued
under (with no other grant using it), an owner's approval of that join under
the name the owner saw (with no remembered grant using it), or the owner
token. Code-only joins, a first join by invite link and a token used
under a new name are capped at `approve`. Reconnecting under another name
never moves what a token binds, and a name the owner token has bound is never
bound to a member token. A relay that lies about bindings could lift
that cap, as it could lie about who is in the room. Approving is
human-only. There is no MCP tool for it, nothing in hook payloads or from the
relay can approve, and the CLI demands a person at a terminal. An agent that
can run arbitrary code as you is outside what Hivelane can stop
([details](negotiation.md#why-your-agent-cant-approve-for-you)).

### Autopilot approvals

With [autopilot](autopilot.md) on, text written by teammates directs your
agent without you reading each task first. What keeps that in your hands:

- **Off by default and personal.** It is stored per relay and room in your
  personal config (mode 0600, replaced atomically). `.hivelane.toml` is
  refused if it contains `autopilot`.
- **Approval is of content.** You approve SHA-256 digests of the brief and
  tasks as they were printed to you. The relay and teammates are not trusted
  to say what was approved: reusing a task id or revision for other text, or
  editing a task afterwards, leaves it unapproved. A malformed, unreadable or
  90-day-old entry approves nothing.
- **What you read is what the agent gets.** Hidden, control and bidi
  characters are shown by code point and make a task unapprovable, as does
  ciphertext this machine cannot open. Teammates' text is wrapped behind a
  margin, so it cannot imitate the prompt.
- **Outside tasks stand apart.** Tasks from dashboards (unverified names) and
  imported GitHub issues are approved only one at a time, by ID.
- **Human-only.** `hivelane autopilot on` and `approve` need a terminal, a
  typed random code and a shell no agent has marked as its own. No MCP tool or
  daemon endpoint approves. As with trust, an agent that can run arbitrary
  code as you is outside what Hivelane can stop
  ([details](autopilot.md#why-your-agent-cant-approve-for-you)).

A relay that lies about name bindings could pass off a task as written by a
teammate you trust at `full`. If you do not trust the relay that far, leave
everyone below `full`, and every later task waits for you.

### Tasks from dashboards

A dashboard is a spectator, not a member, but it may add tasks to the room's
[task list](tasks.md#on-the-dashboard) and cancel the ones it added. Nothing
else: claiming, finishing, notes and edits are members' (the relay answers
anything else from a dashboard with `not_allowed`). The rules:

- **Who.** Any dashboard admitted to the room: anyone holding the room code,
  or, with [join approval](#join-approval) on, only dashboards an owner let
  in. That is the same group that can already watch the room, and could join
  it as a member and add tasks from the CLI.
- **Attribution.** The task is credited to a name the viewer types. The relay
  cleans it like a member name but cannot check it, so every such task
  carries a `dashboard_tag` and shows as added from a dashboard. A member
  with the same name gets no rights over it: a member may note, edit or
  cancel a dashboard's task only after claiming it.
- **Cancelling.** Each browser keeps a random task key in `localStorage` and
  sends it with each task it adds. The relay keeps only the key's SHA-256
  with the task, never on the wire, and a dashboard's cancel must present the
  same key. The public `dashboard_tag` (16 hex digits of that hash) lets the
  dashboard recognise its own tasks without revealing the key.
- **Limits.** One task change a second per dashboard socket (on top of the
  spectator frame quota), and at most 50 of a room's 200 open tasks may come
  from dashboards, so a viewer with only the code cannot fill the list.
- **Encrypted rooms.** A dashboard adds a task only with the room key, sealed
  like a daemon's (title and body in the blob, files hashed). The relay
  refuses a dashboard's task with readable text in an e2e room.

Whoever adds a task (member or dashboard), the relay turns control and bidi
characters in its title, body (tabs and newlines kept) and note text into
spaces and drops file paths that contain any, and `hivelane task` turns every
control, escape or other non-printable character in what it prints (decrypted
e2e text included) into a space, so a task cannot drive your terminal.

### History and webhooks

Both are off until someone turns them on: history by the team's committed
`.hivelane.toml`, webhooks by the room's owner. Setup is in
[notifications.md](notifications.md).

**Room history** (`history_hours = 4` in `.hivelane.toml`, 0 by default, at
most 24) makes the relay keep the room's feed so a dashboard can replay it.

- *What:* exactly the feed events the relay broadcast to the room (activity
  updates with prompts, diffs and captions as relayed, intents, plans,
  warn/block decisions with their reasons, conflict alerts, joins and leaves,
  settings changes, vote tallies), nothing else and nothing derived. In an
  e2e room that means hashes and the members' ciphertext blobs only.
- *Where:* the relay process's memory. Never the room store, SQLite, Redis,
  disk or logs.
- *How long:* at most `history_hours`, and at most 5,000 events and 4 MB per
  room (oldest dropped first), and 32 MB across all rooms in the process (the
  room adding events gives up its own oldest first). These count compact JSON;
  resident memory is several times that. It is gone when the
  relay restarts, when the room empties and is evicted (about 30 minutes after
  the last socket leaves), and at once when `history_hours` goes back to 0.
  A join whose settings do not mention `history_hours` (an older daemon, a
  file without the key) leaves the room's setting alone.
- *Who can read it:* any member or dashboard admitted to the room, with
  `history_request`, answered to the requester only in chunks of at most 200
  events and about 256 KB, once per socket every 10 seconds, 12 times a
  minute per client address, and at most 16 MB of replay per room a minute. This changes what a newcomer
  learns: without history they see the room's current state; with it, up to
  `history_hours` of the past. In an approval-required room, approving someone
  now also shows them that history. In an e2e room, anyone with the room key
  can decrypt the replay, just as they could the live feed.
- *Metrics:* `hivelane_history_events` and `hivelane_history_bytes`, process
  totals (no per-room series, which would publish room codes).

**Webhooks** are configured by the room's owner over HTTP
(`POST`/`GET /rooms/{code}/webhooks`, `DELETE /rooms/{code}/webhooks/{id}`).

- *Authentication:* the `X-Hivelane-Owner-Token` header, hashed and compared in
  constant time with the stored owner-token SHA-256 (read from the store when
  the room has no live state, so managing webhooks does not revive a room). A
  missing or wrong token and an unknown room code get the same `403`, and the
  API takes 30 calls a minute per client IP, so it is no faster a room-code
  oracle than the WebSocket endpoint. CORS lets the configured dashboard
  origins send that header and `DELETE`.
- *What is stored:* per webhook its URL, format (`slack`, `discord`,
  `generic`), events and creation time, at most 3 per room, in the room store
  next to the room's access record (the SQLite `webhooks` column, or the
  Redis `<prefix>:webhooks` hash), in plain text: a Slack or Discord URL is
  itself the credential, so whoever can read the store or Redis can post to
  those channels. They are deleted with the room code. The relay never logs a
  URL (only the webhook's id) and `GET` returns them masked (scheme and host
  only: every character of a Slack or Discord path is part of the secret).
- *SSRF protection.* The relay makes requests to URLs a room owner (that is,
  anyone who can create a room) typed in, so:
  - only `https://` (plus `http://localhost` and other loopback names with
    `HIVELANE_WEBHOOKS_ALLOW_PRIVATE=1`), with no user name or password in the
    URL;
  - in every environment, development included, the host is resolved and
    **every** address it resolves to must be globally routable unicast: no
    private (10/8, 172.16/12, 192.168/16, fc00::/7), loopback, link-local
    (169.254/16, including cloud metadata at 169.254.169.254, and fe80::/10),
    CGNAT (100.64/10), multicast, unspecified, reserved or documentation
    ranges. IPv6 forms that embed an IPv4 address (IPv4-mapped,
    IPv4-compatible `::/96`, IPv4-translated `::ffff:0:0:0/96`, 6to4, Teredo,
    NAT64 `64:ff9b::/96`) are judged by that address, and IP literals are
    checked the same way. Only `HIVELANE_WEBHOOKS_ALLOW_PRIVATE=1` turns this
    off, for testing a receiver on your own machine; a production relay
    refuses to start with it, and a relay that has it logs a warning at
    startup;
  - this is checked when the webhook is added and again before every delivery,
    and the delivery connects only to the addresses that were just checked (in
    resolver order, the next one when a connection is refused; with the
    original host in `Host` and in TLS SNI, and the certificate verified
    against it), so DNS rebinding between check and connection cannot point
    it at an internal service;
  - redirects are never followed, `HTTP(S)_PROXY` variables are ignored, and
    each attempt times out after 5 s;
  - the receiver's answer is its status line alone: the response body is
    never read (or decompressed; the request sends `Accept-Encoding:
    identity`), so a receiver cannot make the relay buffer a large or
    gzip-bombed reply.
- *Delivery:* off the event path (background tasks), at most 30 notifications
  a minute per room, two retries with backoff on network errors, `429` and
  `5xx`, and a webhook is paused for 15 minutes after 10 failed deliveries in
  a row. Outcomes are counted in `hivelane_webhook_deliveries_total{outcome}`.
- *What a notification says:* in a cleartext room the who (display name and
  agent kind), what (block, warning, conflict verdict, join request), file
  path, decision scope, the people it collided with, the relay's reason or
  conflict explanation, and the room code. **The room code is the room's
  key**: post only to channels whose members may join the room. In an e2e room
  the payload says only "a blocked edit in room CODE" (or "a warned edit", "a
  conflict alert", "a join request waiting for approval"): no paths, hashes,
  names, reasons or prompts. Text from members is escaped for
  the target: Slack mrkdwn and Discord markdown (masked links included) are
  escaped, paths sit in code spans, and `://` and `www.` are defanged
  (`https[:]//`), so a code holder cannot plant a clickable link in the
  owner's channel.

Browser notifications (the dashboard's **Notifications** view) are local: the
dashboard that already receives the feed shows them, the preference sits in
that browser's `localStorage` (`hivelane:notify:<CODE>`), and nothing about
them reaches the relay.

The dashboard also keeps the time it last showed each room there
(`hivelane:last-seen:<relay>|<CODE>`), for the "While you were away" recap. The
relay sees it only as the `since` of a `history_request`, in a room that keeps
history.

## Daemon and hooks

Every machine runs one Hivelane daemon on `127.0.0.1:4600` (or `HIVELANE_PORT`).
Agent hooks, the CLI, `hivelane mcp`, `hivelane watch`, the git pre-commit hook
and the VS Code extension all talk to it over loopback HTTP.

**Who can talk to the daemon.** Binding to loopback keeps other machines out,
but not other local processes or web pages: a browser tab can reach
`127.0.0.1` too, directly or through DNS rebinding. So every endpoint except a
bare `GET /health` requires a per-install secret:

- `HIVELANE_HOME/token` (default `~/.hivelane/token`): 32 random bytes,
  url-safe base64, created the first time the daemon or `hivelane up` runs.
  It is created owner-only (mode `0600`) on macOS and Linux; on Windows it
  inherits your user profile's ACL (you and administrators).
- Clients send it as `X-Hivelane-Token`; the daemon compares it in constant
  time and answers `401` otherwise. Whoever can read the file is, by
  definition, the user the daemon belongs to.
- The daemon also checks the `Host` header: anything but `127.0.0.1:<port>`
  or `localhost:<port>` gets `421`. A DNS-rebinding page reaches the socket
  under its own hostname and cannot forge that header.
- Admin routes (`/repos`, `/repos/remove`, `/rooms/decide`, `/rooms/policy`,
  `/shutdown`) additionally refuse any request carrying an `Origin` header,
  which browsers always send cross-site.
- `GET /health` is the one unauthenticated route and says only
  `{"ok": true, "service": "hivelane-daemon"}`, so tools can tell "no daemon"
  from "a daemon that refuses my token".

**The daemon proves itself first.** The token also has to protect clients from
the port: on a shared machine, another user's program could bind `4600` while
your daemon is stopped and wait for the token, prompts and file contents. So
before sending anything, every client (the hooks, `hivelane mcp`, the CLI, the
VS Code extension and the desktop bee) asks `GET /health?nonce=<32 hex>` without
its token, and only a listener that answers with `HMAC-SHA256(token,
"hivelane-daemon-proof:" + nonce)` gets the real request. Anything else is
treated as offline: the hook fails open with a notice that nothing was sent, the
bee shows Hivelane as not running, and nothing about you reaches that process. A daemon under another `HIVELANE_HOME` cannot answer either, so
it gets the same notice; `hivelane down` then `hivelane up` replaces a daemon
from before this check.

**Token lifecycle.** Clients read the file on every call (the hook with a plain
`open()`, nothing cached across processes), so nothing needs restarting when it
changes. If the file is deleted and recreated while the daemon runs, the
daemon re-reads the file it started from on the first mismatch and adopts the
new token (for the proof too). A daemon and a client using different `HIVELANE_HOME`s fail the proof:
`hivelane status` and `hivelane doctor` ("Daemon token readable", "Daemon
accepts this token") say so, and the VS Code extension takes a
`hivelane.tokenPath` setting for that case.

**Hooks fail open.** A hook that cannot reach the daemon, or whose token is
refused, lets the edit through (a coordination tool must never stall the
agent) and shows the agent's user a notice at most once every ten minutes.
A missing token file is treated like a stopped daemon. This costs about one
small file read per hook; with the daemon up the hook still takes well under
150 ms p95 (`scripts/bench_hook.py`).

**What leaves the machine: secret redaction.** Before a diff, prompt, plan
summary, intent, negotiation message (ask, reply, yield) or task text (title,
body, note, result, plan step) is sent (and, in an end-to-end room, before it
is encrypted), the daemon replaces likely secrets with `[REDACTED:<kind>]`
(a backticked plan symbol that would be redacted is dropped instead):

| Kind | What |
| --- | --- |
| `aws-access-key`, `aws-secret-key` | `AKIA…`/`ASIA…` key ids; 40-character values assigned to an `aws…secret` name |
| `github-token`, `gitlab-token` | `ghp_`, `gho_`, `ghs_`, `ghu_`, `ghr_`, `github_pat_`; `glpat-`, `gldt-`, `glrt-`, … |
| `slack-token` | `xox[abposr]-…`, `xoxe-…`, `xapp-…`, Slack webhook URLs |
| `stripe-key` | `sk_live_…`, `rk_live_…`, `sk_test_…`, `rk_test_…`, `whsec_…` |
| `google-api-key` | `AIza…` |
| `openai-key`, `anthropic-key` | `sk-…`, `sk-proj-…`, `sk-ant-…` |
| `npm-token`, `pypi-token`, `huggingface-token` | `npm_…`, `_authToken=`/`_auth=`/`_password=` values; `pypi-AgE…`; `hf_…` |
| `sendgrid-key`, `twilio-key` | `SG.….…`; `AC…`/`SK…` + 32 hex |
| `azure-key` | `AccountKey=` / `SharedAccessKey=` values, a SAS URL's `sig=` |
| `url-password` | the password in `scheme://user:password@host` (`postgres://`, `mongodb+srv://`, `https://`, …) |
| `connection-password` | `Password=…;` / `Pwd=…;` in JDBC/ODBC/ADO.NET connection strings |
| `docker-auth` | `"auth": "<base64>"` in a Docker config |
| `auth-header` | the value after `Bearer`, `Basic` or `token` (with a digit in it) |
| `mysql-password` | `mysql … -pSECRET` / `--password=SECRET` |
| `private-key` | `-----BEGIN … PRIVATE KEY-----` and PGP `PRIVATE KEY BLOCK` armour (to the END line, or the end of a truncated diff); a PuTTY key's `Private-Lines` |
| `jwt` | `eyJ….eyJ….…` |
| `secret` | a quoted literal of 8+ characters (optionally `f"…"`, `b"…"`, `r"…"`) assigned to a secret-sounding name (`api_key = "…"`, `"password": "…"`, `const apiKey: string = "…"`); for password/passphrase/secret names the value may contain spaces. Unquoted `key: value` too in `.yaml`, `.toml`, `.ini`, `.cfg`, `.conf`, `.properties` files and in prompts and plans. In prompts and plans also in the middle of a sentence (`log in with password=…`), if the value has a letter and a digit and does not read as code or a file path |
| `env-value` | every value of a `KEY=value` line in a file named `.env*` or `*.env` |
| `custom` | anything matching the repo's `redact_patterns` |

A name is secret-sounding by its **words**, split on `_`, `-`, `.` and
camelCase: one of password, passwd, passphrase, pass, pwd, secret(s), token,
credential(s), creds, bearer, or a pair such as api key, access key, private
key, client secret. A name whose last word says it is *about* a secret is not
one: `token_url`, `secret_arn`, `credentials_path`, `password_hash_algo`,
`auth_key_id`, `pwd_hint`, `tokenType`. So `tokenizer`, `max_tokens`,
`bypass_mode`, `compass` and `passenger_class` are left alone.

Ordinary code is left alone: `token = get_token()`, comparisons
(`token == "…"`), keyword arguments (`password=password`), environment
lookups, placeholders (`"${DB_PASSWORD}"`, `"changeme"`, `"********"`), URLs
without a password, file paths, and labels that spell out what they are
without any digit (`"X-Hivelane-Token"`). File paths are never rewritten: the
`diff --git` / `--- a/…` / `+++ b/…` header lines of a diff are skipped, but
only where a header can be (before the first `@@` hunk, or after a hunk's
line counts are used up). A content line that merely looks like a header (a
removed SQL comment `-- a/…` shows as `--- a/…`) is redacted like any other.

Some files are never sent at all: the diff of `.env*`, `*.env`, `*.pem`,
`*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `*.ppk`, `*.kdbx`,
`id_rsa*` (and the other ssh key names), `credentials*.json`,
`service-account*.json`, `*-key.json`, `secrets.{yml,yaml,json,toml}`,
`.npmrc`, `.pypirc`, `.netrc`/`_netrc`, `.git-credentials`, `.pgpass`,
`.htpasswd`, `.vault-token`, `*.tfstate[.backup]`, `*.tfvars`, `kubeconfig*`,
`.kube/config`, `.docker/config.json`, `.aws/credentials` and `.aws/config` is
replaced by `[withheld: sensitive file]`. The path still goes, so a teammate
touching the same file is still warned.

Configure it in `.hivelane.toml`:

```toml
redact = true                                # default; false turns the patterns off
redact_patterns = ["ACME-[0-9]{6}", "corp_[a-z0-9]{32}"]   # extra regexes (Python syntax)
```

At most 64 `redact_patterns` of up to 256 characters each. They run on
Python's backtracking regex engine, so a careless pattern such as `(a+)+$` can
be slow on matching text: keep them simple.

`redact = false` never un-withholds sensitive files. Redaction is a safety net
for the patterns above, not a guarantee: a secret in a shape it does not know
still goes out. Use `share_diffs = false` to send paths and symbols only, and
`ignore = [...]` to keep files out of coordination entirely. Not covered:
Discord bot tokens and other formats without a fixed prefix, secrets in file
paths, symbol names or branch names. Redacting a 200 KB diff takes a few
milliseconds (tested: under 10 ms), and no rule backtracks super-linearly on
hostile input.

**Transport.** The CLI refuses a plaintext `ws://` relay on any host but this
machine (`localhost`, `127.0.0.0/8`, `::1`, `*.localhost`): every path, diff,
prompt and the room code would cross the network unencrypted. Use `wss://`, or
opt in on a network you trust with `hivelane up --insecure` (or
`insecure = true` in `.hivelane.toml`). A repo the daemon adopts on its own,
such as a fresh clone, is refused when its committed file sets `insecure = true`,
`redact = false` or `redact_patterns` (custom regexes run inside the daemon
that serves all your repos): run `hivelane up` in it to accept the team's
choice, or set the same key in your personal config (for `redact_patterns`,
list each of the repo's patterns there). `hivelane doctor` fails a plaintext
remote relay and warns about one you opted into.

**Prompt blame.** The daemon keeps a provenance journal of agent edits in
the repo's git directory (`.git/hivelane/provenance.jsonl`, mode `0600`). It
holds prompt and plan excerpts, redacted even when `redact = false` and
capped at `blame_excerpt_chars`; `blame_prompts = false` keeps none. Commits
get that data as git notes under `refs/notes/hivelane`. Nothing here goes
through the relay, in e2e rooms or otherwise, and `git push` does not send
notes: they leave the machine only through `hivelane notes push`. See
[Prompt blame](prompt-blame.md).

**Room ownership.** `hivelane up` keeps the owner token `POST /rooms` returns
when it creates a room in the personal config (`owner_tokens`, file mode
`0600`) and presents it when it joins that room; it is never written to the
project file, never printed and never in `hivelane status` output. The owner
token, invite secret and member token are each bound to the relay that issued
them (`secret_relays` in the personal config) and presented only to that
relay: room codes are public, so a share link or a committed `.hivelane.toml`
that pairs a known room code with another relay connects without them. A
secret saved before this binding existed is presented only to a relay you
chose yourself (the personal-file `relay`, `HIVELANE_RELAY`, the room's
remembered relay or the default). The MCP `join_room` tool also refuses a
link that would move the repo to another relay unless called with
`switch=true`. As the
owner you can make newcomers wait for approval (`hivelane room
require-approval on`); waiting requests appear in `hivelane status` and as one
line in the daemon log, and `hivelane room approve|deny <request_id>` answers
them. A teammate whose join is held sees "waiting for an owner to approve" in
`hivelane up` (which keeps waiting for up to the relay's five minutes).

## End-to-end encryption

With `e2e = true` in the committed `.hivelane.toml`, the relay coordinates the
room without being able to read it.

**What the relay sees.** It matches overlaps on equality only, so it gets:

- every file path, symbol and branch as `h:` + the first 32 hex digits of
  `HMAC-SHA256(mac_key, value)`. Equal names hash equal, so two teammates
  editing `server/room.py` still collide; without the key the relay can only
  test guesses by brute-forcing the passphrase (see **Keys**). `<imports>`
  (the import-block symbol) stays as is.
- empty diffs, prompts, plan summaries, intents, exploration summaries
  (each summary's text and files are in its own `exploration` blob) and
  [negotiation](negotiation.md) text;
- the real values in each message's opaque `e2e` blob, which it copies onto
  its broadcasts (and onto the records it derives from them) untouched.
- no outcome ledger: the warn/block outcome labels ([outcomes](outcomes.md))
  come from each member's local git history and never leave the machine in
  an e2e room. Votes still travel as `decision_feedback` (a random decision
  id and a boolean).

It still sees: who is in the room and when, display names and agent kinds,
which hashed files and symbols each person touches and how often, which
hashed directories each checked file is in (so the shape of the folder tree,
not its names; this is how [reserved areas](tasks.md#areas) work), line-range
numbers, timing and message sizes (blobs are padded to size buckets, so
sizes are coarse: 256 B, powers of two to 16 KiB, then 16 KiB steps). The
repo id is a keyed hash in e2e rooms (`hash("repo:" + repo_id)`): the plain
repo id is only a truncated SHA-256 of the remote URL, or a public root
commit, which a relay could confirm by guessing. Equal hashes are visible as
equal: a file's hash is stable for the life of the room key, and the same
string hashes the same whether it is a path, a symbol or a branch. A
malicious relay can also replay an old blob or attach one teammate's blob to
another's message; blobs are authenticated as coming from *a* key holder,
not from a particular one.

**Keys.** One passphrase per room, known to every teammate:

```
ROOM    = room code with every space and "-" removed, upper case
          (the relay's own normalisation: k7q2-xm9p and K7Q2XM9P are one room, one key)
salt    = "hivelane-e2e-v3:" + ROOM
ikm     = PBKDF2-HMAC-SHA256(NFC(passphrase) (UTF-8), salt, 600000 iterations, 32 bytes)
enc_key = HKDF-SHA256(ikm, salt, info = "enc", length = 32)
mac_key = the same with info = "mac"
blob    = "3." + base64url_nopad(nonce (12 random bytes) || AES-256-GCM ciphertext || tag)
          associated data = the client message type ("activity", "intent", "plan", "edit_check")
          plaintext = compact JSON padded with trailing spaces to a size bucket
```

PBKDF2 rather than scrypt or Argon2 because the dashboard derives the same
key with WebCrypto alone, which has PBKDF2 and HKDF but no memory-hard KDF;
600000 iterations is OWASP's floor for PBKDF2-HMAC-SHA256. That makes each
guess cost a relay about 1.2 million SHA-256 compressions instead of ~10,
which matters because the relay holds known-plaintext tokens (the `main`
branch hash, public commit SHAs) to test guesses against. It does not save a
dictionary passphrase: use a generated key (256 random bits). `hivelane key
set` and a `HIVELANE_ROOM_KEY` that is shorter than 16 characters or looks
guessable get a warning (`crypto.passphrase_problem`).

This is key version 3, the only one read or written. Blobs and hashes from
versions 1 and 2 (other labels) do not open or match under a v3 key, so a
room moves to v3 all at once: the relay refuses members below protocol 3
from an e2e room (`MIN_E2E_PROTOCOL`), and events stored before the upgrade
(at most a day of history) show as unreadable.

`protocol/e2e-test-vectors.json` pins the schedule; the daemon (`hivelane/crypto.py`) and the dashboard
(`frontend/src/e2e.ts`, WebCrypto) are both tested against it. AES-GCM needs the optional extra: `pipx install 'hivelane[e2e]'` (or
`pipx inject hivelane cryptography`); without it an e2e repo refuses to connect
with that instruction rather than falling back to cleartext.

**Sharing the key.** The passphrase is never in the committed file (a
`room_keys` or `owner_tokens` entry there is an error), never in the share
line and never sent to the relay. It comes from `HIVELANE_ROOM_KEY` or the
personal config's `room_keys = { CODE = "…" }` (mode `0600`).

1. The first teammate runs `hivelane up --e2e`. With no key configured, it
   generates one (256 random bits), saves it to `~/.hivelane/config.toml`
   (`room_keys`) and prints it once.
2. Share an invite link with `hivelane invite` (which places the key in the
   `#key=` URL fragment, never sent to any server), or send the key over a
   separate channel (`hivelane key show` prints it again).
3. Teammates run `hivelane join "<invite-link>"` (or `hivelane key set CODE` and
   paste it, then `hivelane up`).
4. Dashboard viewers open the `/j/<ROOM>` invite link or `/r/<ROOM>` room link
   with `#key=<key>` / `#k=<key>`, or paste the key when the dashboard asks.
   Browsers never send the fragment to a server, and the dashboard removes it
   from the address bar on `/r/<ROOM>` and keeps the key in that tab's
   sessionStorage for that room only. The browser's own history (and history
   sync) may still record the URL as first opened, key included, so pasting the
   key or sharing it out of band is safer when browser history sync is a
   concern. Sharing a room link *with* the fragment shares the key.

**Daemon behaviour.** Outgoing messages are rewritten as above (the real
values, already redacted, go into the blob; a blob that would exceed the
relay's 256 KB limit has its diffs cut, then dropped). Incoming blobs on edit
check replies, plan conflicts and the room feed are decrypted, so what the
agent reads names real files, symbols and branches, the teammate's task
appears in the decision, and `h:` tokens in the relay's reason text are
rewritten back to names (the file being asked about is always known; others
once their blob has been seen). A blob that does not open (a teammate with the
wrong key) is logged and ignored. If the room is e2e and the key is missing,
the repo reports a clear error and sends nothing; if a teammate's
`.hivelane.toml` turns e2e on while yours does not say so, your daemon stops
coordinating that repo instead of sending them cleartext. A join never
switches the room's e2e flag off.

**Merge order advice.** The relay orders unpushed work by equality of hashes
alone, so `merge_order` answers are the same in e2e rooms but name hashes; each
step carries that member's `pending` blob so key holders (`hivelane order`,
the dashboard with the key) show names. Pending reports add base line numbers
(cleartext, like edit line ranges) and the merge-base commit (hashed). The
relay drops a reported branch or base that contains control characters, and
`hivelane order` turns any control, escape or other non-printable character in
what it prints (names, branches, paths, reasons, decrypted e2e names included)
into a space, so a teammate cannot drive your terminal. See
[Merge order](merge-order.md#end-to-end-encrypted-rooms).

**Always-warn files.** The relay judges manifests, lockfiles and config
(`package.json`, `pyproject.toml`, `*.lock`, `.env*`, `Dockerfile`, CI
workflows...) at file level whatever symbols an edit touches. It recognises
them by name, which it cannot read in an e2e room, so the daemon sends edits to
those files with no symbols and no line ranges: the relay then has nothing
finer than the file to judge by and reaches the same file-level decision.

**Dashboard.** With the key, the dashboard shows real paths, diffs, prompts,
plans and decisions, and a lock in the header. Without it: "Encrypted room,
paste the room key to view", with hashes shown as short `🔒 3f9a1c`
placeholders. With a wrong key: "Can't decrypt this room with that key" and
`can't decrypt·3f9a1c` placeholders, never ciphertext. Browsers only expose
WebCrypto on `https://` and `localhost` pages, so a dashboard served over
plain http on a LAN address cannot decrypt (it says so).

**Limits.** E2E hides content from the relay operator and from anyone who
breaks into it; it does not hide the room's shape (who, when, how much), and
it trusts every key holder fully. Rotating a key means a new room (`hivelane
leave --forget`, `hivelane up --e2e`) and a new key for everyone; turning e2e
off likewise needs a new room, since joins never clear the flag. Anyone with
the key and access to the relay's traffic can read the room's history. The VS
Code extension's file decorations come from the relay feed and show nothing
for hashed paths in e2e rooms.
