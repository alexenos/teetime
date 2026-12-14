# Design: a variable burst around a measured gate

**Status:** deployed. Merged in #226 on 2026-09-26 at 10:05 CT and first raced on
2026-09-27 (`operations/race-reports/2026-09-27.md`). Replaced the six-member burst
aimed at +1030. The spacing changed on 2026-10-17 (`.claude/skills/race-report/`
§7g); the numbers below were not re-checked against the deployed values.
**Companions:** `operations/race-reports/2026-09-25.md`,
`operations/design-observer-and-fanout.md`

Every number here is **milliseconds past 06:30:00.000 CT**, the frame the race
ledger and the terraform settings use.

---

## Why

The Friday 08:38 slot is decided by tens of milliseconds between us and one other
automated client (Rival 1's foursome: 08:38 on three of the four Friday postrace
sheets, and their fallback 08:23 on the fourth - the morning we won 08:38). Of
the three burst-era Fridays we won 08:38 once, on 09-18.

Two findings from the raw ledgers, logs and code shaped the change:

1. **Every burst member dialled a new connection at fire time.** The HTTP client
   used httpx's defaults, which expire an idle connection after 5 s, and
   staging's last request ends 66-95 s before the window. So each member paid a
   TCP and TLS 1.3 handshake (~55-60 ms from Cloud Run) before its bytes left,
   and the ledger's `sentMsPastWindow`, stamped before the HTTP call, never
   showed it. On 09-25 the 08:38 ask logged at +1015 left at about +1070. The one
   exception was **09-18**: the racer started late, its clock probe ended under
   a second before the window, and both first asks rode that still-open
   connection. It is the only burst-era Friday we won 08:38.
2. **The deployed aim was +1030, not +1000.** #173 set the margin to 0 in
   `app/config.py`; terraform kept 30, and terraform is what deploys.

And one about the gate itself: nothing had ever been written to the wire between
+817 (refused, 08-12) and about +1014 (granted, 09-18), so where the gate opens
inside that span had never been measured, on any weekday.

## The plan

**Gate** = `walden_window_opens_offset_ms` = **+1000**.
**Aim** = gate + `walden_reserve_aim_margin_ms` (5) = **+1005**. The 5 ms exists
only to be after the gate.

The burst is one plan, every weekday, every task:

| part | members | spacing | purpose |
|---|---|---|---|
| +705 .. +1055 | 8 | 50 ms | measure without queueing the club: a gate inside this range gets a bracket 50 ms wide |

*Since 2.2.0* (first merged as 2.1.2, #559, 2026-12-14 02:03Z; relabelled before
any race ran). From 2026-10-17 to 2.1.1 the plan was 28 members every 10 ms from
+745 to +1015. From 2026-09-27 to 2026-10-16 (twelve won races, seven mornings)
it was 8 members every 20 ms from +815, 13 every 5 ms from +975 to +1035 and 7
every 20 ms to +1175.

8 members, all for the target. The grid is even on the aim (+1005), so it sits
on 05 and 55: +705, +755, ... +1055.

Why it shrank. Established, from 47 burst slots between 2026-09-27 and
2026-12-11:

- The 28-member burst raised the club's round trip from about 0.6 s to about
  4 s, and answers stopped returning in send order (rank correlation about 0.6
  before, 0.25 under the burst).
- The measured gate moved with the burst. The median first grant was +856
  under +815 .. +1175 and +786 under +745 .. +1015: the start moved 70 ms and
  the grants moved 70 ms.
- 95 of 193 refusals of asks sent before the winning ask were answered after
  the winner's grant. Those refusals may mean "taken by us", not "closed", so a
  bracket's lower edge under the burst is not trustworthy.

Hypothesis: the club judges an ask when it processes it, not when it arrives,
and our own burst is most of the queue. This plan tests that. If it holds,
round trips should stay near the unloaded 0.6 s and refusals should come back
before the grant, and then the bracket can be believed. The cost is
resolution: a grant can land up to 50 ms after the gate instead of 10 ms. That
matters only against a rival faster than 50 ms, and none has been established.

