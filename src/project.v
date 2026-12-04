/*
 * Copyright (c) 2026 mahmoudhafez3
 * SPDX-License-Identifier: Apache-2.0
 *
 * Age-adaptive transformer KV cache (top-level wrapper only).
 *   ui_in[7:5] opcode, [4:3] mode, [2] valid, [1] last, [0] start
 *   uio[7:0]   write data / read request in, read data out (uio_oe = FF only in the response cycle)
 *   uo_out     {evicted_ever, token_in_progress, full, empty, error, done, busy, ready}
 */
`default_nettype none

module tt_um_age_adaptive_kvcache (
    input  wire [7:0] ui_in,
    output wire [7:0] uo_out,
    input  wire [7:0] uio_in,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe,
    input  wire       ena,
    input  wire       clk,
    input  wire       rst_n
);

  wire [7:0] status;
  wire [7:0] rdata;
  wire       oe;

  kv_core u_core (
      .ena(ena),
      .clk(clk), .rst_n(rst_n),
      .ui(ui_in), .din(uio_in),
      .status(status), .dout(rdata), .oe(oe)
  );

  assign uo_out  = status;
  assign uio_out = rdata;
  assign uio_oe  = {8{oe}};

  wire _unused = &{1'b0};

endmodule
