# Claude Quota

Claude Pro/Max **plan limits** in the Hermes desktop status bar — the same windows
claude.ai/settings/usage and Claude Code's `/usage` show.

```
[sparkle] 5h 31% · wk 80%      # used, 5-hour session · weekly (all models)
[sparkle] 80%                  # compact: the tighter of the two (switch in the popover header)
```

One of three sibling chips — [`nw-chip-hermes`](https://github.com/ExperiencesXP/nw-chip-hermes),
[`claude-chip-hermes`](https://github.com/ExperiencesXP/claude-chip-hermes),
[`agy-chip-hermes`](https://github.com/ExperiencesXP/agy-chip-hermes) — that share one chip and
popover kit (see *Shared design* below).

The popover lists every window (session, weekly, any model-scoped weekly) as a meter with a bar,
local reset time and countdown, then an *Account* section with extra-usage state and this week's
share by surface (Claude Code / Chats / Cowork).

## Where the numbers come from

| Path | What it is |
|---|---|
| `plugins/claude-subscription-directsdk-experimental/` | Provider plugin. `directsdk_setup.fetch_usage()` sends Claude Code's own `get_usage` control request — zero inference, no tokens — and returns the `rate_limits` body. Its `fetch_account_usage` hook (what `/usage` in chat calls) uses the same function. |
| `plugins/claude-quota/` | This package. `dashboard/plugin_api.py` serves `GET /api/plugins/claude-quota/limits`; `desktop/plugin.js` renders the chip. |

The OAuth login stays inside Claude Code: neither plugin reads or sends the token.
If the provider module stops exposing `fetch_usage`, the API falls back to the public
`fetch_account_usage` hook (same windows, without severity and the surface breakdown).

## Behaviour

- **Refresh**: after each completed turn, plus a poll you pick in the popover
  (`turn` / `1m` / `2m` / `5m`, default 2m — the same menu as the sibling chips). **Now** forces a
  fresh probe (`force=true`, bypassing the 60 s cache).
- **Compact**: a switch in the popover header shrinks the chip to the higher of the session and
  week percentages; the full reading stays in the tooltip. Persisted per plugin.
- **Cost**: each real fetch spawns one short-lived `claude` process (~1-2 s). The server caches
  60 s, runs one probe at a time (concurrent requests wait for it), backs off 30 s after a failure,
  and serves the last good snapshot marked stale instead of an error.
- **Precision**: percentages are **used**, and whole numbers — that is all upstream reports, and the
  shared formatter prints integers as integers, so no decimals are invented.
- **Tone**: amber from 75% used or a non-normal `severity`, red from 90%, a critical severity, or
  once a window reports `locked_reason`.

## Shared design

All three chips render through the same **quota-chip kit** block, duplicated verbatim in each
`desktop/plugin.js` (runtime plugins cannot import each other): the trigger, the popover header
(icon · title · *Compact* switch), uppercase section headings, meters (label · `x% used` · bar ·
reset note), key/value rows, amber/red notes, and the footer (`updated …` · refresh menu · **Now**).
`node scripts/kit-hash.mjs` prints the block's hash — it must match across the three repos, so
change the kit in all three at once.

## Install

1. Clone into `$HERMES_HOME/plugins/claude-quota`, then `hermes plugins enable claude-quota`.
   Needs the `claude-subscription-directsdk-experimental` provider plugin.
2. Restart the backend (or the app) so the `/limits` route mounts.
3. Capabilities → Plugins → Claude Quota → switch on the **Desktop** half (a packaged
   desktop half ships off), then ⌘K → Reload desktop plugins.
