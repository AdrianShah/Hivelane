# Wire protocol

Everything a client and the Hivelane relay say to each other: the room HTTP
API, the WebSocket handshake, every message in both directions, delivery
rules, limits, close codes and how the protocol is versioned. It is written
for anyone building a client in another language, and for reviewing changes
to the protocol.

This page describes protocol version **3**. The contract
itself is code, and wins wherever this page disagrees with it:

- [`hivelane/protocol.py`](../hivelane/protocol.py), the client's models;
- [`server/models.py`](../server/models.py), the relay's copy;
- [`protocol/schema.json`](../protocol/schema.json), a JSON Schema (draft
  2020-12) generated from `hivelane/protocol.py` by `protocol/generate.py`.
  Its `x-client-to-relay` and `x-relay-to-client` maps list every message by
  direction.

`server/tests/test_protocol_contract.py` fails when these disagree. You do not
need any of this to support a new coding agent: agents talk to the local
daemon, not the relay, and [an adapter](adapters.md) is the way to add one.

## Overview

| | |
|---|---|
| Transport | WebSocket, `wss://` in production (`ws://` for a local relay) |
| URL | `<relay>/ws/<ROOM>`, for example `wss://relay.example.com/ws/K7M2PQXR` |
| Frames | UTF-8 text, one JSON object per frame |
| Discriminator | Every message has a string `type` |
| Room code | 8 characters from `ABCDEFGHJKLMNPQRSTUVWXYZ23456789`; matched case-insensitively, spaces and dashes ignored. Older 6-character codes still resolve. |

A connection is one of two roles:

- A **member** joins with a name. Each daemon connection (one agent in one
  repo) is a member. Members send activity, intent, plans and edit checks,
  and receive everything the room broadcasts.
- A **spectator** joins without a name. The dashboard and the editor
  extension are spectators. They receive broadcasts and a catch-up snapshot,
  and may vote on decisions.

Either role becomes a room **owner** by presenting the room's owner token in
its `join`. Owners can approve joiners and change the room's join policy.

