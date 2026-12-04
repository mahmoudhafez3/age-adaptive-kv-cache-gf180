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

## Honest quality summary

The silicon design is complete and closes timing, but the *idea* does not pay off on real data. On real
key/value and attention data from SmolLM-135M and Qwen2.5-0.5B, the 8/4/2-bit age ladder does **not** beat an
equal-bit uniform INT4 cache of the same size under any of ten per-layer/per-channel scaling choices tried. The
2-bit tier carries most of the error while only about a third of the attention mass, because real attention
over a 6-token window is much flatter than the geometric recency profile the design assumed. An earlier
advantage seen on synthetic data holds only for that assumed profile. Some other tier mixes win on
attention-weighted error only through extra capacity (more, coarser tokens), and mostly lose on attention-output
error. This repository is therefore a verified, closed hardware realisation and an honest measurement of what
the age-adaptive scheme costs and delivers, not a claim of better KV-cache quality.

## Layout

- `src/` Verilog (`project.v` wrapper, `kv_core.v` core, `kv_params.vh` parameters) and `config.json` (LibreLane settings, clock 20 ns, placement density 70).
- `test/` cocotb testbench, bit/cycle-accurate golden model (`kv_model.py`), small scoreboard helpers (`tbkit/`). Run with `make -C test` (RTL) or `make -C test -B GATES=yes` (gate level, after a GDS build).
- `docs/info.md` datasheet, `info.yaml` Tiny Tapeout metadata.

Built from the Tiny Tapeout Verilog template; the GitHub Actions workflows build the GDS, run precheck, the
gate-level test, the RTL tests and the docs build.
