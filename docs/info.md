<!---
Datasheet source for tt_um_age_adaptive_kvcache.
-->

## How it works

A transformer KV cache whose precision falls with token age under a fixed register budget.  Tokens live in an
**age-ordered shift chain**: rank 0 is the newest token.  The first `N8` slots store 8-bit elements, the next `N4`
store 4-bit elements, the last `N2` store 2-bit elements (shipped default `1/2/3`, DIM 4: 6 tokens, 176 data bits).
Each token holds `2*DIM` elements: K[0..DIM-1] then V[0..DIM-1].

* Inserting a token shifts every token one rank older.  A token that crosses a tier boundary keeps only the top
  `p` bits of each element (floor quantisation); this is plain wiring, and re-encoding twice equals encoding once.
* Reads dequantise by restoring the midpoint: 8-bit passes through, 4-bit gives `{q,1000}`, 2-bit gives `{q,100000}`.
  Error is bounded by 8 LSB in the 4-bit tier and 32 LSB in the 2-bit tier.  Mode 1 returns the raw stored code.
* There is no per-token metadata: the age of a token is its position.  The oldest token falls off the end
  (eviction, counted).  The uniform-INT4 baseline is the same chain with `N8=N2=0`.
* A tick counter (`AGEW` bits, wraps) numbers insertions; the token ID is the tick value at insertion.
  `READ_ID` converts an ID to a rank with `(tick-1-id) mod 2^AGEW`.  If `2^AGEW <= NT` an evicted ID aliases onto a
  newer token (documented limitation); if `2^AGEW > NT` stale IDs are detected (rank >= count).

Design parameters live in `src/kv_params.vh` (`KV_DIM`, `KV_N8`, `KV_N4`, `KV_N2`, `KV_AGEW`); the shipped point is config F (6 tokens, 176 data bits).

## Pin table

| pin | dir | function |
|---|---|---|
| ui[7:5] | in | opcode |
| ui[4:3] | in | mode: 0 dequantised byte, 1 raw stored code, 2/3 reserved (E_MODE) |
| ui[2] | in | valid strobe: op executes only when 1 |
| ui[1] | in | last (WRITE: final element of the token) |
| ui[0] | in | start (WRITE: first element of a new token) |
| uio[7:0] | in/out | write data, or read request `{kv[7], elem[6:4], index[3:0]}`; read data out in the response cycle only |
| uo[0] | out | ready (can take a request; low while busy or in the response cycle) |
| uo[1] | out | busy (lookup in flight) |
| uo[2] | out | done (response cycle: uio_out holds data, uio_oe = FF) |
| uo[3] | out | error (sticky, any cause bit) |
| uo[4] | out | empty (count = 0) |
| uo[5] | out | full (count = NT) |
| uo[6] | out | token in progress (a WRITE token has started and not yet ended) |
| uo[7] | out | evicted-ever (sticky; cleared by CLEAR) |

All outputs are registered.  `uio_oe` is 8'h00 at all times (including reset) except the single response cycle, when it is 8'hFF.

## Protocol

| opcode | name | uio_in | effect |
|---|---|---|---|
| 0 | NOP | - | nothing |
| 1 | WRITE | data byte | `start=1`: shift the chain and write element 0 of a new token; `start=0`: write next element (auto-increment K0..K(D-1), V0..V(D-1)); `last=1` must coincide with element `2*DIM-1` |
| 2 | READ_RANK | `{kv, elem[2:0], rank[3:0]}` | rank 0 = newest |
| 3 | READ_ID | `{kv, elem[2:0], id[3:0]}` | id uses the low AGEW bits (upper bits ignored) |
| 4 | CLEAR | - | count, tick, element pointer, token-in-progress, error causes, evict counter = 0 (storage not erased) |
| 5 | DIAG | `sel[2:0]` | 0 count, 1 tick, 2 evict count (saturates at 255), 3 error cause bits, 4 `{N8,N4}`, 5 `{AGEW,NT}`, 6 `{N2,DIM}`, 7 invalid |
| 6, 7 | reserved | - | E_OPCODE |

**Lookup timeline (4 cycles).**  Edge E0 samples the pins into capture registers (pre-decoded); E1 decodes the request
(`busy`=1 from here); E2 computes element/slot selects; E3 selects and dequantises: after E3 `done`=1, `uio_out`=data and
`uio_oe`=FF for exactly one cycle, i.e. `done` is visible in the 4th cycle counting the request cycle.  The host must leave
`uio_in` undriven (drive 0 in simulation) and issue only NOP/CLEAR in that cycle; the next request may follow after it.
Any valid non-NOP op sampled in the two cycles after a request (while the lookup is in flight) is ignored and sets E_BUSY.
All status bits are registered from the decoded state, so they trail the pins by one to two clocks (`ready` stays 1 for the
cycle after a request is sampled).  Invalid reads (rank >= count,
element >= DIM, DIAG sel 7) return 0x00 with `done` and set E_INVALID; a reserved mode on a read sets E_MODE and
also returns 0x00 with `done`.  A read of the in-progress token (rank 0) returns the bytes written so far.

**Error causes** (sticky, DIAG 3): bit0 opcode, bit1 mode, bit2 malformed write (element without start, start while a
token is in progress, `last` not on element `2*DIM-1`, missing `last`), bit3 invalid read, bit4 busy request, bit5 write
overflow (more than `2*DIM` elements, byte dropped).

**Power-up.**  Storage arrays are not reset (area).  After power-up the host writes `NT+1` tokens (any data) and
issues CLEAR before relying on reads; reading never-written elements of a valid token returns undefined data.

## How to test

`cd test && make` (RTL, cocotb + icarus) or `make -B GATES=yes` for gate level.  `test/kv_model.py` is a bit- and
cycle-accurate golden model run in lockstep per clock through the tbkit Scoreboard; directed tests (age wrap and ID
aliasing, overwrite after wrap, every tier boundary, signed extrema, full/empty/evict, malformed writes, illegal
opcode/mode, busy requests, stale reads, reset under load, bus contention) plus three seeded random streams
(`SEED` env var, 450 ops each) and a final functional-coverage closure test.  The model and tests read
`src/kv_params.vh`, so any sweep configuration is checked unchanged.

## Design notes

* Interpretations of points the original specification left open: READ index high bits are ignored for READ_ID (only AGEW bits
  used); `elem >= DIM` is an invalid read; DIAG sel 4/5/6 are `{N8,N4}`, `{AGEW,NT}`, `{N2,DIM}`; sel 7 is invalid.
* `ready` is low during the response cycle so the host does not drive the shared bus then.
* All ops other than NOP are rejected while a lookup is in flight (writes and CLEAR included).
* Read pipeline: E0 pin capture, E1 decode + rank/element-select registers, E2 per-slot AND-OR element select and slot
  one-hot, E3 slot select + dequant into registered outputs.  Tuned for the worst (ss 125C 3.0 V) corner at 20 ns: every high-fan-out
  select is a registered one-hot signal, and decode flags with large fan-out exist in three functionally distinct copies (the copies use `ena` and `rst_n`, which are 1 in operation, so synthesis cannot merge them).
* Only slot 0 has per-element write decode; every other slot shifts on one shared enable.  No clock gating, no latches.

## External hardware

None.  The testbench drives all pins.
