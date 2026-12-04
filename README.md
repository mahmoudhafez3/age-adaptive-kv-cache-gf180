![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg) ![](../../workflows/fpga/badge.svg)

# Age-Adaptive Transformer KV Cache (GF180MCU, Tiny Tapeout)

A small key/value cache for transformer attention that stores recent tokens at high precision and older tokens
at progressively lower precision, within a fixed register budget. It has an 8-bit pin interface, a 4-cycle
lookup and fits in a single 1x1 Tiny Tapeout tile on GF180MCU. Top module: `tt_um_age_adaptive_kvcache`.

## How it works

- Tokens live in an age-ordered shift chain; rank 0 is the newest. The first `N8` slots hold 8-bit elements, the next `N4` hold 4-bit elements and the last `N2` hold 2-bit elements.
- Age is positional, so there is no per-token metadata. Inserting a token shifts every token one rank older; the oldest token is evicted.
- A token crossing a tier boundary keeps only the top bits of each element (plain wiring, no logic). Reads dequantise by restoring the midpoint; a raw-code mode returns the stored bits.
- Operations: WRITE (one byte per element, K then V), READ_RANK, READ_ID, CLEAR and DIAG.
- A lookup takes 4 cycles; `done` marks the single response cycle in which `uio_out` is valid.

## Parameters

`src/kv_params.vh` sets `KV_DIM`, `KV_N8`, `KV_N4`, `KV_N2` and `KV_AGEW`. The default is 1/2/3 slots at 8/4/2 bits
with `KV_DIM` 4: 6 tokens, 176 data bits. Setting `KV_N8 = KV_N2 = 0` gives a uniform 4-bit cache from the same RTL.

## Interface

Opcode, mode and handshake bits on `ui_in`, a shared data bus on `uio`, and status flags on `uo_out`
(ready, busy, done, error, empty, full, token-in-progress, evicted-ever). The full pin table and protocol are in
[docs/info.md](docs/info.md).

## Physical implementation

| item | value |
|---|---|
| process / tile | GF180MCU, 1x1 tile |
| clock | 20 ns (50 MHz) |
| logic area after CTS (A_logic) | 38,789 um2 |
| logic area / die area (Ugross) | 0.696 (die 55,712 um2) |
| setup slack, worst corner (ss, 125 C) | +0.63 ns |
| hold slack | +0.22 ns |
| DRC / LVS / antenna violations | 0 / 0 / 0 |
| global-routing overflow | 0 |

Flow: LibreLane 3.0.14 through the Tiny Tapeout GitHub Actions (GDS, precheck, gate-level test).

## Verification

cocotb tests run a bit- and cycle-accurate golden model (`test/kv_model.py`) in lockstep with the design, plus
directed and seeded random tests and functional-coverage closure: 15 tests, 59 coverage bins. The same tests
pass on the gate-level netlist. Run them with `make -C test` (RTL) or `make -C test -B GATES=yes` (gate level,
after a GDS build).

## Design notes

The newest (8-bit) slot is exact; older slots trade accuracy for capacity. With real attention weights the 2-bit
slots contribute the largest share of the error per unit of attention, so the tier sizes are parameters and a
uniform 4-bit cache can be built from the same RTL for comparison. In measurements on SmolLM-135M and
Qwen2.5-0.5B key/value data, 8-bit plus 4-bit mixes gave roughly 0.5-12% lower attention-output error than
equal-bit uniform 4-bit under per-layer max scaling; with the default 8/4/2 mix and percentile or per-channel
scaling, uniform 4-bit had lower error.

## References

- Z. Liu et al., KIVI: A Tuning-Free Asymmetric 2bit Quantization for KV Cache, ICML 2024: https://proceedings.mlr.press/v235/liu24bz.html
- Z. Zhang et al., H2O: Heavy-Hitter Oracle for Efficient Generative Inference of Large Language Models, NeurIPS 2023: https://github.com/FMInference/H2O

## Layout

`src/` Verilog and LibreLane `config.json`; `test/` cocotb testbench and golden model; `docs/info.md` datasheet; `info.yaml` Tiny Tapeout metadata. Built from the Tiny Tapeout Verilog template. License: Apache-2.0 (see LICENSE).
