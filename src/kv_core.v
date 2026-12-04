/*
 * Age-adaptive transformer KV cache core
 * SPDX-License-Identifier: Apache-2.0
 *
 * Age-ordered shift chain of token slots: rank 0 = newest.  Slots 0..N8-1 store 8-bit
 * elements, the next N4 store 4-bit, the last N2 store 2-bit.  A token crossing a tier
 * boundary keeps the top p bits of every element (floor quantisation, zero logic).
 * Read dequantisation restores the midpoint ({q,1,0..0}).  See docs/info.md for the
 * protocol; every output is a flop output.
 *
 * Timing structure (worst-corner ss/125C drives every choice here): all high-fanout
 * selects are registered one-hot signals (no binary select trees), the chain shift enable
 * is registered one cycle after the request and split into occupancy-gated groups, and
 * the read path is a 3-edge pipeline:
 *   E0 request sampled: rank (id->rank arithmetic) + element one-hot -> stage-0 regs
 *   E1 element select per slot (AND-OR on one-hot) + slot one-hot (rank<count)  -> stage-1 regs
 *   E2 slot select + dequant (+ DIAG value) -> registered outputs, uio_oe=FF
 * Storage arrays have no reset (host scrubs after power-up); only control state resets.
 */
`default_nettype none
`include "kv_params.vh"

