// Design parameters: default configuration (176 data bits, 6 tokens).
// DIM must be 4 or 8 (power of two); N8+N4+N2 >= 1; N8 may be 0 only for uniform 4-bit builds.
`ifndef KV_PARAMS_VH
`define KV_PARAMS_VH
`define KV_CONFIG "F"
`define KV_DIM  4
`define KV_N8   1
`define KV_N4   2
`define KV_N2   3
`define KV_AGEW 3
`endif
