# Heartbeat Protocol

## Purpose

Multiple dcagent instances can monitor each other's liveness by joining a shared
heartbeat group chat. Each node periodically broadcasts a heartbeat message.
If a node goes silent, a surviving node sends an alert to the alert channel.

## Setup

Each participating node joins the same heartbeat group via the `/heartbeat` chat command
(admin only). On the first node, send `/heartbeat` to create the group and get an invite.
On every other node, send `/heartbeat INVITE` to join using the invite link.

The heartbeat sender thread runs only when a heartbeat chat is configured. Without
one, the agent starts with heartbeat disabled and sends no heartbeats.

## Message format

```
tick <addr>(<bot_name>) <seq>
```

- `addr` — the node's email address, with the bot display name in parentheses
- `seq` — monotonically increasing integer per node; allows detecting restarts

Example:

```
tick bot@example.com(agent) 42
```

The `addr` in the payload is informational only: receivers derive the sender
address from the authenticated Delta Chat contact (`msg.from_id` via
`get_contact`) and use that as the `last_seen` key. Heartbeats from outside
configured heartbeat chats, or from senders who are not current members of the
configured heartbeat chat, are ignored. The number of tracked nodes is bounded
(default 256; the oldest entry is evicted when full).

## Timing

| Parameter            | Default | Description                                        |
|----------------------|---------|----------------------------------------------------|
| `--heartbeat` / `DCAGENT_HEARTBEAT` | 60 s    | How often each node broadcasts a heartbeat message |
| `HEARTBEAT_TIMEOUT`  | 3 × interval | Silence threshold before a node is declared offline |

The interval is configurable via the `--heartbeat SECONDS` CLI argument or `DCAGENT_HEARTBEAT` environment variable.

## Detection and alerting

Every node maintains a `last_seen` map of `addr → timestamp` updated on each
received heartbeat. A periodic check (once per interval) determines:

- **Offline**: `now − last_seen[addr] > TIMEOUT` and not already flagged offline
- **Recovered**: `now − last_seen[addr] ≤ TIMEOUT` and previously flagged offline

### Master election

To avoid duplicate alerts, only one node — the **master** — sends alerts.
The master is implicitly elected as the node with the **lexicographically smallest
`addr`** among nodes seen within the last `2 × INTERVAL`.

This requires no coordination: if the master goes offline, the next node in
sorted order promotes itself on its next check cycle. A brief overlap (~one
interval) may produce a duplicate alert during transition — this is acceptable.

Nodes that are currently tracked as **offline** are excluded from master
election. This ensures that a recovering node does not immediately displace
the master that detected its failure: the current master remains responsible
through the full offline → recovery lifecycle and sends the recovery alert
before the recovered node becomes eligible to be master again.

## Alert messages

Alerts are forwarded to the alert channel via the standard `_forward_alert` method:

| Event     | Message                                      |
|-----------|----------------------------------------------|
| Offline   | `⚠️ Node offline: <addr> (last seen Xm ago)` |
| Recovered | `✅ Node recovered: <addr>`                  |

## State machine per remote node

```
         heartbeat received
UNKNOWN ──────────────────► ONLINE
                               │  silence > TIMEOUT (master alerts)
                               ▼
                            OFFLINE
                               │  heartbeat received (master alerts recovery)
                               ▼
                            ONLINE
```
