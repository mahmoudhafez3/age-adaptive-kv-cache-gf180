![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg) ![](../../workflows/fpga/badge.svg)

# Age-Adaptive Transformer KV Cache (GF180MCU, Tiny Tapeout)

A small hardware key/value cache for transformer attention in which **precision falls with token age**
under a fixed register budget. Tokens sit in an age-ordered shift chain: the newest token is stored at
8 bits per element, the next two at 4 bits, the oldest three at 2 bits (a token that crosses a tier boundary
simply keeps its top bits, so re-quantisation is plain wiring). The age of a token is its position, so there is
no per-token metadata. Reads are dequantised by restoring the midpoint; a raw-code mode is available.

Top module: `tt_um_age_adaptive_kvcache`. Shipped configuration ("F"): 6 tokens, head dimension 4
(K and V, 8 elements per token), 176 data bits, 4-cycle lookup latency, 8-bit pin interface.
Datasheet, pin table, protocol and test description: [docs/info.md](docs/info.md).

## Results (GF180MCU, 1x1 tile, 20 ns clock, LibreLane 3.0.14)

| item | value |
|---|---|
| cell area after CTS (A_logic) | 38,789 um2 |
| logic area / die area (Ugross) | 0.696 (die 55,712 um2) |
| setup slack, worst corner (ss, 125 C) | +0.63 ns |
| hold slack | +0.22 ns |
| DRC / LVS / antenna violations | 0 / 0 / 0 |
| global-routing overflow | 0 |
| RTL tests (cocotb, golden model in lockstep) | 15/15 pass, 59/59 functional-coverage bins |
| gate-level test | passes on the hardened netlist |

## Quality evaluation

What the design does well:

- The newest token (rank 0) is stored at 8 bits per element, so it reads back exactly, and under a steeply recency-weighted attention profile the age ladder has lower weighted error than uniform INT4 (break-even decay of about 0.56 per rank).
- There is no per-token metadata: age is positional. The same RTL, with the tier sizes set as parameters, also builds the uniform-INT4 baseline, so comparisons are controlled.
- 8-bit plus 4-bit mixes (no 2-bit slots) beat equal-bit uniform INT4 on real key/value data under naive per-layer scaling, narrowly (roughly 0.5-12% lower attention-output error).
- The full 8/4/2 ladder closes timing and area in one 1x1 tile at a logic-area / die-area ratio of 0.696.

Where it does not beat the baseline: on real attention data from SmolLM-135M and Qwen2.5-0.5B, the shipped 8/4/2 ladder does not beat equal-bit uniform INT4 in the regimes tested. The 2-bit tier holds about a third of the attention mass but accounts for about 81% of the error, because real attention over a 6-token window is flatter than the geometric recency profile assumed in the design. Clipped or per-channel host scaling shrinks the gap but does not reverse it. Some other tier mixes win on attention-weighted error through extra capacity (more, coarser tokens) but mostly lose on attention-output error.

## Layout

- `src/` Verilog (`project.v` wrapper, `kv_core.v` core, `kv_params.vh` parameters) and `config.json` (LibreLane settings, clock 20 ns, placement density 70).
- `test/` cocotb testbench, bit/cycle-accurate golden model (`kv_model.py`), small scoreboard helpers (`tbkit/`). Run with `make -C test` (RTL) or `make -C test -B GATES=yes` (gate level, after a GDS build).
- `docs/info.md` datasheet, `info.yaml` Tiny Tapeout metadata.

Built from the Tiny Tapeout Verilog template; the GitHub Actions workflows build the GDS, run precheck, the
gate-level test, the RTL tests and the docs build.