A gate before +705 would be granted on the first ask with no refusal before it
(an upper bound only); a gate after +1055 would leave the burst with no grant,
and the serial walk would take over. Either outcome is a signal to move the
range, not a bracket. The serial fallback walk runs after the burst, unchanged.
Each member is sent at its instant minus the day's clock-offset lead, as
before.

The shape is five settings around the aim (`walden_burst_start_before_aim_ms`
300, `walden_burst_end_after_aim_ms` 50, `walden_burst_dense_half_width_ms` 300,
`walden_burst_dense_spacing_ms` 50, `walden_burst_sparse_spacing_ms` 20), so the
whole plan moves with the gate setting. The dense part is as wide as the whole
span, so the sparse spacing never applies. `burst_plan_offsets_ms()` in
`app/config.py` turns them into the member list.

## Connections opened ahead of time

About 2 s before the first member, the booker opens one connection per member
(`PrimeFacesSession.prewarm`): concurrent HEADs on the static asset the clock
probe uses, each holding its connection until all of them have one, so a thread
that starts late cannot ride a connection another just released. The pool keeps
64 idle connections for 30 s. With under 250 ms left (staging ran late), the
pre-warm is skipped rather than delay the burst. `walden_burst_prewarm_connections`
turns it off.

## What every race now records

Per member, in `ledger.jsonl`:

| field | meaning |
|---|---|
| `planOffsetMs` | the member's place around the aim |
| `plannedSendMsPastWindow` | when it was due to leave, lead included |
| `wroteMsPastWindow` | when its bytes actually left (httpx trace) |
| `writeDriftMs` | wrote minus planned |
| `openedConnection`, `connectMs`, `localPort` | did it dial, how long that took, which connection |
| `responseHeadersMsPastWindow`, `leadMs` | first byte back, and the lead applied |

Per race, in `run.json` beside the ledger, and in three log lines:

- **`GATE_BRACKET:`** per slot: the gate opened after the last refusal and by
  the first grant, placed at write time plus lead. A bracket can be off by one
  spacing, because our own grant refuses our later asks while in flight and the
  club may reorder requests a few ms apart; read the distribution, not one
  morning. No grant means someone was faster than our first ask after the gate,
  or the gate was later than the burst.
- **`BURST_TIMING:`** warm versus dialled members, and write drift (median, p90,
  max, count later than 2 ms).
- **`BURST_CPU:`** usable CPUs and cgroup limit, then for the send window and the
  whole burst: container versus process CPU, run-queue delay of our own threads,
  CPU pressure (PSI) and throttled time.

## Reading it across days

```bash
poetry run python scripts/fetch_debug_artifacts.py gate --since 20260927
```

It prints each race's bracket, the intersection per weekday (where one gate
would sit, flagged when the brackets disagree), and each race's CPU and write
record. When the brackets settle, move `walden_window_opens_offset_ms` in
`terraform/variables.tf`; the whole burst re-centres on it.

## The second vCPU

`racer_cpu` is now 2. Whether it helps is read from `BURST_CPU` and
`BURST_TIMING`: run-queue delay, CPU pressure and throttling near zero, and write
drift within a millisecond or two, mean the CPU is not what makes members late.
To prove the second vCPU is the reason, run a morning or two with `racer_cpu = 1`
and the same plan, and compare the same fields.

## Risks worth watching

1. **Pre-gate asks might hold the slot briefly while being refused.** It would
   show as an uncontested morning where the member right after the bracketed
   gate is refused and a later one granted. Response: start the burst later.
2. **Footprint.** 28 Reserves per task, most returning a 550-700 KB refusal, in
   ~360 ms. No throttling has ever been seen (24 per morning on 09-18 and 09-19),
   and every 403, 429 or 503 is recorded per member.
3. **The gate may differ by slot** if the sheet unlocks row by row. Mornings with
   several tasks compare brackets for different slots.
4. **No race, no measurement.** Only a Reserve measures the Reserve gate - the
   observer's DOM loses the club's "not open yet" markers to the page's own
   scripts - so a weekday nobody books stays blank. No Monday has ever raced.