module kv_core #(
    parameter DIM  = `KV_DIM,
    parameter N8   = `KV_N8,
    parameter N4   = `KV_N4,
    parameter N2   = `KV_N2,
    parameter AGEW = `KV_AGEW
) (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       ena,       // 1 whenever the design is powered
    input  wire [7:0] ui,        // {opcode[2:0], mode[1:0], valid, last, start}
    input  wire [7:0] din,       // uio_in: write data / read request
    output reg  [7:0] status,    // {evicted_ever, tip, full, empty, error, done, busy, ready}
    output reg  [7:0] dout,      // uio_out
    output reg        oe         // uio_oe (all 8 bits)
);

  // ---------------------------------------------------------------- constants
  function integer clog2(input integer v);
    integer i;
    begin
      clog2 = 0;
      for (i = 1; i < v; i = i * 2) clog2 = clog2 + 1;
    end
  endfunction

  localparam NT = N8 + N4 + N2;           // slots (tokens)
  localparam EL = 2 * DIM;                // elements per token (K then V)
  localparam LD = clog2(DIM);
  localparam PW = clog2(EL) + 1;          // element pointer 0..EL
  localparam CW = clog2(NT + 1);          // count 0..NT

  function integer pw(input integer i);   // element width of slot i
    pw = (i < N8) ? 8 : ((i < N8 + N4) ? 4 : 2);
  endfunction

  function integer off(input integer i);  // flat offset of slot i
    integer j;
    begin
      off = 0;
      for (j = 0; j < i; j = j + 1) off = off + EL * pw(j);
    end
  endfunction

  // shift-enable groups: consecutive slots (>=1) sharing one registered enable, <= 24 flop loads each (single-slot groups above that)
  localparam GLIM = 24;
  function integer grp(input integer i);          // group index of slot i (i >= 1)
    integer j, acc, g;
    begin
      g = 0; acc = 0;
      for (j = 1; j <= i; j = j + 1) begin
        if (acc > 0 && acc + EL * pw(j) > GLIM) begin g = g + 1; acc = 0; end
        acc = acc + EL * pw(j);
      end
      grp = g;
    end
  endfunction
  localparam NG = (NT > 1) ? grp(NT - 1) + 1 : 1;
  function integer gstart(input integer g);       // first slot of group g
    integer j;
    begin
      gstart = 1;
      for (j = NT - 1; j >= 1; j = j - 1) if (grp(j) == g) gstart = j;
    end
  endfunction

  // element-select groups: consecutive slots sharing one set of registered one-hot selects, <= 10 loads each
  localparam ELIM = 10;
  function integer egrp(input integer i);
    integer j, acc, g;
    begin
      g = 0; acc = 0;
      for (j = 0; j <= i; j = j + 1) begin
        if (acc > 0 && acc + pw(j) > ELIM) begin g = g + 1; acc = 0; end
        acc = acc + pw(j);
      end
      egrp = g;
    end
  endfunction
  localparam NEG = egrp(NT - 1) + 1;
  function integer estart(input integer g);       // first slot of element-select group g
    integer j;
    begin
      estart = 0;
      for (j = NT - 1; j >= 0; j = j - 1) if (egrp(j) == g) estart = j;
    end
  endfunction

  localparam TB = off(NT);

  // ---------------------------------------------------------------- reset (registered: fan-out friendly)
  reg rst_q;                                       // 1 = out of reset
  always @(posedge clk) rst_q <= rst_n;

  // ---------------------------------------------------------------- request capture (E0) and decode (E1)
  // Pins are only pre-decoded (1-2 gates) into registers: the input/output delay constraints plus the
  // flow's input buffers leave no room for state-dependent logic on pin paths.
  // Heavily loaded decode flags exist in three copies (_a plain, _q and ena, _r and rst_n).  `ena` is 1 whenever
  // the design is powered and rst_n=1 outside reset, so the copies are equal in operation; they are distinct
  // boolean functions only so that synthesis cannot merge them and every copy drives <= ~8 loads.
  wire [2:0] op    = ui[7:5];
  wire       vld   = ui[2];
  wire       ws_p  = vld & (op == 3'd1) &  ui[0];
  wire       cl_p  = vld & (op == 3'd4);
  reg        c_act, c_wc, c_rk, c_id, c_dg, c_bad, c_last;
  reg        c_ws_a, c_ws_q, c_ws_r, c_cl_a, c_cl_q, c_cl_r;
  reg [1:0]  c_mode;
  reg [7:0]  din_q;
  always @(posedge clk) begin
    c_act  <= vld & (op != 3'd0);
    c_ws_a <= ws_p;
    c_ws_q <= ws_p & ena;
    c_ws_r <= ws_p & rst_n;
    c_cl_a <= cl_p;
    c_cl_q <= cl_p & ena;
    c_cl_r <= cl_p & rst_n;
    c_wc   <= vld & (op == 3'd1) & ~ui[0];
    c_rk   <= vld & (op == 3'd2);
    c_id   <= vld & (op == 3'd3);
    c_dg   <= vld & (op == 3'd5);
    c_bad  <= vld & op[2] & op[1];
    c_last <= ui[1];
    c_mode <= ui[4:3];
    din_q  <= din;
  end
  wire       last  = c_last;
  wire [1:0] mode  = c_mode;

  reg v1, v2;                                      // read pipeline occupancy
  reg rdy_a, rdy_q, rdy_r;                         // registered: out of reset and no lookup in flight (three copies)
  wire blk   = c_act & ~rdy_a;
  wire ws_a  = c_ws_a & rdy_a;
  wire ws_q  = c_ws_q & rdy_q;
  wire ws_r  = c_ws_r & rdy_r;
  wire cl_a  = c_cl_a & rdy_a;
  wire cl_q  = c_cl_q & rdy_q;
  wire cl_r  = c_cl_r & rdy_r;
  wire wr_cont  = c_wc & rdy_a;
  wire is_rd = (c_rk | c_id) & rdy_q;
  wire is_dg = c_dg & rdy_q;
  wire bad_op = c_bad & rdy_q;
  wire launch = is_rd | is_dg;

  // ---------------------------------------------------------------- control state
  reg [CW-1:0]   count;
  reg [AGEW-1:0] tick;
  reg [PW-1:0]   ptr;
  reg            tip;
  reg [7:0]      evict_cnt;
  reg [5:0]      cause;
  reg            ever_q, empty_q, full_q, err_q, ready_q, busy_q;
  reg            clr_q;                            // CLEAR of evict counter, evicted-ever and error causes lands one edge later (unobservable: count=0 means no eviction can occur)

  // ---------------------------------------------------------------- write sequencing
  wire full_tok  = (ptr == EL);
  wire cont_ok   = wr_cont & tip & ~full_tok;
  wire at_last_el = (ptr == EL - 1);
  wire e_mal = (ws_a & (tip | last))
             | (wr_cont & ~tip)
             | (cont_ok & (last ^ at_last_el));
  wire e_ovf = wr_cont & tip & full_tok;

  wire cnt_full = (count == NT);
  wire ev_inc   = ws_q & cnt_full;
  reg  ev_q;                                       // eviction counted one edge later (unobservable: DIAG reads land >= 2 edges after decode)

  reg            tip_n;
  reg [PW-1:0]   ptr_n;
  always @* begin
    tip_n = tip; ptr_n = ptr;
    if (cl_a) begin
      tip_n = 1'b0; ptr_n = {PW{1'b0}};
    end else if (ws_a) begin
      tip_n = ~last;
      ptr_n = last ? {PW{1'b0}} : {{(PW-1){1'b0}}, 1'b1};
    end else if (wr_cont & tip) begin
      if (last) begin tip_n = 1'b0; ptr_n = {PW{1'b0}}; end
      else if (!full_tok) ptr_n = ptr + 1'b1;
    end
  end
  wire [CW-1:0]   count_n = cl_q ? {CW{1'b0}} : ((ws_q & ~cnt_full) ? count + 1'b1 : count);
  wire [AGEW-1:0] tick_n  = cl_r ? {AGEW{1'b0}} : (ws_r ? tick + 1'b1 : tick);

  // registered chain controls: element 0 and the shift happen one edge after the start byte
  localparam P0 = pw(0);
  reg [P0-1:0] wdata_q;
  reg          sh0_q;
  reg [NG-1:0] shg_q;
  always @(posedge clk) begin
    wdata_q <= din_q[7 -: P0];
    sh0_q   <= ws_r;
  end
  genvar gg;
  generate
    for (gg = 0; gg < NG; gg = gg + 1) begin : g_shq
      // occupancy-gated: slots above the old count hold no valid token, so shifting them is unobservable
      localparam GSI = gstart(gg);
      localparam [CW-1:0] GS = GSI[CW-1:0];
      always @(posedge clk) shg_q[gg] <= ws_r & (count >= GS);
    end
  endgenerate

  // ---------------------------------------------------------------- storage chain
  wire [TB-1:0] flat;
  genvar gi;
  generate
    for (gi = 0; gi < NT; gi = gi + 1) begin : g_slot
      localparam P = pw(gi);
      localparam W = EL * P;
      localparam O = off(gi);
      reg [W-1:0] s;
      assign flat[O +: W] = s;
      if (gi == 0) begin : g_head
        genvar e;
        always @(posedge clk) begin
          if (sh0_q) s[0 +: P] <= wdata_q;
        end
        for (e = 1; e < EL; e = e + 1) begin : g_el
          always @(posedge clk) begin
            if (cont_ok && (ptr == e)) s[e*P +: P] <= din_q[7 -: P];
          end
        end
      end else begin : g_body
        localparam PP = pw(gi - 1);
        localparam OP = off(gi - 1);
        genvar k;
        for (k = 0; k < EL; k = k + 1) begin : g_sh
          always @(posedge clk) begin
            if (shg_q[grp(gi)]) s[k*P +: P] <= flat[OP + k*PP + (PP - P) +: P];
          end
        end
      end
    end
  endgenerate

  // ---------------------------------------------------------------- read stage 0 (E0): pins -> regs
  wire [AGEW-1:0] rid   = tick + ~din_q[AGEW-1:0];            // (tick-1-id) mod 2^AGEW
  wire [3:0]      rid4, cnt4;
  assign rid4[AGEW-1:0] = rid;
  assign cnt4[CW-1:0]   = count;
  generate
    if (AGEW < 4) begin : g_rid_ext
      assign rid4[3:AGEW] = {(4-AGEW){1'b0}};
    end
    if (CW < 4) begin : g_cnt_ext
      assign cnt4[3:CW] = {(4-CW){1'b0}};
    end
  endgenerate
  wire elem_ok;
  generate
    if (LD >= 3) begin : g_eok_full
      assign elem_ok = 1'b1;
    end else begin : g_eok
      assign elem_ok = ~|din_q[6:4+LD];
    end
  endgenerate
  wire [LD:0] eidx_p = {din_q[7], din_q[4 +: LD]};

  reg [3:0]    rank_q;
  reg          pre_ok_q, p_dg, p_raw, p_bad;
  reg [2:0]    p_sel;
  reg [NEG*EL-1:0] esel_q;
  genvar ek, ej;
  generate
    for (ek = 0; ek < NEG; ek = ek + 1) begin : g_eselg
      localparam ESI = estart(ek);
      localparam [CW-1:0] ES = ESI[CW-1:0];
      for (ej = 0; ej < EL; ej = ej + 1) begin : g_esel
        localparam [LD:0] EJ = ej;
        // occupancy-gated (slot index < count): keeps the per-group registers distinct and the selects unobservable when unused
        always @(posedge clk) esel_q[ek*EL+ej] <= (eidx_p == EJ) & (count > ES);
      end
    end
  endgenerate
  always @(posedge clk) begin
    rank_q   <= c_id ? rid4 : din_q[3:0];
    pre_ok_q <= is_dg ? (din_q[2:0] != 3'd7) : (elem_ok & ~mode[1]);
    p_dg     <= is_dg;
    p_raw    <= mode[0];
    p_bad    <= mode[1];
    p_sel    <= din_q[2:0];
  end

  // ---------------------------------------------------------------- read stage 1 (E1)
  wire rk_ok   = (rank_q < cnt4);
  wire ok1     = p_dg ? pre_ok_q : (pre_ok_q & rk_ok);
  wire rd_go   = v1 & ~p_dg & pre_ok_q & rk_ok;
  reg          dgok_q, inv_q;
  reg [2:0]    dsel_q;
  always @(posedge clk) begin
    dgok_q <= v1 & p_dg & pre_ok_q;
    inv_q  <= v1 & ~p_bad & ~ok1;
    dsel_q <= p_sel;
  end

  wire [7:0] acc [0:NT];
  assign acc[0] = 8'h00;
  generate
    for (gi = 0; gi < NT; gi = gi + 1) begin : g_rd
      localparam P = pw(gi);
      localparam O = off(gi);
      localparam EG = egrp(gi);
      reg [P-1:0] m;
      reg         hd;                      // dequantised hit (8-bit tier: any hit)
      reg [P-1:0] mx;
      integer j;
      always @* begin
        mx = {P{1'b0}};
        for (j = 0; j < EL; j = j + 1) mx = mx | ({P{esel_q[EG*EL + j]}} & flat[O + j*P +: P]);
      end
      wire hit_n = rd_go & (rank_q == gi);
      always @(posedge clk) m <= mx;
      if (P == 8) begin : g_8
        always @(posedge clk) hd <= hit_n;
        assign acc[gi+1] = acc[gi] | ({8{hd}} & m);
      end else if (P == 4) begin : g_4
        reg hr;
        always @(posedge clk) begin hd <= hit_n & ~p_raw; hr <= hit_n & p_raw; end
        assign acc[gi+1] = acc[gi] | ({8{hd}} & {m, 4'b1000}) | ({8{hr}} & {4'b0000, m});
      end else begin : g_2
        reg hr;
        always @(posedge clk) begin hd <= hit_n & ~p_raw; hr <= hit_n & p_raw; end
        assign acc[gi+1] = acc[gi] | ({8{hd}} & {m, 6'b100000}) | ({8{hr}} & {6'b000000, m});
      end
    end
  endgenerate

  // ---------------------------------------------------------------- read stage 2 (E2): outputs
  reg [7:0] dg_v;
  always @* begin
    case (dsel_q)
      3'd0: dg_v = {{(8-CW){1'b0}}, count};
      3'd1: dg_v = {{(8-AGEW){1'b0}}, tick};
      3'd2: dg_v = evict_cnt;
      3'd3: dg_v = {2'b00, cause};
      3'd4: dg_v = {N8[3:0], N4[3:0]};
      3'd5: dg_v = {AGEW[3:0], NT[3:0]};
      3'd6: dg_v = {N2[3:0], DIM[3:0]};
      default: dg_v = 8'h00;
    endcase
  end
  wire [7:0] res_v = acc[NT] | (dgok_q ? dg_v : 8'h00);

  // ---------------------------------------------------------------- sequential control
  wire [5:0] cause_new = {e_ovf, blk, (inv_q & v2), e_mal, (is_rd & mode[1]), bad_op};
  wire [5:0] cause_n   = (clr_q ? 6'd0 : cause) | cause_new;

  always @(posedge clk) begin
    if (!rst_q) begin
      v1 <= 1'b0; v2 <= 1'b0;
      count <= {CW{1'b0}}; tick <= {AGEW{1'b0}}; ptr <= {PW{1'b0}}; tip <= 1'b0;
      evict_cnt <= 8'd0; cause <= 6'd0;
      clr_q <= 1'b0; ev_q <= 1'b0;
      ever_q <= 1'b0; empty_q <= 1'b1; full_q <= 1'b0; err_q <= 1'b0;
      ready_q <= 1'b1; busy_q <= 1'b0;
    end else begin
      clr_q <= cl_r;
      ev_q  <= ev_inc;
      v1 <= launch;
      v2 <= v1;
      count <= count_n; tick <= tick_n; ptr <= ptr_n; tip <= tip_n;
      cause <= cause_n;
      if (clr_q) evict_cnt <= 8'd0;
      else if (ev_q && evict_cnt != 8'hFF) evict_cnt <= evict_cnt + 8'd1;
      if (clr_q) ever_q <= 1'b0; else if (ev_q) ever_q <= 1'b1;
      empty_q <= (count == {CW{1'b0}});
      full_q  <= (count == NT);
      err_q   <= |cause;
      ready_q <= ~(launch | v1 | v2);
      busy_q  <= launch | v1;
    end
  end

  always @(posedge clk) begin
    rdy_a <= rst_n & ~(launch | v1);
    rdy_q <= rst_n & ena & ~(launch | v1);
    rdy_r <= ena & ~(launch | v1);
  end

  // response registers: reset straight from the pin so uio_oe drops with rst_n
  always @(posedge clk) begin
    if (!rst_n) begin
      dout <= 8'h00; oe <= 1'b0;
    end else begin
      dout <= v2 ? res_v : 8'h00;
      oe   <= v2;
    end
  end

  always @* begin
    status = {ever_q, tip, full_q, empty_q, err_q, oe, busy_q, ready_q};
  end

`ifdef KV_ASSERT
  // simulation-only invariants (RTL runs; not synthesised)
  always @(posedge clk) begin
    if (rst_n === 1'b1 && rst_q === 1'b1) begin
      if (count > NT) begin $display("KV_ASSERT count>NT"); $finish; end
      if (ptr > EL) begin $display("KV_ASSERT ptr>EL"); $finish; end
      if (v1 === 1'b1 && v2 === 1'b1) begin $display("KV_ASSERT pipeline overlap"); $finish; end
      if (!oe && dout !== 8'h00 && dout !== 8'hxx) begin $display("KV_ASSERT dout nonzero off-response"); $finish; end
    end
  end
`endif

endmodule
