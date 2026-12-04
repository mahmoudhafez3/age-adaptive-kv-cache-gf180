"""Bit-accurate, cycle-accurate golden model of kv_core / tt_um_age_adaptive_kvcache.

Contract: see docs/info.md and src/kv_core.v header.  step(inp) is called once per clock edge with
inp = {"ui": int8, "uio": int8} and returns the expected outputs AFTER that edge:
  status (uo_out), uio_out (None = unknown/X because unwritten storage was read), oe (uio_oe & 0xFF),
  plus internal state (count, tick, evict, ptr, cause) for RTL-only peeking.
Design parameters are read from src/kv_params.vh so any parameter set is checked by the same tests.
"""
import os
import re
from pathlib import Path

from tbkit import RefModel

ERR_OPCODE, ERR_MODE, ERR_MALFORMED, ERR_INVALID, ERR_BUSY, ERR_OVERFLOW = range(6)
ERR_NAMES = ["opcode", "mode", "malformed", "invalid_read", "busy", "overflow"]
OP_NOP, OP_WRITE, OP_READ_RANK, OP_READ_ID, OP_CLEAR, OP_DIAG = 0, 1, 2, 3, 4, 5


def load_params(path=None):
    p = Path(path) if path else Path(__file__).resolve().parent.parent / "src" / "kv_params.vh"
    txt = p.read_text()
    vals = {m.group(1): int(m.group(2)) for m in re.finditer(r"`define\s+KV_(\w+)\s+(\d+)\b", txt)}
    cfg = re.search(r'`define\s+KV_CONFIG\s+"(\w+)"', txt)
    return dict(DIM=vals["DIM"], N8=vals["N8"], N4=vals["N4"], N2=vals["N2"], AGEW=vals["AGEW"],
                CONFIG=cfg.group(1) if cfg else "?")


def deq(code, p):
    """dequantise a p-bit stored code to a byte (midpoint restore)."""
    if code is None:
        return None
    if p == 8:
        return code
    return (code << (8 - p)) | (1 << (7 - p))