## HTTP endpoints

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/rooms` | Create a room. Optional body `{"settings": {"block_window_seconds", "warn_window_seconds", "history_hours"}}` ([RoomSettings](#roomsettings)). Returns `{"room_id", "settings", "owner_token", "invite_secret"}`. Both secrets are returned only here, once; the relay keeps only their hashes (and the invite secret wrapped under the owner token). `invite_secret` is absent on a relay started with `HIVELANE_INVITE_LINKS=false`. `422` for settings out of range, `429` (with `Retry-After`) when this address has created too many rooms, `503` when the relay is full. |
| `GET` | `/rooms/{code}/invite` | Owner only (`X-Hivelane-Owner-Token` header): `{"room_id", "invite_required", "invite_secret"}`, the current invite secret (`null` for a room without one). An unknown room and a wrong token are the same `404`. Rate-limited like repository lookups. |
| `POST` | `/rooms/{code}/invite/rotate` | Owner only, as above: a new invite secret replaces the old one (links carrying the old one only ask for approval from then on). Same answer shape. |
| `GET` | `/rooms/{code}` | Owner only: send the room's owner token as `X-Hivelane-Owner-Token`. Returns `{"alive": true, "expires_at": <epoch seconds>}` while the room exists. An unknown, expired or finished room and a missing or wrong token all get the same `404` with body `{"detail": "Room not found", "alive": false}` (the `alive` field tells it apart from a relay that predates this route), so the endpoint does not reveal which codes exist; `429` (with `Retry-After`) shares the repository-lookup budget (`HIVELANE_REPO_LOOKUP_LIMIT`, default 30 a minute per address); `503` when the room registry cannot be read. Asking never revives a room. The dashboard uses it for "Your rooms". |
| `GET` | `/health` | Liveness: `{"status": "ok", "rooms": N}`. |
| `GET` | `/readyz` | Readiness and configuration, including `version` (the hivelane release), `commit` (the build's commit when the deploy sets `HIVELANE_COMMIT`, else `""`), `protocol_version` and `min_supported_protocol`. |
| `GET` | `/metrics` | Prometheus counters and gauges. Aggregates only, no room codes or names. |

Room creation is not authenticated. The room code names a room; in rooms with
an invite secret it only lets a joiner ask an owner, while the share link's
`#invite=` secret (or a token) lets it straight in. See
[Security](security.md#invite-links) for the trust model.

## Connection lifecycle

```text
client                                        relay
  │ ── WebSocket upgrade /ws/<ROOM> ───────────► │
  │ ◄── rate_limited, close 4429 ─────────────── │  too many attempts from this IP
  │ ◄── room_rejected, close 4404 ────────────── │  unknown or expired code
  │ ── join ───────────────────────────────────► │
  │ ◄── name_rejected ────────────────────────── │  bad name: send another join
  │ ◄── version_rejected, close 4426 ─────────── │  member protocol too old
  │ ◄── join_pending ─────────────────────────── │  approval required: wait
  │ ◄── room_rejected, close 4403 ────────────── │  declined / timed out / queue full
  │ ◄── catch-up (user_joined, ...) ──────────── │  admitted
  │ ◄─► traffic ◄─────────────────────────────►  │
```

1. **Connect** to `/ws/<ROOM>`. Before anything else the relay checks the
   per-address connection budget, then the room code. Either failure arrives
   as a JSON message followed by a close, never a bare close, so a client
   always learns why.
2. **Send `join`** as the first frame. Until the join is accepted, nothing
   else is read.
3. **Handle the reply.**
   - `name_rejected`: the socket stays open. Send another `join` with a
     different name.
   - `version_rejected`: this client speaks a protocol older than the relay's
     `MIN_SUPPORTED_PROTOCOL`, or older than `MIN_E2E_PROTOCOL` (3) in an
     end-to-end encrypted room. The socket closes with 4426. Spectators are
     never version-checked.
   - `join_pending`: this join needs an owner's approval: it presented no
     owner token, member token or (in a room with invite links) invite
     secret, or the room requires approval of everyone else. Keep the socket open. Within five minutes it is either admitted,
     and the normal catch-up follows, or refused with `room_rejected` and
     closed with 4403. A name can be taken while waiting, in which case a
     `name_rejected` follows the approval.
   - `member_token`: a join admitted by approval (after its `join_resolved`)
     or by invite secret (as its first frame) is handed a token to present as
     `join.member_token` next time. Keep it with the client's other secrets.
4. **Catch-up.** A member first receives a `user_joined` for every member
   already present; then the whole room, the new member included, gets a
   `user_joined` for it, and a `room_settings` if its join carried settings.
   A spectator receives, in order: `room_settings`, `room_policy_update`, a
   `user_joined` per member, the latest `intent_update` per member, every
   active `plan_update`, every kept `pending_update`, and the latest
   `activity_update` per member. A connection that joined with the owner token
   also receives a `room_access` and the open `join_request`s (and, as a
   member, a `room_policy_update`).
5. **Traffic** until either side closes. When a member disconnects, the room
   gets a `user_left`. A room whose last connection goes is kept for 30
   minutes after the *latest* departure; if nobody is connected (or joining,
   or waiting for approval) by then, the room and its code are removed. A room
   created with `POST /rooms` that nobody joins within 10 minutes
   (`HIVELANE_UNCLAIMED_ROOM_TTL_SECONDS`) is removed the same way. A code is
   otherwise valid for at most a week from creation.

A connection must send a valid `join` within 15 s, and at most 5 joins in
all (re-prompts after `name_rejected` included); otherwise it is closed with
4408. Time spent waiting for an owner's approval does not count.

## Delivery

Two kinds of frames come from the relay:

- **Point-to-point, sent at once:** replies to the sender
  (`edit_check_response`, `plan_conflicts`, `history_chunk`), handshake
  results (`name_rejected`, `version_rejected`, `room_rejected`,
  `rate_limited`, `join_pending`), owner notifications (`join_request`,
  `join_resolved`), [wait-queue](#wait-queues) notifications
  (`file_requested`, `file_released`), [negotiation](#negotiate) replies and
  updates to a thread's parties (`negotiate_reply`, `negotiation_update`) and
  the catch-up frames above.
- **Room broadcasts, batched:** every other relay-to-client message is queued
  and delivered to every member and spectator, the sender included, inside a
  `hivelane_feed` frame about every 500 ms. A feed's `events` are complete
  messages in the order they happened. A batch too big for one frame (over
  768 KB) is split across consecutive feeds.

A socket that does not accept a frame within 2 s (`HIVELANE_SEND_TIMEOUT_SECONDS`)
is closed with 1013 rather than allowed to hold up the room; reconnect as after
any drop. Records that copy a peer's `e2e` blob (`PeerTouch`, `PlanConflict`)
may arrive with `e2e: ""` when the reply would otherwise exceed the frame
budget; the least relevant entries lose theirs first.

A client must therefore handle each message both bare and inside a feed.
Unwrap `hivelane_feed` first, then dispatch every event exactly as if it had
arrived on its own.

## Client to relay

| Message | Sent by | Answer |
|---------|---------|--------|
| [`join`](#join) | everyone, first | handshake replies above |
| [`activity`](#activity) | members | `activity_update` broadcast |
| [`intent`](#intent) | members | `intent_update` broadcast |
| [`edit_check`](#edit_check) | members | `edit_check_response` to the sender; an `edit_decision` broadcast for warn/block |
| [`file_request`](#file_request) | members | `file_released` to the sender when the file is (or becomes) theirs; `file_requested` to its holders |
| [`plan`](#plan) | members | `plan_conflicts` to the sender; a `plan_update` broadcast |
| [`pending_changes`](#pending_changes) | members | a `pending_update` to dashboards; no reply |
| [`decision_feedback`](#decision_feedback) | members and spectators | `decision_feedback_update` broadcast |
| [`join_decision`](#join_decision) | owners | `join_resolved` to every owner |
| [`room_policy`](#room_policy) | owners | `room_policy_update` broadcast |
| [`invite_rotate`](#invite_rotate-member_revoke) | owners | `room_access` to every owner |
| [`member_revoke`](#invite_rotate-member_revoke) | owners | `room_rejected` and close 4403 to the revoked member's sockets; `room_access` to every owner |
| [`history_request`](#history_request) | members and spectators | `history_chunk` frames to the sender |
| [`merge_order_request`](#merge_order_request) | members and spectators | one `merge_order` to the sender |
| [`task`](#task) | members; spectators (`create` and `cancel` only) | `task_reply` to the sender; a `task_update` to dashboards when a task changes |
| [`brief`](#brief) | members; spectators (`get` and `pause`; owners also `start` and `resume`) | `brief_reply` to the sender; a `brief_update` broadcast when the brief changes, and a `task_update` to dashboards per task it changed |
| [`negotiate`](#negotiate) | members | `negotiate_reply` to the sender; a `negotiation_update` to the thread's other party and the dashboards when a thread changes |

The relay ignores fields it does not know, frames that are not JSON objects,
messages with an unknown `type`, and messages that fail validation (they are
logged and dropped, never answered with an error). It never trusts identity
fields from a client: `user_id` is replaced with the connection's own name and
`timestamp` with server time.

### join

The first frame on every connection.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `name` | string or `null` | `null` | Display name. Omit or `null` to join as a spectator (a dashboard). See [Names](#names). |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `protocol_version` | integer | `3` | Protocol the client speaks (2 adds the owner resolve actions below; 3 brings v3 e2e room keys). The relay reads an omitted value as `0`; members below `MIN_SUPPORTED_PROTOCOL` are refused, and in an e2e room members below `MIN_E2E_PROTOCOL` (3) are too. The relay still accepts 1 in a cleartext room. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque id of the repository the member works in; see [step 6](#writing-a-client-in-another-language) for how the reference client computes it. |
| `settings` | [RoomSettings](#roomsettings) or `null` | `null` | The team's committed conflict windows, applied room-wide when this member is admitted. Invalid settings are ignored, not fatal. |
| `owner_token` | string or `null` | `null` | The `owner_token` returned by `POST /rooms`. A matching token makes this socket a room owner; a wrong one is treated as none. |
| `invite_secret` | string or `null` | `null` | The share link's invite secret (`#invite=`). The current one admits without approval (unless the room requires approval of everyone); a wrong or rotated one is treated exactly as none. |
| `member_token` | string or `null` | `null` | The token from an earlier `member_token`. Admits without approval until an owner revokes it; a wrong or revoked one is treated as none. |
| `via_repo_lookup` | boolean | `false` | The client found the room code with `GET /rooms/by-repo`. Repo-bound rooms hold code-only joins regardless. |

#### RoomSettings

The team's conflict windows, as committed in `.hivelane.toml`. The relay applies the settings of the most recently admitted member that sent any (last join wins), except that a join without `e2e` leaves the room's `e2e` flag alone.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `block_window_seconds` | number (0 to 600) | `20` | A peer's edit at most this old can block. |
| `warn_window_seconds` | number (0 to 3600) | `60` | A peer's edit at most this old can warn. |
| `e2e` | boolean | `false` | The room's members encrypt content (the team committed `e2e = true`). Informational for the relay. |
| `history_hours` | number (0 to 24) | `0` | Hours of feed events the relay keeps in memory for [`history_request`](#history_request) (the dashboard's replay). `0` keeps none. A join that omits it leaves the room's value alone. |

```json
{"type": "join", "name": "adrian", "agent": "claude-code", "protocol_version": 2,
 "repo_id": "3f2c9a1b7d4e5f60", "settings": {"block_window_seconds": 20, "warn_window_seconds": 60}}
```

A spectator: `{"type": "join"}`, or `{"type": "join", "name": null}`.

#### Names

The relay lowercases the name and strips everything but `a-z`, `0-9`, `_`
and `-`. The result must be 1 to 20 characters, must not contain a blocked
word, and must not already be in the room. A relay may cap members per room
(`HIVELANE_MAX_MEMBERS`; unlimited by default), and then answers `Room full`.
The cleaned-up name is the member's `user_id` in everything the relay sends.

### activity

What a member changed: sent after edits land. Each accepted activity is
broadcast as an `activity_update` and becomes that member's latest snapshot
for spectator catch-up. The relay also compares it with recent peer activity
on the same files to produce `conflict_alert`s.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | Ignored: the relay substitutes the connection's own name. |
| `timestamp` | number | now | Ignored: the relay stamps server time. |
| `prompt` | string or `null` | `null` | The prompt that led to these changes, if any. |
| `changes` | [FileChange](#filechange)[] | required | One entry per changed file. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `branch` | string | `""` | Git branch the work is on; `""` if unknown. Different known branches turn a block into a merge-conflict warning. |
| `base_commit` | string | `""` | Commit the working tree is based on; `""` if unknown. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

#### FileChange

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `file_path` | string | required | Repo-relative path of the changed file. |
| `diff` | string | required | Unified diff of the change (`""` when the member does not share diffs). |
| `symbols` | string[] | `[]` | Function/class names touched (`"<imports>"` for an import block); empty if not extracted. |
| `line_ranges` | [integer, integer][] | `[]` | 1-based inclusive `[start, end]` line ranges in the new file; empty if not extracted. |
| `version` | string (at most 64 chars) | `""` | Fingerprint of the file content `line_ranges` count lines in (the content after this change). SHA-256 based; keyed with the room key in [encrypted rooms](#end-to-end-encrypted-rooms). |

### intent

What a member is about to do, usually the prompt its agent just received.
Broadcast as an `intent_update`; the newest intent per member wins. A peer's
intent that mentions a file makes edit checks on that file warn.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | Ignored: the relay substitutes the connection's own name. |
| `prompt` | string | required | What the agent is about to do. Replaces the member's previous intent. |
| `timestamp` | number | now | Ignored: the relay stamps server time. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

### edit_check

"May I edit this file?", asked before every edit. The relay answers the
sender immediately with an `edit_check_response` and never through the feed:
the agent is blocked until it arrives. Edit checks do not count against
the room's message quota; each member has its own budget (the room's
`ROOM_MESSAGE_LIMIT` per minute), and a check over it is still answered,
with `warn` and a reason saying it was not checked.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | Client-chosen id, echoed in the reply. Must be unique among the client's in-flight checks. |
| `file_path` | string | required | The file about to be edited, repo-relative. |
| `symbol` | string or `null` | `null` | Legacy single symbol; merged into `symbols`. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `symbols` | string[] | `[]` | Functions/classes the edit is predicted to touch. |
| `line_ranges` | [integer, integer][] | `[]` | Line ranges the edit is predicted to touch. |
| `branch` | string | `""` | Git branch the work is on; `""` if unknown. Different known branches turn a block into a merge-conflict warning. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |
| `base_version` | string (at most 64 chars) | `""` | Fingerprint of the file version `line_ranges` count lines in (the sender's current content). Line ranges are compared only between equal versions; see [Conflict detection](conflict-detection.md#inputs). |
| `own_names` | string[] (at most 32) | `[]` | Every name the sender's daemon speaks under in the room (its main name and agent lanes). Files reserved by a [task](#task) claimed under any of them do not block the sender. Advisory only: it never renews a task's lease. |
| `area_hashes` | string[] (at most 32) | `[]` | Encrypted rooms: hashes of the directories the file is in, nearest first (`api/v1/x.py` sends the hashes of `api/v1` and `api`), matched against a [task](#task)'s `areas`. Not used for a clear `file_path`. Without them no area blocks the sender. The relay remembers them per file for the lookups that come without them (wait queues, negotiation). |
| `same_chat` | string[] (at most 32) | `[]` | Members that are agents of the sender's own chat (a parent and its subagents, see [several agents per person](conflict-detection.md#several-agents-per-person)). Their touches, plans and intents are left out of the decision: a hand-off is not a conflict. |
| `siblings` | string[] (at most 32) | `[]` | Sibling subagents of the sender's chat. Their touches warn at most, never block. |

The decision rules (symbols, line ranges, windows, branches, plans) are in
[Conflict detection](conflict-detection.md). A client should give up waiting
after a short timeout (the daemon uses 1.5 s) and treat the edit as allowed.
A blocked check also puts the sender in the file's [wait queue](#wait-queues),
and the file's queue can block a check no touch blocks.

### file_request

"Let me have this file next." Joins (or keeps the sender's place in) the
file's [wait queue](#wait-queues) and tells the members holding it, once per
requester, with `file_requested`. When nothing keeps the sender out and
nobody is ahead of it, the relay answers at once with `file_released`.
Re-sending keeps the sender's place and restarts its expiry; `hivelane wait`
re-sends every few seconds while it waits.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `file_path` | string | required | The file wanted, repo-relative (a keyed hash in an encrypted room). |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |
| `branch` | string | `""` | Git branch the requester works on; holders on another known branch do not hold the file for it. |
| `symbols` | string[] | `[]` | What the requester means to edit; holders are judged at that granularity, as an `edit_check` is. |

### history_request

Replay the room's kept feed events (see `history_hours` in
[RoomSettings](#roomsettings)) newer than `since`. Answered, to the sender
only, with `history_chunk` frames of at most 200 events in timestamp order,
the last with `done: true`; a room keeping no history answers with one empty,
done chunk. One request per socket per 10 s; more are ignored. Kept events
are exactly what spectators were sent, so an encrypted room's history holds
only hashes and ciphertext.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `since` | number | `0` | Unix time; only events newer than this. `0` for everything kept. |

### merge_order_request

Ask for a suggested landing order of the room's unpushed work
([merge order advice](merge-order.md)). Answered, to the sender only, with one
[`merge_order`](#merge_order), never through the feed. Any socket admitted to
the room may ask (members and dashboards); one request per socket per 2 s
(`HIVELANE_MERGE_ORDER_INTERVAL_SECONDS`), faster ones are answered with
`reason: "rate_limited"`.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | `""` | Client-chosen id, echoed in the answer (cut to 128 chars). |
| `repo_id` | string (at most 64 chars) | `""` | The repo to order; `""` for every repo with pending reports. |

### plan

A member's plan: the files and symbols it expects to touch. The relay
replies at once with a `plan_conflicts` listing files a peer is editing or
also plans to edit, stores the plan until it expires or is replaced, and
broadcasts it as a `plan_update`. Peers editing a planned file get a warning.
Every `plan` gets exactly one `plan_conflicts`, even one the relay did not
record (rate-limited or invalid: see its `reason`). A plan's `symbols` belong
to its `files`; they are matched on their own only when a plan names no
files, and `"<imports>"` is never matched across files.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | Ignored: the relay substitutes the connection's own name. |
| `summary` | string | `""` | Plan text. |
| `files` | string[] | `[]` | Repo-relative paths the plan expects to touch. |
| `symbols` | string[] | `[]` | Symbols the plan expects to touch. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `branch` | string | `""` | Git branch the work is on; `""` if unknown. Different known branches turn a block into a merge-conflict warning. |
| `ttl_seconds` | number (60 to 86400) | `1800` | How long the plan stays active. A new plan from the same member in the same `repo_id` replaces it (plans in different repos are kept side by side). |
| `request_id` | string (at most 128 chars) | `""` | Client-chosen id, echoed in the `plan_conflicts` reply. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

### pending_changes

The sender's full set of files changed but not pushed in one repo:
uncommitted working-tree changes plus the files of commits ahead of the
branch's upstream (or of the merge-base with the default remote branch). It
replaces the sender's previous report for that `repo_id`; an empty `files`
list clears it. The relay keeps it for as long as it holds, not for the touch
window, and after the sender disconnects for 4 more hours, marked offline.
Another person's `edit_check` of one of the files gets a `warn` with
`scope: "pending"` (see [conflict detection](conflict-detection.md#unpushed-work)).
Clients send it when the set changes, at most every 0.5 s per repo (faster
ones are dropped), and may re-send it unchanged as a refresh.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | `""` | Ignored: the relay substitutes the connection's own name. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `branch` | string | `""` | The local branch; `""` if unknown. A different known branch turns the reason into a merge-conflict warning. |
| `base` | string | `""` | The ref the work is measured against (`"origin/main"`); `""` when there is none. Display only. |
| `base_rev` | string | `""` | The merge-base commit the files' `line_ranges` are numbered in (an `h:` hash in e2e rooms); `""` when unknown. Added without a protocol bump: older relays ignore it. |
| `files` | [PendingFile](#pendingfile)[] | `[]` | The pending files, oldest work first. The relay keeps the first 200. |
| `truncated` | boolean | `false` | More files were pending than the report carries. |
| `e2e` | string (at most 262,144 chars) | `""` | In an e2e room: a `"pending"` envelope with `files` (`{path, symbols}`), `branch` and `base`. |

#### PendingFile

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `path` | string | required | Repo-relative path. Paths longer than the relay's path cap are dropped. |
| `symbols` | string[] | `[]` | Definitions the unpushed changes touch; `[]` means the whole file. The relay keeps 32. When both a report and an `edit_check` name symbols, only shared ones warn. |
| `since` | number | `0` | Unix time the file has been pending since: its oldest unpushed commit, or when the client first saw it changed. `0` if unknown. |
| `line_ranges` | [int, int][] | `[]` | Lines of the `base_rev` version the unpushed changes replace (old side of the diff), 1-based and inclusive; a pure insertion is the line it follows. The relay keeps 32 and drops invalid ranges; used only by [merge order advice](merge-order.md), and only between reports with equal `base_rev`. `[]`: unknown (new, deleted or untracked files; always-warn files in e2e rooms). |

```json
{"type": "pending_changes", "repo_id": "3f9c0a1b2d4e5f60", "branch": "main",
 "base": "origin/main", "base_rev": "9b1f0c2e", "truncated": false,
 "files": [{"path": "web/Header.tsx", "symbols": ["renderNav"], "since": 1764100000.0,
            "line_ranges": [[40, 52]]}]}
```

### outcome_ledger

A member's outcome ledger for one repo ([outcomes](outcomes.md)): how many
warn/block decisions its agents received and how they turned out, labelled
on the member's machine from git (merge conflicts, upstream changes landing)
and votes. Counts only, no paths, symbols, branches or names. It replaces the
sender's previous ledger for `repo_id`; the relay keeps the latest per
member and repo (at most 256 per room, in memory) and forwards each as
`outcome_ledger_update` to the room's dashboards. Daemons send it when it
changes, at most once a minute per repo (the relay drops one sooner than
20 s after the last), and **never in an e2e room**; `share_ledger = false`
turns it off. Older relays ignore it.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id, as on `activity`. |
| `counts` | [LedgerCounts](#ledgercounts) | all zero | The ledger. |

#### LedgerCounts

Every count is an integer from 0 to 10,000,000.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `warnings`, `blocks` | integer | `0` | Decisions received. |
| `likely_prevented` | integer | `0` | Labelled conflict, and the agent held off (a block, or no edit to the file within 2 minutes). |
| `conflicts_anyway` | integer | `0` | Labelled conflict, but the agent edited the file anyway. |
| `false_alarms` | integer | `0` | Labelled no_conflict; `false_alarms_voted` of them by a vote. |
| `false_alarms_voted` | integer | `0` | See above. |
| `unlabelled` | integer | `0` | No outcome yet, or none within the 7-day horizon. |
| `quieted` | integer | `0` | Warnings local calibration turned into allow. |
| `since` | number | `0` | Unix time of the oldest decision counted. |
| `calibration` | `"off"` \| `"advisory"` \| `"on"` | `"off"` | The sender's calibration mode. |
| `by_scope` | `{scope, issued, conflicts, false_alarms}`[] (at most 16) | `[]` | Per [decision scope](conflict-detection.md#scopes). |

```json
{"type": "outcome_ledger", "repo_id": "3f9c0a1b2d4e5f60",
 "counts": {"warnings": 42, "blocks": 5, "likely_prevented": 3, "conflicts_anyway": 1,
            "false_alarms": 20, "false_alarms_voted": 7, "unlabelled": 23, "quieted": 0,
            "since": 1764100000.0, "calibration": "advisory",
            "by_scope": [{"scope": "symbol", "issued": 30, "conflicts": 2, "false_alarms": 15}]}}
```

### exploration

[Shared exploration memory](exploration.md): the paths the sender's agents
read or searched in one repo since its last report, summaries its agents
published, and its value counters. The relay merges it into the sender's
record for that `repo_id` (newest 300 paths and 20 summaries, each kept an hour
after it was last reported, at most 48 records per room; see
[configuration](configuration.md#relay-server)) and fans out what changed as
[`exploration_update`](#exploration_update). Clients batch reads (the daemon
every 5 s); a second report for the same repo within 1 s is dropped. Added
without a protocol bump: an older relay ignores it.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | `""` | Ignored: the relay substitutes the connection's own name. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id. |
| `paths` | [ExploredPath](#exploredpath)[] | `[]` | What was read or searched; the relay keeps the first 200 of a report. |
| `summaries` | [ExplorationSummary](#explorationsummary)[] | `[]` | Summaries published since the last report; the relay keeps the first 5. |
| `stats` | [ExplorationStats](#explorationstats) \| null | `null` | The sender's running counters, when they changed. |

#### ExploredPath

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `path` | string | required | Repo-relative path (for a search, its scope). An `h:` hash in an e2e room. |
| `area` | string | `""` | Its directory (`""` = the repo root), the unit notes are about. An `h:` hash in an e2e room. |
| `kind` | `"read"` \| `"search"` | `"read"` | Search patterns are never sent. |
| `at` | number | `0` | Set by the relay (its clock) on everything it stores and sends. |

#### ExplorationSummary

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `area` | string | required | The directory (or file) summarised; an `h:` hash in an e2e room. |
| `text` | string (at most 600 chars) | `""` | The summary; `""` in an e2e room. |
| `files` | string[] | `[]` | Key files (at most 50); hashes in an e2e room. |
| `at` | number | `0` | Set by the relay. |
| `e2e` | string | `""` | In an e2e room: an `"exploration"` envelope `{v, area, text, files}` with the real values. |

#### ExplorationStats

`notes`, `duplicate_reads`, `reads_avoided` and `tokens_saved`, non-negative
integers: the counters `hivelane status` shows. The last two are conservative
estimates ([how they are computed](exploration.md#measuring-the-value)).

```json
{"type": "exploration", "repo_id": "3f9c0a1b2d4e5f60",
 "paths": [{"path": "server/auth/session.py", "area": "server/auth", "kind": "read"}],
 "summaries": [{"area": "server/auth", "text": "Sessions are created in session.py", "files": []}],
 "stats": {"notes": 2, "duplicate_reads": 5, "reads_avoided": 1, "tokens_saved": 640}}
```

### decision_feedback

A vote on whether a warn/block decision was useful. One vote per socket per
decision; later votes from the same socket are ignored.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `decision_id` | string | required | The `decision_id` of an `edit_decision`. |
| `useful` | boolean | required | `true`: the decision helped; `false`: it was noise. One vote per socket per decision. |

### join_decision

An owner admits or declines a joiner waiting in an approval-required room.
Ignored from a socket without the owner token, and for requests already
settled.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | The `request_id` of a `join_request`. |
| `approve` | boolean | required | `true` admits the joiner, `false` declines. |

### room_policy

An owner switches join approval on or off. Persisted with the room and
broadcast as `room_policy_update`. Ignored from non-owners. Switching approval
off admits everyone waiting.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `require_approval` | boolean | required | `true`: every new joiner without the owner token or a member token waits for an owner's approval, invite link or not. |

### invite_rotate, member_revoke

Owner frames, ignored from non-owners. `invite_rotate` (no fields) replaces
the room's invite secret: links carrying the old one only ask from then on;
remembered members stay. On a room without invite links it creates one.
`member_revoke` forgets a remembered member: its token stops working, and any
socket connected under it gets `room_rejected` "an owner removed you from this
room" and close 4403. Both are persisted and answered with a `room_access` to
every owner.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `member_id` | string (at most 64 chars) | required | `member_revoke` only: the `member_id` from `room_access`. |

### hold_release, queue_order, nudge

Owner resolve actions from the dashboard (protocol 2). Ignored from a socket
without the room's owner token; they count against the spectator message
budget like every dashboard frame.

`hold_release` lets a held edit go ahead: `decision_id` names a block
(`edit_decision.decision_id`, releasable for 15 minutes). `queue_order` settles
who edits a contested file first: `file_path`, `repo_id` (default `""`) and
`first_user_id`. Both put that member at the front of the file's wait queue,
send it `file_released` (`reason: "owner"`, a 30 s grace) and, for 60 s or the
block window if longer, let its edits of the file pass the other members'
touches (they still warn). Everyone else touching, queued for or claiming the
file waits behind it and its holders hear `file_requested`. The relay then
broadcasts `hold_released` or `queue_reordered`.

`nudge` pings one member's agent: `to_user_id` and `text` (at most 280
characters). The relay sends that member `nudged` and tells the dashboards.

| Message | Fields |
|---------|--------|
| `hold_release` | `decision_id` (string, at most 64 chars) |
| `queue_order` | `file_path` (string), `repo_id` (string, default `""`), `first_user_id` (string) |
| `nudge` | `to_user_id` (string), `text` (string, default `""`) |

### task

One operation on the room's shared task list ([Room tasks](tasks.md)). Every
request gets exactly one `task_reply` with its `request_id`, also when it is
refused or invalid. `list` is never rate limited; other operations are limited
to one every 0.2 s per member.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string (at most 128 chars) | required | Echoed on the reply. |
| `op` | `"create"`, `"claim"`, `"renew"`, `"note"`, `"done"`, `"release"`, `"cancel"`, `"list"`, `"update"`, `"land"`, `"link"` | required | The operation. |
| `task_id` | string | `""` | The task (`"T12"`; `"12"` and `"t12"` also work). |
| `next` | boolean | `false` | `claim`: the oldest ready task of `repo_id` instead of `task_id`: one suggested for the sender first, then one suggested for nobody, then any. Never an `agent_plan` task. |
| `title` / `body` | string | `""` | `create` / `update`. At most 200 / 2,000 bytes. Required (title or `e2e`). |
| `files` | string[] | `[]` | `create` / `update`: repo-relative paths (hashes in e2e rooms) reserved while claimed. At most 50. |
| `areas` | string[] | `[]` | `create` / `update`: directories reserved while claimed (hashes in e2e rooms): `"api"` covers everything under `api/`. The relay trims slashes and a trailing `/**`, and drops empty ones, any with `..` and other patterns. At most 20. An `update` without the field leaves them as they are. See [Areas](tasks.md#areas). |
| `depends_on` | string[] | `[]` | `create`: tasks that must be finished or cancelled first (see [Landing](#landing)). At most 10. |
| `repo_id` | string | `""` | The repository (as on `edit_check`). A task created with `""` belongs to every repo in the room. |
| `lease_seconds` | number (60 to 28,800) | `1800` | `claim` / `renew`, `create` with `claim`, and the claimer's `update`. |
| `text` | string | `""` | `note` / `done` / `cancel` / `land`: the note, result or reason. At most 500 bytes. |
| `include_closed` | boolean | `false` | `list`: also done and cancelled tasks. |
| `e2e` | string | `""` | In an e2e room: a `"task"` envelope with `title`, `body`, `text`, `files` and `areas`. |
| `claim` | boolean | `false` | `create`: claim the new task for the sender at once. |
| `source` | `"manual"`, `"agent_plan"` | `"manual"` | `create`: `agent_plan` for a step of an agent's own plan (its daemon keeps it in step, see [Room tasks](tasks.md#agent-plans)). |
| `lane` | string (at most 64 chars) | `""` | `create`: the agent lane whose plan it is. |
| `active` | boolean or `null` | `null` | `create` / `update`: the step the claimer is on now. `null` on `update` leaves it as it is. An `agent_plan` task reserves its files only while active. |
| `suggested_for` | string (at most 64 chars) | `""` | `create`: a member the task is suggested for. |
| `check` | string | `""` | `create` / `update`: a command to run before the task is called done, at most 500 bytes on one line. Advice to the agent; Hivelane never runs it. Ignored from a dashboard. |
| `landing` | `""`, `"push"`, `"pr"` | `""` | `create` / `update`: how the finished work reaches the shared branch. `""` means not tracked; on `update` it leaves the task's value as it is. |
| `branch` / `commit` | string | `""` | `done` / `land`: where the work is. At most 256 characters; a value with control characters or a leading `-` is dropped. `""` leaves the recorded one. Hashes in e2e rooms. |
| `pr` | integer or `null` | `null` | `done` / `land` / `link`: the pull request's number (0: none). `null` leaves it as it is. |
| `landed` | boolean or `null` | `null` | `land`: whether the work is on the shared branch. `null` leaves it as it is. |
| `issue` | integer or `null` | `null` | `link`: the GitHub issue that mirrors the task (0: none). |
| `claim_tag` | string (at most 64 chars) | `""` | `claim`, and `create` with `claim`: an opaque tag of the chat taking the task, the first 16 hex characters of the SHA-256 of `agent:session_id`. |
| `as_name` | string (at most 64 chars) | `""` | Dashboards only, `create`: the name to credit (sanitized like a member name; required). |
| `dashboard_key` | string (16 to 128 chars) | `""` | Dashboards only: the dashboard's own random secret. `create` records its hash; `cancel` must present the same key. |

`update` replaces a task's `title`, `body`, `files`, `check` and `e2e` together (the
whole of what one e2e envelope carries) and, when `active` is given, whether
it is the active step. The creator or the claimer of an open or claimed task
may send it; the claimer's update also renews its lease to `lease_seconds`.

#### Landing

A task that depends on others is *ready* when it is open, not a draft, and
each dependency is cancelled, or done and, if its `landing` is `"push"` or
`"pr"`, also `landed`. `done` and `land` record the branch, commit and pull
request. The relay cannot see git, so it takes the word of the finisher or the
creator (not of a name typed on a dashboard), who send `land` with
`landed: true`, or `false` to take it back. `land` works on done tasks only
(`not_done`, or `closed` for a cancelled one). Its `text` or `e2e` is kept as a
note; repeating a report adds nothing.

Any member may `link` an `issue`. Changing `pr` takes the task's creator or
claimer, because the pull request is what tells whether the work landed.

A claim by the member who already holds the task renews it, unless both that
claim and the one it holds carry a `claim_tag` and they differ: then it is
`claimed`, held by that person's other chat.

In an e2e room the relay refuses (`invalid`) a readable `check`, and a `branch`
or `commit` that is not an `h:` hash. The readable ones travel in the `e2e`
blob, which the relay keeps on a note.

#### From a dashboard

A **dashboard** (spectator socket) admitted to the room may send `create`
and `cancel` only; anything else is answered `not_allowed`. Its `create`
needs `as_name` and a `dashboard_key`, takes `title`, `body`, `files`,
`areas`, `depends_on`, `repo_id`, `suggested_for` and `landing`, and in an e2e
room must carry the text sealed (a clear `title`, `body`, `check` or area, or no
`e2e`, is `invalid`). Its `cancel` succeeds only with the key the task was
created with. Dashboards are
limited to one task change a second per socket, and to 50 of a room's open
tasks. A task a dashboard created can be noted, updated or cancelled by a
member only once that member has claimed it.

### brief

One operation on the room's **brief**: what the team is building, published
together with its tasks. A room has at most one. Every request gets exactly
one [`brief_reply`](#brief_reply) with its `request_id`, also when it is
refused or invalid.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string (at most 128 chars) | required | Echoed on the reply. |
| `op` | `"get"`, `"publish"`, `"start"`, `"pause"`, `"resume"`, `"restore"`, `"clear"` | required | The operation. |
| `repo_id` | string (at most 64 chars) | `""` | `publish` / `restore`: the repository of the brief and, for `publish`, its tasks. `""` is every repo in the room. |
| `base_rev` | integer | `0` | `publish`: the revision this replaces, `0` when the room has no brief. Any other value than the current one is refused with `conflict`. `start`, `pause`, `resume` and `clear`: optional; when not `0` it must be the current revision. |
| `brief` | [Brief](#brief-1) or `null` | `null` | `publish` / `restore`: the brief. `publish` reads only its text, `landing`, `e2e` and `repo_id`. |
| `tasks` | PlanTask[] (at most 60) | `[]` | `publish`: the tasks. |
| `snapshot` | [Task](#task_update)[] (at most 250) | `[]` | `restore`: the room's tasks as the sender last saw them. |

**PlanTask**: `key` (string, at most 32 chars, unique in the publish),
`title`, `body`, `files`, `areas` (directories without outer slashes),
`depends_on` (at most 10), `suggested_for`, `check` (a command to run before
the task is called done; advice, never run by Hivelane) and `e2e`. An entry of
`depends_on` is the `key` of another task in the same publish, in any order,
or the id of a task that stays on the board (`"T3"`); a key wins over an id.

A brief is a `draft`, `live` or `paused`:

- **`publish`** is all or nothing. The new brief is a draft with the next
  revision, and its tasks are drafts with that `plan_rev` and the brief's
  `landing`. It replaces the tasks of earlier briefs that nobody has claimed;
  dashboards hear of each as `cancelled`, and it leaves the list. Claimed,
  finished and hand-made tasks stay. An unknown key, a cycle, a repeated key or
  a task without a title is `invalid`; a plan the task list has no room for is
  `limit`.
- **`start`** makes a draft or paused brief live. The tasks of a draft cannot
  be claimed (`not_ready`) before that.
- **`pause`** asks agents that work on their own to take nothing new. The relay
  does not stop a claim: people can still claim by hand. **`resume`** undoes it.
  Both are `invalid` on a draft.
- **`clear`** removes the brief and its unclaimed tasks.
- **`restore`** gives the brief and tasks back to a room that lost them (the
  relay stores no room contents on disk). It is refused with `not_empty` when
  the room has a brief or any task that is not a step of an agent's own plan,
  and with `conflict` when this room has already had a revision that high and
  cleared it. A snapshot is one member's word. Restored text is cleaned like
  new text, `author_bound` and `created_bound` are `false`, claimed tasks are
  open again, and no task is `landed` until it is reported again. Task ids are
  kept where they are free. Steps of agents' plans are skipped. The whole
  message must fit in [one frame](#limits).

Any member may do any of this, with one exception: once a brief was started,
only its author, a room owner, or any member when the author is not in the
room may replace or clear it (`not_allowed` otherwise). The author is the
sender's own name, whatever the message says. A **dashboard** may send `get`
and `pause`, and `start` and `resume` when it is a room owner; everything else
is `not_allowed`.

In an [encrypted room](#end-to-end-encrypted-rooms) the brief and every task
must come sealed. Any readable text field, a missing `e2e`, or a `repo_id`,
file, area, branch or commit that is not an `h:` hash is `invalid`. A `key`
must say nothing either: an `h:` hash, or a number with at most one letter
before it (`"7"`, `"k7"`).

The author's or creator's name, `*_bound` and the revision say who the relay
thinks wrote something, never that a person agreed to it. Each daemon compares
the content itself with what its own person approved.

### negotiate

Agent-to-agent negotiation ([Agent-to-agent negotiation](negotiation.md)): a
member asks the member holding a file for something specific, and the holder
replies or yields the file. Every `negotiate` gets exactly one
`negotiate_reply` with the same `request_id`, including one the relay
refused (see `reason`). Each change to a thread goes point to point to both
parties as a `negotiation_update` (the sender learns of it from its reply),
and to the dashboards as a feed event. Dashboards also get every kept thread
in their catch-up.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string (at most 128 chars) | required | Client-chosen id, echoed in the reply. |
| `op` | `"ask"`, `"reply"`, `"yield"`, `"cancel"`, `"list"`, `"decline"` | required | What to do. |
| `thread_id` | string (at most 32 chars) | `""` | `reply`, `yield`, `cancel`, `decline`: the thread. |
| `repo_id` | string (at most 64 chars) | `""` | `ask`: opaque repository id; holders are found only among equal ids. |
| `file_path` | string | `""` | `ask`: the file, repo-relative (a keyed hash in an encrypted room). |
| `symbols` | string[] | `[]` | `ask`: what the request is about. The relay keeps 8, each at most 128 chars. |
| `text` | string (at most 500 chars) | `""` | `ask`: the request. `reply` / `yield`: the answer. Flattened to one line. Dropped by the relay in an e2e room. |
| `to_user_id` | string (at most 64 chars) | `""` | `ask`: the holder to ask. Empty means the most recent holder. Someone who doesn't hold the file is refused with `not_holder`. |
| `own_names` | string[] (at most 32) | `[]` | `ask`: the sender's other names in the room (its agent lanes), never picked as the holder. |
| `e2e` | string | `""` | In an e2e room, `ask`: a `"negotiate"` envelope `{v, file_path, symbols, text}`. `reply` / `yield`: `{v, text}`. At most 8,192 chars. |

A member **holds** a file for the asker when it has edited the file within
the warn window (or passed an edit check on it not yet reported), holds a
claim in the file's wait queue, has claimed a task that reserves the file or
a directory it is in,
or has unpushed changes to it. Only the thread's `to_user` may `reply` or
`yield`, and only its `from_user` may `cancel`. `yield` lets the asker's edits
of the file pass the yielder's touches (they still warn) for 60 s, or the
block window if that is longer. It also drops the yielder's claim and puts
the asker in the file's [wait queue](#wait-queues), which releases the file to
the asker once no one else holds it. A yield never overrides other members.
`list` returns the threads the sender is a party to. `decline` means the
recipient's person would not pass the latest message to their agent. On an
open ask, sent by its `to_user`, the thread becomes `undelivered`. On an
answer, sent by its `from_user`, `reply_undelivered` is set. The other party
learns only that the message was not delivered. Delivering a message to an
agent is decided by the recipient's daemon and its person
([Trust and approval](negotiation.md#trust-and-approval)). The relay never
carries an approval.

Threads are `open` until answered (`state: "answered"`, `outcome`
`"replied"` or `"yielded"`), cancelled, declined (`undelivered`) or
`expired`. A thread expires when
its TTL passes (300 s, `HIVELANE_NEGOTIATION_TTL_SECONDS`) or when either
party leaves. A closed thread is kept for one more TTL, then forgotten.

### Relay limits for negotiate

Each member may send 6 asks a minute (`HIVELANE_NEGOTIATION_ASKS_PER_MINUTE`)
and 30 answers a minute. It may have 4 asks open at once, and one per holder
and file. Each holder may have 8 requests open to it, and each room may hold
256 threads. A refusal sets `reason` to one of: `disabled` (the relay has
`HIVELANE_NEGOTIATION=false`), `invalid`, `rate_limited`, `no_holder`,
`not_holder`, `self`, `duplicate`, `limit`, `too_large`, `not_found`,
`not_party` or `closed`. A `negotiate` over the room's message quota is
answered `rate_limited`.

## Relay to client

### edit_check_response

The answer to an `edit_check`, sent only to the member who asked.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | The `request_id` of the `edit_check` this answers. |
| `decision` | `"allow"`, `"warn"`, `"block"` | required | `allow`, `warn` (go ahead, but tell the user) or `block` (do not edit now). |
| `file_path` | string | required | The checked path, as sent. |
| `others` | [PeerTouch](#peertouch)[] | `[]` | The peers that drove the decision, most relevant first. |
| `reason` | string | `""` | One sentence about the peer that drove the decision; `""` for allow. |
| `scope` | `"symbol"`, `"lines"`, `"file"`, `"intent"`, `"plan"`, `"branch"`, `"task"`, `"pending"` | `"file"` | Granularity of the decision: `symbol`, `lines`, `file`, `intent`, `plan`, `branch`, `task` (the file, or a directory it is in, is reserved by a claimed [room task](#task)) or `pending` (someone else has [unpushed changes](#pending_changes) to it; warn only). |
| `decision_id` | string | `""` | Id of a warn/block decision, for `decision_feedback`; `""` for allow. |
| `queue_position` | integer | `0` | The sender's place in the file's [wait queue](#wait-queues) after this check, `1` being next; `0` when not queued (allowed, or the queue was full). |
| `suggestion` | string | `""` | For warn/block, one short thing to do instead, built from room state: another file nobody active is in (this module's tests, the sender's own plan, a neighbour in the same directory) and, for a block, how long to wait. `""` when there is nothing to offer. Paths are never suggested in encrypted rooms. |

#### PeerTouch

One peer's recent involvement with the checked file.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The peer. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `seconds_ago` | number | required | How long ago the peer touched the file. |
| `prompt` | string or `null` | `null` | The peer's intent, if known. |
| `symbols` | string[] | `[]` | Symbols the peer touched. |
| `branch` | string | `""` | Git branch the work is on; `""` if unknown. Different known branches turn a block into a merge-conflict warning. |
| `kind` | `"edited"`, `"planned"`, `"intent"`, `"pending"` | `"edited"` | `edited` the file, `planned` to, only mentioned it in its `intent`, or has `pending` (unpushed) changes to it; for `pending`, `seconds_ago` counts from when the file became pending and `e2e` is always `""`. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

```json
{"type": "edit_check_response", "request_id": "c3f1a2", "decision": "block",
 "file_path": "server/room.py", "scope": "symbol", "decision_id": "9b1c...",
 "reason": "sam's claude-code is editing Room.broadcast in server/room.py (4s ago)",
 "queue_position": 1,
 "suggestion": "try server/tests/test_room.py (tests for this module) meanwhile, or wait ~16s (they edited it 4s ago)",
 "others": [{"user_id": "sam", "agent": "claude-code", "seconds_ago": 4.2,
             "prompt": "Rewrite broadcast fan-out", "symbols": ["Room.broadcast"],
             "branch": "main", "kind": "edited", "e2e": ""}]}
```

### task_reply

The answer to a `task`, sent only to the member or dashboard that asked.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | The request's id. |
| `ok` | boolean | required | Whether the operation happened. |
| `reason` | string | `""` | Why not: `not_found`, `not_ready`, `claimed`, `not_claimer`, `not_owner`, `closed`, `not_done` (`land` before the task is done), `none_ready`, `limit`, `rate_limited`, `invalid` or `not_allowed` (an operation a dashboard may not send). |
| `task` | [Task](#task_update) or `null` | `null` | The task after the operation. |
| `tasks` | Task[] | `[]` | `list`: the tasks of `repo_id`. |

### brief_reply

The answer to a [`brief`](#brief), sent only to the member or dashboard that
asked.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | The request's id. |
| `ok` | boolean | required | Whether the operation happened. A `get` in a room without a brief is `ok` with `brief: null`. |
| `reason` | string | `""` | Why not: `none` (there is no brief), `conflict` (another revision), `not_empty`, `not_allowed`, `invalid`, `limit` or `rate_limited`. |
| `brief` | [Brief](#brief-1) or `null` | `null` | The room's brief now. Also there on most refusals, so the sender can see what it collided with. |
| `tasks` | [Task](#task_update)[] | `[]` | When `ok`: the room's tasks, without the steps of agents' own plans. Finished ones are left out, oldest first, when the list is too long for one frame. |

### brief_update

The room's brief changed. Broadcast to members and dashboards, and sent in
every joiner's catch-up once the room has had a brief.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `brief` | [Brief](#brief-1) or `null` | `null` | The brief now; `null` when it was cleared. |

#### Brief

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `rev` | integer | `0` | Goes up with every publish, also after a `clear`. |
| `state` | `"draft"`, `"live"`, `"paused"` | `"draft"` | See [`brief`](#brief). |
| `repo_id` | string | `""` | Its repository; `""` is every repo in the room. |
| `title`, `goal`, `stack`, `constraints`, `out_of_scope`, `contracts` | string | `""` | The text, 8 KB in all. `contracts` holds API routes and data shapes. Empty in e2e rooms (read `e2e`). A `title` or `goal` is required. |
| `landing` | `""`, `"push"`, `"pr"` | `""` | How its tasks' finished work reaches the shared branch; `""` is not tracked. |
| `author` | string | `""` | The member who published it. |
| `author_bound` | boolean | `false` | The author's name was [bound](#user_joined--user_left) when they published it. |
| `updated_at`, `started_at` | number | `0` | Unix seconds. `started_at` is `0` for a draft. |
| `e2e` | string | `""` | The author's `"brief"` envelope with the text fields, in e2e rooms. |

### merge_order

The answer to a [`merge_order_request`](#merge_order_request): one plan per
repo, computed from the relay's [pending reports](#pending_changes) by
`server/merge_order.py` (see [Merge order](merge-order.md) for the rules).
In an e2e room every path, symbol and branch is an `h:` hash and the reason
text names hashes; each step carries its member's `pending` blob so key
holders can show names.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | `""` | The request's id. |
| `plans` | MergePlan[] | `[]` | One per repo, in `repo_id` order. A requested repo nobody reports in gets an empty plan. |
| `reason` | string | `""` | `rate_limited`, `invalid` or `disabled` (relay runs with `HIVELANE_MERGE_ORDER=0`) when there are no plans. |
| `timestamp` | number | server time | When it was computed. |

**MergePlan**: `repo_id`; `steps` (MergeStep[], in landing order: ordered
groups first, then people who overlap nobody); `pairs` (MergePair[], heaviest
first); `cost` and `worst_cost` (summed rebase work of this order and of the
worst one considered); `exact` (`false` when a group of more than 10 was
ordered greedily); `summary` (one paragraph).

**MergeStep**: `user_id`, `agent`, `branch`, `online`, `files` (count),
`truncated`, `group` (0-based overlap group, `-1` for nobody), `rebase_onto`
(earlier people it conflicts with), `cost` (its rebase work in this order),
`reason`, `e2e` (the member's pending blob, e2e rooms).

**MergePair**: `a`, `b` (user ids), `score` (the pair's weight),
`cost_a_first` (b's rebase work if a lands first), `cost_b_first`, `files`
(MergeOverlap[], at most 20), `summary`.

**MergeOverlap**: `path`, `scope` (`symbol`, `imports`, `lines`, `file` or
`disjoint`), `symbols` (shared ones), `lines` (overlapping base lines),
`weight`.

### task_update

A task changed. Sent to **dashboards only** (members ask with `list`), and
included in a dashboard's join catch-up. A dashboard should keep the snapshot
with the newest `updated_at`: feed events queued before it joined can arrive
after its catch-up.

| Field | Type | Description |
|-------|------|-------------|
| `task.task_id` | string | `"T1"`, `"T2"`, … per room. |
| `task.status` | `"open"`, `"claimed"`, `"done"`, `"cancelled"` | |
| `task.title`, `task.body` | string | Empty in e2e rooms (read `task.e2e`). |
| `task.files`, `task.areas`, `task.depends_on` | string[] | |
| `task.created_by`, `task.claimer` | string, string or `null` | Member names. |
| `task.created_at`, `task.updated_at`, `task.claimed_at`, `task.lease_until` | number (or `null`) | Unix seconds. |
| `task.notes` | `{user_id, text, timestamp, kind, e2e}`[] | `kind` is `note`, `done` (the result) or `cancel`. At most 20. |
| `task.e2e` | string | The creator's `"task"` envelope, in e2e rooms. |
| `task.source`, `task.lane`, `task.active` | string, string, boolean | `agent_plan` steps: the lane whose plan it is and whether it is the step being worked on. |
| `task.suggested_for` | string | Who the creator suggested it for (`""`: anyone). |
| `task.plan_rev`, `task.draft` | integer, boolean | The [brief](#brief) revision that published it (`0`: added by hand), and whether that brief is still a draft, so nobody can claim the task yet. |
| `task.dashboard_tag` | string | Non-empty when a dashboard created the task: the first 16 hex digits of the SHA-256 of its `dashboard_key`, so that dashboard can find its own tasks. `created_by` is then the name its viewer typed. |
| `task.check`, `task.landing` | string | As on [`task`](#task). `check` is empty in e2e rooms (read `task.e2e`). |
| `task.landed` | boolean | The finished work is on the shared branch. |
| `task.branch`, `task.commit`, `task.pr`, `task.issue` | string, string, integer, integer | Where the finished work is, and its GitHub issue (0: none). Branch and commit are hashes in e2e rooms. |
| `task.claim_tag` | string | Which of the claimer's chats holds it (`""`: unknown). |
| `task.created_bound` | boolean | The relay tied `created_by` to a stable identity when the task was created (see `name_bound` on `user_joined`), and nobody else has edited it since. Set by the relay only. |

### plan_conflicts

The reply to a `plan`, sent only to its sender.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `conflicts` | [PlanConflict](#planconflict)[] | `[]` | Files in the plan that a peer is editing or also plans to edit. Empty when there are none. |
| `request_id` | string | `""` | The `request_id` of the `plan` this answers. |
| `reason` | string | `""` | `""` when the plan was recorded; `"rate_limited"` or `"invalid"` when it was not (then `conflicts` is empty). |

#### PlanConflict

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `file_path` | string | required | The contested file. |
| `user_id` | string | required | The peer. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `kind` | `"edited"`, `"planned"` | required | The peer `edited` the file recently, or `planned` it. |
| `summary` | string | `""` | The peer's plan summary, for `planned`. |
| `seconds_ago` | number | required | Age of the peer's edit or plan. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

### activity_update

A member's accepted `activity`, broadcast.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member who made the changes. |
| `timestamp` | number | required | Server time the activity was accepted. |
| `prompt` | string or `null` | `null` | As sent. |
| `changes` | [FileChange](#filechange)[] | required | As sent, after the relay's size caps. |
| `caption` | string or `null` | `null` | One-line summary of the batch, built by the relay from the message itself. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `branch` | string | `""` | Git branch the work is on; `""` if unknown. Different known branches turn a block into a merge-conflict warning. |
| `base_commit` | string (at most 80 chars) | `""` | The sender's `base_commit`, as sent (a keyed hash in encrypted rooms, where the real one is in the blob). Teammates' daemons use it to rebuild in-flight work for a [ghost merge](ghost-merge.md). Older relays omit it. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

### intent_update

A member's latest `intent`, broadcast and replayed in catch-up.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member whose intent changed. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `prompt` | string | required | The new intent. Newest wins. |
| `timestamp` | number | required | Server time. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

### plan_update

A member's active plan, broadcast and replayed in catch-up while it has not
expired.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member whose plan this is. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `summary` | string | `""` | Plan text. |
| `files` | string[] | `[]` | Repo-relative paths the plan expects to touch. |
| `symbols` | string[] | `[]` | Symbols the plan expects to touch. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `branch` | string | `""` | Git branch the work is on; `""` if unknown. Different known branches turn a block into a merge-conflict warning. |
| `timestamp` | number | required | Server time the plan was accepted. |
| `expires_at` | number | required | Unix time after which the plan no longer counts. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

### pending_update

A member's unpushed files in one repo, as its last
[`pending_changes`](#pending_changes) reported them (an empty `files` list:
everything was pushed). Sent to dashboards only, and in their catch-up for
every report the relay still keeps, including those of members who have left
(`online: false`, kept for 4 hours after they disconnect).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id. |
| `branch` | string | `""` | The member's local branch. |
| `base` | string | `""` | The ref its work is measured against. |
| `base_rev` | string | `""` | The merge-base commit its `line_ranges` are numbered in. |
| `files` | [PendingFile](#pendingfile)[] | `[]` | As reported, after the relay's caps. |
| `truncated` | boolean | `false` | More files were pending than listed. |
| `timestamp` | number | required | Server time of the report. |
| `online` | boolean | `true` | `false` for the kept report of a member no longer connected. |
| `e2e` | string (at most 262,144 chars) | `""` | The member's `"pending"` envelope, in e2e rooms. |

### exploration_update

What changed in a member's [exploration](#exploration) record for one repo,
sent to members (whose daemons write the notes) and dashboards (which sum the
counters). On join, members and dashboards get every record whole
(`full: true`). Not kept in the room's replay history.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id. |
| `paths` | [ExploredPath](#exploredpath)[] | `[]` | New or refreshed paths (all of them when `full`), `at` set. |
| `summaries` | [ExplorationSummary](#explorationsummary)[] | `[]` | New summaries (all of them when `full`), each with its blob. |
| `stats` | [ExplorationStats](#explorationstats) \| null | `null` | Set when the counters changed (always when `full` and known). |
| `full` | boolean | `false` | The whole record, replacing what the receiver held for it. |
| `timestamp` | number | required | Server time; receivers age entries as `timestamp - at`, so clock skew does not matter. |

### edit_decision

An `edit_check` that came back warn or block, broadcast so dashboards can
show it. Allowed edits are not broadcast.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member whose edit was checked. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `file_path` | string | required | The checked path. |
| `decision` | `"warn"`, `"block"` | required | `warn` or `block`. Allowed edits are not broadcast. |
| `others` | string[] | `[]` | Names of the peers that drove the decision. |
| `reason` | string | `""` | Human-readable explanation, safe to show verbatim. |
| `timestamp` | number | now | Unix time in seconds. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `scope` | `"symbol"`, `"lines"`, `"file"`, `"intent"`, `"plan"`, `"branch"`, `"task"`, `"pending"` | `"file"` | Granularity of the decision: `symbol`, `lines`, `file`, `intent`, `plan`, `branch`, `task` (the file, or a directory it is in, is reserved by a claimed [room task](#task)) or `pending` (someone else has [unpushed changes](#pending_changes) to it; warn only). |
| `decision_id` | string | `""` | Id of a warn/block decision, for `decision_feedback`; `""` for allow. |
| `queue_position` | integer | `0` | As in `edit_check_response`: the member's place in the file's wait queue. |
| `suggestion` | string | `""` | As in `edit_check_response`. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), copied through untouched; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

### conflict_alert

Two members edited the same file within a short window. Best-effort and
asynchronous: it can arrive seconds after the activity, and never blocks
anything.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `users` | string[] | required | The members involved. |
| `file_path` | string | required | The file both edited. |
| `verdict` | `"overlapping"`, `"related"`, `"unrelated"` | required | `overlapping`, `related` or `unrelated`. |
| `explanation` | string | required | Why, in a sentence, built from room state. |
| `timestamp` | number | now | Unix time in seconds. |

### room_settings

The conflict windows in force. Broadcast when a joining member's settings
change them, and sent first in every spectator's catch-up.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `block_window_seconds` | number | required | The block window now in force. |
| `warn_window_seconds` | number | required | The warn window now in force. |
| `e2e` | boolean | `false` | Whether the room's members encrypt content. |
| `history_hours` | number | `0` | Hours of feed events the relay keeps for `history_request`; `0` when it keeps none. |
| `set_by` | string or `null` | `null` | The member whose join set these, or `null` for the room's creation settings. |
| `timestamp` | number | now | Unix time in seconds. |
| `created_at` | number | `0` | When the room was created (Unix seconds); `0` from a relay older than protocol 2. |
| `expires_at` | number | `0` | When the room code stops working: a week after creation. `0` when unknown. |

### room_policy_update

Whether the room requires approval to join. Broadcast when an owner changes
it, and sent in every spectator's (and every owner's) catch-up.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `require_approval` | boolean | required | Whether new joiners need an owner's approval. |

### user_joined / user_left

Membership changes, broadcast. A joining member also receives a
`user_joined` for each member already present.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member who joined (or, in catch-up, who is already here). |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The agent behind the member. Labelling only; never used for decisions. |
| `name_bound` | boolean | `false` | The member's name is bound to a stable identity in this room. That means a member token used under the name its grant was issued under (no other grant uses it and the owner token has not bound it), an owner's approval of this join, or the owner token (under a name it bound before or that no grant was issued under). Daemons apply per-teammate [negotiation trust](negotiation.md#trust-needs-a-bound-name) only to bound names. |

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member who left. |

### decision_feedback_update

The running tally of votes on one decision, broadcast after each vote.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `decision_id` | string | required | The decision voted on. |
| `useful_count` | integer | `0` | Votes that it was useful. |
| `noise_count` | integer | `0` | Votes that it was noise. |

### outcome_ledger_update

Relay to dashboards (spectators only): a member's latest
[`outcome_ledger`](#outcome_ledger) for one repo, also sent in a new
dashboard's catch-up.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member. |
| `agent` | string | `"unknown"` | Its agent kind. |
| `repo_id` | string | `""` | As sent. |
| `timestamp` | number | required | When the relay received it. |
| `counts` | [LedgerCounts](#ledgercounts) | all zero | As sent. |

### member_token

Sent once to a joiner admitted by approval or by invite secret (never to an
owner). Present the token as `join.member_token` on later joins.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `member_id` | string | required | Names this grant (what an owner revokes). |
| `token` | string | required | The secret. The relay keeps only its hash. |

### room_access

Owners only: sent in an owner's catch-up and after every rotation, admission
of a remembered member, revocation, and when a remembered member connects or
leaves.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `invite_required` | boolean | required | The room has invite links: code-only joins wait for approval. |
| `invite_secret` | string or `null` | `null` | The current invite secret, to build the share link (`null` for a room without one). |
| `members` | list of `{member_id, name, kind, issued_at, online}` | `[]` | People holding a member token, oldest first. `kind` is `"member"` or `"dashboard"`. |

### join_pending

Sent to a joiner held for approval. Keep the socket open and wait.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | Id of the pending request (owners see the same id). |
| `reason` | string | required | What is happening, for the user. |

### join_request / join_resolved

Sent to every owner, immediately: someone is waiting (`join_request`), and
later how the request ended (`join_resolved`), so every owner's list stays
current. Owners who connect while requests are waiting receive the open
`join_request`s in their catch-up.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | Answer with a `join_decision` carrying this id. |
| `name` | string | required | The waiting member's name, or `dashboard viewer` for a spectator. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The waiting member's agent kind. |
| `timestamp` | number | now | When the request was opened. |

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | The settled request. |
| `outcome` | `"approved"`, `"declined"`, `"timed_out"`, `"withdrawn"` | required | `approved`, `declined`, `timed_out` or `withdrawn` (the joiner left). |

### name_rejected

The `join` cannot be accepted under this name. The socket stays open for
another `join`.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `reason` | string | required | `Invalid name`, `Name not allowed`, `Name taken` or `Room full`. Send another `join` on the same socket. |

### version_rejected

The member's `protocol_version` is below the relay's minimum. Followed by
close 4426.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `reason` | string | required | What to do (upgrade). The socket closes with 4426. |
| `server_protocol` | integer | `3` | The relay's `PROTOCOL_VERSION`. |
| `min_supported` | integer | `1` | The relay's `MIN_SUPPORTED_PROTOCOL`. |

### room_rejected

The room code is unknown or expired (close 4404), an approval-required
room did not admit this joiner, or an owner removed it (close 4403).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `reason` | string | required | Why the room cannot be joined. The socket closes (4404 or 4403). |

### rate_limited

Too many connection attempts from this address. Sent before any `join`, so
spectators must handle it too. Followed by close 4429.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `reason` | string | required | Why. The socket closes with 4429. |
| `retry_after` | integer | required | Seconds to wait before reconnecting. |

### file_requested

Sent, point-to-point, to each member holding a file when someone is waiting
for it (a blocked `edit_check`, or a `file_request`): once per requester per
stay in the queue. A member holds a file while its latest edit of it still
blocks the waiting member, or while it holds a claim on it (see
[Wait queues](#wait-queues)). The daemon passes it on to the holding agent as
a note on its next edit check.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `file_path` | string | required | The file, as the requester named it. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `by` | string | required | The waiting member. |
| `agent` | [agent kind](#agent-kinds) | `"unknown"` | The waiting member's agent. |
| `timestamp` | number | now | Unix time in seconds. |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), the requester's, copied from its `edit_check` or `file_request`; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |

### file_released

Sent, point-to-point, to the member first in a file's wait queue when the
file frees up: every blocking edit aged past the block window, the holders
left, or (for a `file_request`) it was free already. The file is held for
that member for a 10 s grace, during which every other member's
`edit_check` on it is blocked behind it; if it does not take the file in
time, the next in line is released. If a holder edits the file again first,
the release is withdrawn and a new `file_released` follows later.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `file_path` | string | required | The file, as the recipient named it. |
| `repo_id` | string (at most 64 chars) | `""` | Opaque repository id; the relay only compares overlaps between equal ids. `""` means unknown and matches only other `""`. |
| `timestamp` | number | now | When the file was released to the recipient (the grace starts here). |
| `e2e` | string (at most 262,144 chars) | `""` | End-to-end encrypted payload (base64url), the recipient's own, copied from the request that queued it; `""` outside [encrypted rooms](#end-to-end-encrypted-rooms). |
| `reason` | string | `""` | `"owner"` when a room owner released the hold or let the recipient go first (`hold_release`, `queue_order`), and the grace is 30 s instead of 10 s. |

### nudged

An owner pinged a member from the dashboard (`nudge`). Sent point-to-point to
that member, whose daemon shows the text in the agent's next hook output and as
a desktop notification (`HIVELANE_DESKTOP_NOTIFY=0` turns that off), and to the
dashboards as a feed event.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `user_id` | string | required | The member pinged. |
| `by` | string | `"room owner"` | Who pinged. |
| `text` | string | `""` | The ping, with control and bidi characters removed. In an e2e room it is not encrypted: keep it free of code. |
| `delivered` | boolean | `true` | `false` when the member could not be reached. |
| `timestamp` | number | now | Unix time in seconds. |

### hold_released / queue_reordered

Feed events for the dashboards after an owner's `hold_release` (fields
`decision_id`, `user_id`, `file_path`, `repo_id`, `by`, `timestamp`, `e2e`) or
`queue_order` (`file_path`, `repo_id`, `first_user_id`, `waiting`: the rest of
the line in order, `timestamp`, `e2e`). Each member now waiting behind the one
let through also gets an `edit_decision` (`block`, with its `queue_position`),
which an owner can release in turn.

### negotiate_reply

The answer to a `negotiate`, sent only to its sender.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `request_id` | string | required | The request's id. |
| `ok` | boolean | required | Whether it was done. |
| `reason` | string | `""` | Why not, when `ok` is false (see [negotiate](#negotiate)). |
| `thread` | [NegotiationThread](#negotiationthread) or `null` | `null` | The thread asked about, answered or cancelled. For `duplicate`, the open thread. |
| `threads` | [NegotiationThread](#negotiationthread)[] | `[]` | `list`: the sender's threads, oldest first. |
| `holders` | string[] | `[]` | `not_holder`: who does hold the file. |

### negotiation_update

A thread was opened, answered, cancelled or expired. Sent point to point to
both parties (except the member whose own request changed it), and to the
dashboards as a feed event.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `thread` | [NegotiationThread](#negotiationthread) | required | The thread as it is now. |

#### NegotiationThread

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `thread_id` | string | required | 16 hex digits. |
| `repo_id` | string | `""` | As the asker sent it. |
| `file_path` | string | required | The file (a keyed hash in an e2e room). |
| `symbols` | string[] | `[]` | What the request is about (hashes in an e2e room). |
| `from_user`, `from_agent` | string, [agent kind](#agent-kinds) | required, `"unknown"` | The asker. |
| `to_user`, `to_agent` | string, [agent kind](#agent-kinds) | required, `"unknown"` | The holder asked. |
| `text` | string | `""` | The request (`""` in an e2e room). |
| `state` | `"open"`, `"answered"`, `"expired"`, `"cancelled"`, `"undelivered"` | `"open"` | |
| `outcome` | `""`, `"replied"`, `"yielded"` | `""` | How an answered thread was answered. |
| `reply` | string | `""` | The holder's answer (`""` in an e2e room). |
| `created_at`, `updated_at`, `expires_at` | number | required | Unix seconds. |
| `e2e` | string | `""` | The asker's `"negotiate"` blob. |
| `reply_e2e` | string | `""` | The holder's `"negotiate"` blob. |
| `delivered` | boolean | `true` | `false` when the holder could not be reached when asked. |
| `from_bound`, `to_bound` | boolean | `false` | Whether each party's name is bound (see `user_joined.name_bound`) when asked; `to_bound` is refreshed when the holder answers, `from_bound` when the asker cancels. |
| `reply_undelivered` | boolean | `false` | The asker's person declined to pass the answer to their agent. |

### history_chunk

The answer to a `history_request`, sent only to its sender.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `events` | object[] | required | Kept feed events, oldest first, each exactly as broadcast (events without a `timestamp` of their own get the broadcast time). |
| `done` | boolean | required | `true` on the last chunk of the answer. |

### hivelane_feed

A batch of room broadcasts. See [Delivery](#delivery).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `events` | object[] | required | Room broadcasts queued since the last feed, oldest first; each is a complete relay-to-client message. |

## Wait queues

A blocked agent is not left to guess when to retry. Every file
(`repo_id`, `file_path`) can have a line of members waiting for it, and the
relay works it:

- **Joining.** A blocked `edit_check` or a `file_request` puts the sender at
  the back of the line, or keeps its place if it is already in it. One place
  per member; at most 8 members per line and 256 lines per room (a full line
  answers `queue_position: 0`).
- **Holders.** The members whose edits still block the member at the head of
  the line (judged with the symbols and line ranges it last asked about), and
  anyone holding a claim. Each holder is told once per requester with
  `file_requested`.
- **Release.** When the head has no holders left, it is sent
  `file_released` and has a 10 s grace to take the file. During the grace an
  `edit_check` from anyone else is blocked behind it (`scope: "file"`, a
  reason naming who is next), even though no edit blocks it any more. A
  holder editing the file again withdraws the release.
- **Taking.** An `edit_check` that passes takes the sender out of the line.
  If others are still waiting, the sender holds a claim: its edit was allowed
  but its activity has not arrived yet, so the next in line must not be
  released into the middle of it. A claim blocks the others (a reason saying
  who just took the file) until the claimer's activity on the file arrives,
  the block window passes, or the claimer leaves.
- **Expiry.** A place lasts the room's warn window from its latest request
  (`hivelane wait` re-requests every few seconds), a released head lasts its
  grace, and a member that leaves loses its places and claims. A holder that
  leaves releases its files at once.

The relay sweeps every line on each member message and once a second while
any line or claim exists. Nothing can wait forever: each state that makes
someone wait ends on a clock (an edit after the block window, a claim after
the block window, a release after the grace, a place after the warn window),
and a lapsed grace releases the next in line in the same sweep. Two agents
each holding the file the other wants are both blocked, so neither edits,
both edits lapse, and both lines move.

## Agent kinds

`agent` fields take one of: `cursor`, `claude-code`, `codex`, `antigravity`, `gemini-cli`, `devin`, `grok`, `aider`, `human`, `unknown`. The value labels lanes and
reasons; it never changes a decision. See [Versioning](#versioning) before
adding one.

## Limits

The relay bounds what one client can make it store and fan out. These are
the current defaults; operators can change all of them but the e2e blob
and the per-member 0.5 s spacing ([docs/self-hosting.md](self-hosting.md#capacity-limits)),
and clients should not depend on the exact numbers.

| Limit | Default | Over the limit |
|-------|---------|----------------|
| One frame | 512 KB | The socket is closed with 1009 |
| One file's `diff` | 64 KB | Truncated, ending in `…[truncated]` |
| A `prompt` or plan `summary` | 4 KB | Truncated the same way |
| Files per `activity` or `plan` | 50 | The first 50 are kept |
| Symbols per file change, plan or edit check | 64 | The first 64 are kept |
| Line ranges per file change or edit check | 256 | The first 256 are kept |
| An `e2e` blob | 262,144 characters | The message fails validation and is dropped |
| `activity` from one member, per `repo_id` | one broadcast per 0.5 s | Always recorded for conflict checks; the broadcast is coalesced and sent when the 0.5 s are up, within one frame's file and byte caps (least recently changed files dropped) |
| `intent` from one member, per `repo_id` | one per 0.5 s | Dropped silently |
| `plan` from one member, per `repo_id` | one per 0.5 s | `plan_conflicts` with `reason: "rate_limited"` |
| Inbound member frames per room (`ROOM_MESSAGE_LIMIT`), edit checks excluded | 600 per minute | Dropped silently (a `plan`, `task`, `negotiate` or `brief` is answered with `reason: "rate_limited"`) |
| A brief's text, all fields together | 8 KB | Truncated the same way, in the order of the fields |
| A brief's tasks | 60 per `publish`, each capped like a [`task`](#task) | `brief_reply` with `reason: "limit"` |
| A task's `check` in a brief | 500 bytes, no control characters | Dropped: a shortened command is a different command |
| The `e2e` blob of a brief or of one of its tasks | 65,536 characters | `brief_reply` with `reason: "limit"` |
| `publish`, `restore` and `clear` of the brief | 6 per minute per member, 20 per room | `brief_reply` with `reason: "rate_limited"` |
| `start`, `pause` and `resume` | 20 per minute per member or dashboard | The same |
| `edit_check` per member | `ROOM_MESSAGE_LIMIT` per minute | Answered `warn`, not checked |
| Inbound frames per dashboard socket | 120 per minute | Dropped silently (a `brief` is answered with `reason: "rate_limited"`) |
| Joiners waiting for approval, per address | 2 | `room_rejected`, close 4403 |
| Tracked file touches per room (`HIVELANE_MAX_TOUCHES_PER_ROOM`, `HIVELANE_MAX_TOUCH_BYTES_PER_ROOM`) | 5,000 touches, 64 MB | Least recently updated touches are forgotten |
| Plans and intents per member | one per repo, up to 8 repos | Oldest dropped |
| Latest `activity_update` snapshots kept for catch-up | one per member and repo, up to 8 repos; each diff cut to 4 KiB; 16 MB per room (`HIVELANE_MAX_LATEST_UPDATE_BYTES_PER_ROOM`) | Oldest snapshots dropped |
| `pending_changes` from one member, per `repo_id` | one per 0.5 s | Dropped silently |
| Pending reports | one per member and repo, up to 8 repos; 200 files and 32 symbols per file; 256 reports and 16 MB per room (`HIVELANE_MAX_PENDING_REPORTS_PER_ROOM`, `HIVELANE_MAX_PENDING_BYTES_PER_ROOM`); kept 4 h after the member leaves (`HIVELANE_PENDING_OFFLINE_SECONDS`) | Extra files and symbols cut (`truncated` set); oldest reports dropped |
| Connection attempts per address (`WS_ATTEMPT_LIMIT`) | 30 per minute | `rate_limited`, close 4429 |
| Members per room (`HIVELANE_MAX_MEMBERS`) | unlimited by default | `name_rejected` "Room full" |
| Joiners waiting for approval, per room | 10 | `room_rejected`, close 4403 |
| Members waiting in one file's queue (`HIVELANE_FILE_QUEUE_MAX_LENGTH`) | unlimited by default (each member once) | Not queued (`queue_position: 0`); still blocked |
| Files with a wait queue, per room | 256 | Not queued (`queue_position: 0`); still blocked |
| `history_request` per socket | one per 10 s | Ignored |
| Kept history per room | 24 h, 5,000 events, 8 MB | Oldest events dropped |

## Close codes

| Code | Meaning | Sent after | What a client should do |
|------|---------|------------|-------------------------|
| `4404` | Room not found or expired | `room_rejected` | Stop; the room code is wrong or the room is gone |
| `4403` | Join refused by an approval-required room | `room_rejected` | Stop; ask an owner, then reconnect |
| `4426` | Client protocol too old | `version_rejected` | Stop; upgrade the client |
| `4429` | Too many connection attempts | `rate_limited` | Reconnect after `retry_after` seconds |
| `4408` | No valid `join` in time, or too many invalid ones | nothing | Fix the join, then reconnect with backoff |
| `1013` | Too slow to keep up: a frame was not accepted in time | nothing | Reconnect with backoff |
| `1009` | Frame too large | nothing | A client bug: do not resend that frame |
| `1000`, `1001`, `1006` | Normal close, going away, connection lost | nothing | Reconnect with backoff |

The `4xxx` codes are in the WebSocket private-use range; the rejection message
before each close carries the human-readable reason. Behind some proxies the
close code itself is lost, so rely on the message.

## Versioning

The relay and every client carry two numbers:

- `PROTOCOL_VERSION` (now 3): what this build speaks. A
  member sends it in its `join`.
- `MIN_SUPPORTED_PROTOCOL` (now 1): the oldest member
  protocol the relay accepts.
- `MIN_E2E_PROTOCOL` (now 3, relay only): the oldest member protocol an
  end-to-end encrypted room accepts, since protocol 3 changed the room key.

Both are in `/readyz`, `version_rejected` and `protocol/schema.json`
(`x-protocol-version`, `x-min-supported-protocol`).

**Additive changes do not bump the version.** These are safe in both
directions, so they ship without touching either number:

- a new field with a default (older peers ignore it, and a peer that does
  not send it gets the default);
- a new message type that older peers can ignore (they drop unknown types).

That is why symbols, line ranges, branches, plans, decision feedback, join
approval, encrypted payloads, wait queues and replayable history did not raise
the version: every one of them was an optional field or an ignorable message.
Version 3 did, because encrypted rooms got new keys (`MIN_E2E_PROTOCOL`), and
an older member's hashes would never match. A client that never sends
`file_request` still gets queued by its blocked checks; it simply ignores the
`file_requested` and `file_released` frames it does not know.

**Anything an older peer cannot satisfy is a breaking change:** removing or
renaming a field, changing a field's type or meaning, making an optional
field required, or a new obligation a client must meet for coordination to
stay correct. Bump `PROTOCOL_VERSION` in `hivelane/protocol.py` and
`server/models.py` together. Raise `MIN_SUPPORTED_PROTOCOL` when the relay can
no longer serve the old clients safely; those members are then refused with
`version_rejected` instead of connecting and silently skipping checks.

**New enum values need the relay first.** The relay validates literal fields
strictly, so a value it does not know (a new agent kind, a new scope) makes
the whole message invalid there: an unknown `agent` in `join` is answered with
`name_rejected`, and an `activity` carrying one is dropped. Deploy the relay
that knows the new value before clients start sending it. In the other
direction, clients should read an unknown value they receive as the generic
one (`unknown` for an agent, a file-level reason for a scope) rather than
dropping the message.

So that this all works, every client must:

- ignore fields it does not recognise;
- ignore message types it does not recognise, inside feeds too;
- send only fields and values the relay it talks to knows, when it has to
  talk to older relays.

## End-to-end encrypted rooms

In a room whose committed `.hivelane.toml` sets `e2e = true`, members hide
content from the relay while keeping overlap detection working, because the
relay only ever compares values for equality:

- every file path, symbol and branch in a cleartext field is replaced with a
  keyed hash, `h:` followed by 32 hex digits of HMAC-SHA256 under the room's
  MAC key, so equal values still collide;
- content (diffs, prompts, plan summaries) is sent as empty strings;
- the real values travel in the message's `e2e` field, AES-256-GCM under the
  room's encryption key, which the relay copies untouched onto the matching
  broadcasts (and onto `PeerTouch` and `PlanConflict` entries derived from
  that member's messages) for key holders to decrypt. A `file_request`
  carries an `edit_check` envelope; `file_requested` and `file_released`
  carry the blob of the request that queued the member. A `negotiate` ask
  carries a `"negotiate"` envelope (`file_path`, `symbols`, `text`) and an
  answer one with its `text`, copied onto the thread's `e2e` and `reply_e2e`;
  the relay drops cleartext negotiation text in an e2e room. A `pending_changes`
  carries a `"pending"` envelope, copied onto its `pending_update` only (a
  `PeerTouch` of kind `pending` has none: daemons older than it could not
  open one).
- a [`brief`](#brief) carries a `"brief"` envelope and one `"task"` envelope per
  task. The relay refuses a brief with readable text in an e2e room.
- `outcome_ledger` is never sent: the labels come from each member's own
  git history and stay on the machine (`hivelane stats` shows them).
  `decision_feedback` (a random `decision_id` and a boolean) is sent as
  usual.

Keys come from a passphrase that never reaches the relay or the repository.
The key schedule and the blob format are specified in
[`hivelane/crypto.py`](../hivelane/crypto.py), with test vectors in
[`protocol/e2e-test-vectors.json`](../protocol/e2e-test-vectors.json) that
both the Python and the dashboard implementations are tested against. What
this does and does not protect is in [Security](security.md).

## Writing a client in another language

1. **Generate types** from `protocol/schema.json` with any JSON Schema code
   generator, or write them by hand from the tables above. Validate the frames
   your tests produce against the schema.
2. **Connect and join.** Open `<relay>/ws/<ROOM>` and send `join`. As a member,
   send your `protocol_version`. Handle `name_rejected` by joining again with
   another name, and treat `version_rejected`, `room_rejected` and close codes
   4403, 4404 and 4426 as final.
3. **Dispatch on `type`.** Unwrap `hivelane_feed` and handle each event as if it
   had arrived alone. Ignore unknown types and fields.
4. **Correlate edit checks** by a `request_id` you generate. Time out quickly
   (the daemon waits 1.5 s) and treat a timeout, a dropped connection or a
   malformed reply as allow: coordination must never stop the user's work.
5. **Reconnect** with exponential backoff (the daemon starts at 1 s and caps at
   30 s), wait at least `retry_after` after `rate_limited`, and send `join`
   again on every new connection. Nothing survives a reconnect except the room.
6. **Match the reference client's identities** if you share rooms with
   Hivelane daemons: send paths relative to the repository root with forward
   slashes, and compute `repo_id` the same way. `repo_id` is the first 16 hex
   digits of the SHA-256 of the normalized `origin` URL (host lowercased, with
   scheme, credentials, port and a trailing `.git` dropped, so ssh and https
   clones agree), or, without an origin, the first 16 characters of the
   smallest root commit id; see `compute_repo_id` and `normalize_remote_url`
   in [`hivelane/gitinfo.py`](../hivelane/gitinfo.py).
7. **Test against a real relay.** From a checkout:

   ```bash
   uvicorn server.main:app --port 8000
   curl -s -X POST http://localhost:8000/rooms     # {"room_id": "...", ...}
   ```

A minimal spectator, in JavaScript (Node 22 or a browser, no dependencies):

```js
const room = process.argv[2];
const socket = new WebSocket(`ws://localhost:8000/ws/${room}`);

socket.addEventListener('open', () => socket.send(JSON.stringify({ type: 'join' })));
socket.addEventListener('message', ({ data }) => {
  const message = JSON.parse(data);
  const events = message.type === 'hivelane_feed' ? message.events : [message];
  for (const event of events) {
    if (event.type === 'edit_decision') {
      console.log(`${event.decision}: ${event.user_id} on ${event.file_path} (${event.reason})`);
    } else if (event.type === 'room_rejected' || event.type === 'rate_limited') {
      console.error(event.reason);
    }
  }
});
socket.addEventListener('close', ({ code }) => console.log(`closed (${code})`));
```

The daemon's connection code, `RoomConnection` in
[`hivelane/room_connection.py`](../hivelane/room_connection.py), and the dashboard's, in
`frontend/src/`, are complete reference clients for a member and a spectator.