class KVModel(RefModel):
    def __init__(self, params=None):
        P = params or load_params()
        self.P = P
        self.DIM, self.N8, self.N4, self.N2, self.AGEW = P["DIM"], P["N8"], P["N4"], P["N2"], P["AGEW"]
        self.NT = self.N8 + self.N4 + self.N2
        self.EL = 2 * self.DIM
        self.tiers = [8] * self.N8 + [4] * self.N4 + [2] * self.N2     # element bits per slot
        self.slots = [[None] * self.EL for _ in range(self.NT)]        # None = never written (X)
        self.events = []
        self.reset()

    # ------------------------------------------------------------------ reset (storage persists)
    def reset(self):
        self.count = 0
        self.tick = 0
        self.ptr = 0
        self.tip = 0
        self.evict = 0
        self.cause = 0
        self.ever = 0
        self.empty_q, self.full_q, self.err_q, self.ready_q, self.busy_q = 1, 0, 0, 1, 0
        self.s1 = None
        self.s2 = None
        self.dout = 0
        self.clr_pend = False
        self.ev_pend = False
        self.cap = None           # captured request (decoded one edge later; dropped by reset)
        self.oe = 0
        self.events = []

    def status(self):
        return (self.ever << 7) | (self.tip << 6) | (self.full_q << 5) | (self.empty_q << 4) | \
               (self.err_q << 3) | (self.oe << 2) | (self.busy_q << 1) | self.ready_q

    def snapshot(self):
        return dict(status=self.status(), uio_out=self.dout, oe=0xFF if self.oe else 0x00,
                    count=self.count, tick=self.tick, evict=self.evict, ptr=self.ptr, cause=self.cause)

    # ------------------------------------------------------------------ helpers
    def diag_value(self, sel):
        n8, n4, n2 = self.N8, self.N4, self.N2
        return {0: self.count, 1: self.tick, 2: self.evict, 3: self.cause,
                4: ((n8 & 15) << 4) | (n4 & 15), 5: ((self.AGEW & 15) << 4) | (self.NT & 15),
                6: ((n2 & 15) << 4) | (self.DIM & 15)}.get(sel, 0)

    def rank_of_id(self, idv):
        m = (1 << self.AGEW) - 1
        return (self.tick - 1 - (idv & m)) & m

    def _read_value(self, s2):
        r = s2["rank"]
        p = self.tiers[r]
        code = self.slots[r][s2["kv"] * self.DIM + s2["elem"]]
        if code is None:
            return None
        return code if s2["raw"] else deq(code, p)

    # ------------------------------------------------------------------ one clock edge
    def step(self, inp):
        # pins are captured into registers at this edge and decoded at the next one
        prev, self.cap = self.cap, (inp["ui"] & 0xFF, inp["uio"] & 0xFF)
        ui, uio = prev if prev is not None else (0, 0)
        clr, self.clr_pend = self.clr_pend, False      # CLEAR of evict/ever/cause lands one edge after its decode
        evp = self.ev_pend                              # eviction counter/evicted-ever land one edge after the start decode
        op, mode = (ui >> 5) & 7, (ui >> 3) & 3
        vld, last, start = (ui >> 2) & 1, (ui >> 1) & 1, ui & 1
        NT, EL, DIM = self.NT, self.EL, self.DIM
        ev = []
        busy = self.s1 is not None or self.s2 is not None
        act = bool(vld) and op != 0
        go, blk = act and not busy, act and busy
        is_wr, is_rd = go and op == OP_WRITE, go and op in (OP_READ_RANK, OP_READ_ID)
        is_cl, is_dg = go and op == OP_CLEAR, go and op == OP_DIAG
        bad_op = go and op >= 6
        launch = is_rd or is_dg
        self.clr_pend = is_cl

        # ---- write sequencing
        full_tok = self.ptr == EL
        wr_start = is_wr and bool(start)
        wr_cont = is_wr and not start
        cont_ok = wr_cont and bool(self.tip) and not full_tok
        we = wr_start or cont_ok
        wptr = 0 if start else self.ptr
        at_last = wptr == EL - 1
        e_mal = (wr_start and (bool(self.tip) or bool(last))) or (wr_cont and not self.tip) or \
                (cont_ok and (bool(last) != at_last))
        e_ovf = wr_cont and bool(self.tip) and full_tok
        cnt_full = self.count == NT
        ev_inc = wr_start and cnt_full
        self.ev_pend = ev_inc

        # ---- next control state
        tip_n, ptr_n, count_n, tick_n = self.tip, self.ptr, self.count, self.tick
        if is_cl:
            tip_n = ptr_n = count_n = tick_n = 0
            ev.append("clear")
        elif wr_start:
            tip_n = 0 if last else 1
            ptr_n = 0 if last else 1
            if not cnt_full:
                count_n = self.count + 1
            tick_n = (self.tick + 1) & ((1 << self.AGEW) - 1)
            if tick_n == 0:
                ev.append("tick_wrap")
        elif wr_cont and self.tip:
            if last:
                tip_n, ptr_n = 0, 0
            elif not full_tok:
                ptr_n = self.ptr + 1

        # ---- read pipeline stage 1 -> 2 (uses pre-edge count/tick)
        s2_new = None
        e_inv = False
        if self.s1 is not None:
            s1 = self.s1
            if s1["dg"]:
                ok1 = (s1["idx"] & 7) != 7
                rank = 0
            else:
                rank = self.rank_of_id(s1["idx"]) if s1["id"] else s1["idx"]
                ok1 = rank < self.count and s1["elem"] < DIM and not s1["bad"]
            inv = (not s1["bad"]) and not ok1
            s2_new = dict(inv=inv, ok=ok1, dg=s1["dg"], raw=s1["raw"], kv=s1["kv"], rank=rank,
                          elem=s1["elem"] & (DIM - 1) if s1["elem"] < DIM else 0, sel=s1["idx"] & 7)
            if s1["id"]:
                ev.append("id_read")
                if not ok1 and not s1["bad"]:
                    ev.append("id_stale")
            if ok1 and not s1["dg"]:
                p = self.tiers[rank]
                ev.append(f"rd_p{p}" + ("_raw" if s1["raw"] else ""))
                first = rank == 0 or self.tiers[rank - 1] != p
                lastr = rank == NT - 1 or self.tiers[rank + 1] != p
                if first:
                    ev.append(f"rd_p{p}_first")
                if lastr:
                    ev.append(f"rd_p{p}_last")
                if first and rank > 0:
                    ev.append(f"cross_{self.tiers[rank-1]}to{p}")
            if s1["bad"]:
                ev.append("rd_badmode")
            if not ok1 and not s1["dg"] and not s1["bad"]:
                ev.append("rd_invalid_elem" if rank < self.count else "rd_invalid_rank")
            if s1["dg"]:
                ev.append(f"diag{s1['idx'] & 7}")

        # ---- stage 2 -> output register
        new_oe, new_dout = 0, 0
        if self.s2 is not None:
            s2 = self.s2
            if not s2["ok"]:
                res = 0
            elif s2["dg"]:
                res = self.diag_value(s2["sel"])
            else:
                res = self._read_value(s2)
            new_oe, new_dout = 1, res
            e_inv = s2["inv"]
            ev.append("response")

        # ---- error causes
        cause_new = 0
        for bit, cond in ((ERR_OVERFLOW, e_ovf), (ERR_BUSY, blk), (ERR_INVALID, e_inv),
                          (ERR_MALFORMED, e_mal), (ERR_MODE, is_rd and bool(mode & 2)),
                          (ERR_OPCODE, bad_op)):
            if cond:
                cause_new |= 1 << bit
                ev.append(f"err_{ERR_NAMES[bit]}")
        cause_n = (0 if clr else self.cause) | cause_new

        # ---- storage update (only on accepted write start / element write)
        if wr_start:
            if cnt_full:
                ev.append("evict")
                ev.append(f"evict_from_p{self.tiers[-1]}")
            for i in range(NT - 1, 0, -1):
                sh = self.tiers[i - 1] - self.tiers[i]
                self.slots[i] = [None if c is None else c >> sh for c in self.slots[i - 1]]
                if sh > 0 and any(c is not None for c in self.slots[i - 1]):
                    ev.append(f"downgrade_{self.tiers[i-1]}to{self.tiers[i]}")
            ev.append("token_start")
        if we:
            self.slots[0][wptr] = uio >> (8 - self.tiers[0])

        # ---- commit state
        if clr:
            self.evict, self.ever = 0, 0
        elif evp:
            self.ever = 1
            if self.evict != 255:
                self.evict += 1
        self.empty_q = int(self.count == 0)        # status flags are registered from the (pre-edge) state: one clock of lag
        self.full_q = int(self.count == NT)
        self.err_q = int(self.cause != 0)
        self.count, self.tick, self.ptr, self.tip = count_n, tick_n, ptr_n, tip_n
        self.cause = cause_n
        self.ready_q = int(not (launch or self.s1 is not None or self.s2 is not None))
        self.busy_q = int(launch or self.s1 is not None)
        self.dout, self.oe = new_dout, new_oe
        self.s2 = s2_new
        self.s1 = None
        if launch:
            self.s1 = dict(id=(op == OP_READ_ID), dg=is_dg, raw=bool(mode & 1), bad=is_rd and bool(mode & 2),
                           kv=(uio >> 7) & 1, elem=(uio >> 4) & 7, idx=uio & 15)
            ev.append("req_diag" if is_dg else "req_read")
        if is_wr:
            ev.append("wr_start" if wr_start else "wr_cont")
            if we and last and not e_mal:
                ev.append("token_done")
        self.events = ev
        return self.snapshot()
