# SPDX-License-Identifier: Apache-2.0
# Age-adaptive KV cache: cocotb tests.
# tbkit Scoreboard runs the bit/cycle-accurate model (kv_model.py) in lockstep with the DUT every
# clock; directed tests additionally check data against an independent host-side shadow (so a
# model bug cannot hide an RTL bug).  Parameters come from src/kv_params.vh (sweep-aware).
import cocotb
from cocotb.triggers import ClockCycles, FallingEdge

from tbkit import (GATES, Coverage, Scoreboard, apply_reset, make_rng, sig_int, start_clock)
from kv_model import (KVModel, load_params, deq, ERR_NAMES, OP_NOP, OP_WRITE, OP_READ_RANK,
                      OP_READ_ID, OP_CLEAR, OP_DIAG)

P = load_params()
DIM, N8, N4, N2, AGEW = P["DIM"], P["N8"], P["N4"], P["N2"], P["AGEW"]
NT, EL = N8 + N4 + N2, 2 * DIM
TIERS = [8] * N8 + [4] * N4 + [2] * N2
WRAP = 1 << AGEW
PRESENT = sorted(set(TIERS), reverse=True)
PAIRS = sorted({(TIERS[i - 1], TIERS[i]) for i in range(1, NT) if TIERS[i - 1] != TIERS[i]}, reverse=True)

# ---------------------------------------------------------------- coverage bins
_bins = ["rst_under_load", "tick_wrap", "evict", "evict_sat", "full", "clear_nonempty", "tip_set",
         "id_read", "id_stale", "id_reuse_after_wrap", "rd_invalid_rank",
         "rd_badmode", "response", "req_diag", "busy_resp_ok", "bus_oe_one_cycle"]
_bins += [f"err_{n}" for n in ERR_NAMES]
_bins += [f"diag{i}" for i in range(7)]
for p in PRESENT:
    _bins += [f"rd_p{p}", f"rd_p{p}_raw", f"rd_p{p}_first", f"rd_p{p}_last"]
    _bins += [f"extrema_p{p}_{v:02x}" for v in (0x80, 0x7F, 0x00, 0xFF)]
for a, b in PAIRS:
    _bins += [f"cross_{a}to{b}", f"downgrade_{a}to{b}"]
_bins.append(f"evict_from_p{TIERS[-1]}")
if DIM < 8:
    _bins.append("rd_invalid_elem")
if WRAP <= NT:
    _bins.append("id_alias")
COV = Coverage(_bins)

IDLE = dict(ui=0, uio=0)
LAT = 3        # idle cycles between a request cycle and the cycle in which done is visible


def U(op, mode=0, valid=1, last=0, start=0):
    return (op << 5) | (mode << 3) | (valid << 2) | (last << 1) | start


def exp_val(v, p, raw=False):
    code = v >> (8 - p)
    return code if raw else deq(code, p)


def tokvals(n):
    return [((n * 37 + i * 53 + 11) ^ (n << 3)) & 0xFF for i in range(EL)]


class Env:
    def __init__(self, dut):
        self.dut = dut
        self.model = KVModel(P)
        self.oe_seen = False
        self.prev_oe_cycles = 0
        self.prev_count = 0
        self.shadow = []          # newest first: list of (seq, vals)
        self.seq = 0
        self.ops = 0
        self.sb = Scoreboard(dut, self.model, self.drive, self.sample, self.invariants, self.on_step)

    # ---- pin level
    def drive(self, inp):
        if self.oe_seen:   # bus contention rule: host must not drive uio_in / issue uio-dependent ops
            op, v = (inp["ui"] >> 5) & 7, (inp["ui"] >> 2) & 1
            assert inp["uio"] == 0 and (not v or op in (OP_NOP, OP_CLEAR)), \
                f"host drives bus during response cycle: {inp}"
        self.dut.ui_in.value = inp["ui"] & 0xFF
        self.dut.uio_in.value = inp["uio"] & 0xFF

    def sample(self):
        d = self.dut
        oe = sig_int(d.uio_oe)
        assert oe in (0x00, 0xFF), f"uio_oe={oe} (X or partial)"
        st = sig_int(d.uo_out)
        assert st is not None, "uo_out has X/Z"
        uo = sig_int(d.uio_out)
        if oe == 0:
            assert uo == 0, f"uio_out must be 0 when not responding, got {uo}"
        out = dict(status=st, uio_out=uo, oe=oe, count=None, tick=None, evict=None, ptr=None, cause=None)
        if not GATES:
            c = d.user_project.u_core
            out.update(count=sig_int(c.count), tick=sig_int(c.tick), evict=sig_int(c.evict_cnt),
                       ptr=sig_int(c.ptr), cause=sig_int(c.cause))
        return out

    def invariants(self, got, exp):
        if got["uio_out"] is None:
            assert exp["uio_out"] is None, "DUT drives X on read data but model expects a value"
        assert (got["oe"] == 0xFF) == bool((got["status"] >> 2) & 1), "done/uio_oe mismatch"
        if got["oe"] == 0xFF:
            assert not self.oe_seen, "uio_oe high for more than one cycle"
            COV.hit("bus_oe_one_cycle")
        self.oe_seen = got["oe"] == 0xFF
        assert (got["status"] & 1) == 0 or not (got["status"] & 6), "ready with busy/done"
        if got["count"] is not None:
            assert got["count"] <= NT and got["ptr"] <= EL

    def on_step(self, inp, exp):
        for e in self.model.events:
            if e in COV.bins:
                COV.hit(e)
        if exp["count"] == NT:
            COV.hit("full")
        if "clear" in self.model.events and self.prev_count > 0:
            COV.hit("clear_nonempty")
        if exp["status"] & 0x40:
            COV.hit("tip_set")
        self.prev_count = exp["count"]

    async def cyc(self, ui=0, uio=0):
        return await self.sb.cycle(dict(ui=ui, uio=uio))

    async def idle(self, n=1):
        for _ in range(n):
            await self.cyc()

    # ---- protocol level
    async def wr_bytes(self, items):
        """items: (byte, start, last) tuples, one per cycle."""
        for b, s, l in items:
            await self.cyc(U(OP_WRITE, start=s, last=l), b)
        self.ops += 1

    async def token(self, vals=None, shadow=True):
        vals = vals if vals is not None else tokvals(self.seq)
        await self.wr_bytes([(v, int(i == 0), int(i == EL - 1)) for i, v in enumerate(vals)])
        if shadow:
            self.shadow.insert(0, (self.seq, list(vals)))
            del self.shadow[NT:]
        self.seq += 1

    async def request(self, op, uio, mode=0):
        """issue one read/diag request and wait for the LAT-cycle response; returns data byte."""
        await self.cyc(U(op, mode=mode), uio)
        for _ in range(LAT - 1):
            await self.cyc()
        got = await self.cyc()
        assert got["oe"] == 0xFF and (got["status"] >> 2) & 1, f"no response {LAT} cycles after request"
        data = got["uio_out"]
        await self.cyc()              # response cycle: host leaves the bus (drives idle/0)
        self.ops += 1
        return data

    async def read_rank(self, rank, kv=0, elem=0, raw=False):
        return await self.request(OP_READ_RANK, (kv << 7) | (elem << 4) | (rank & 15), int(raw))

    async def read_id(self, tid, kv=0, elem=0, raw=False):
        return await self.request(OP_READ_ID, (kv << 7) | (elem << 4) | (tid & 15), int(raw))

    async def diag(self, sel):
        return await self.request(OP_DIAG, sel)

    async def clear(self):
        await self.cyc(U(OP_CLEAR))
        self.shadow.clear()
        self.seq = 0
        self.ops += 1

    async def settle(self):
        await self.idle(LAT + 2)

    async def scrub(self):
        """host power-up routine: storage has no reset, so push NT+1 zero tokens, then CLEAR."""
        for _ in range(NT + 1):
            await self.token([0] * EL, shadow=False)
        await self.clear()
        await self.idle(1)
        self.shadow.clear()
        self.seq = 0

    async def check_shadow(self, raws=(False, True), elems=None):
        for rank, (seq, vals) in enumerate(self.shadow):
            p = TIERS[rank]
            for kv in (0, 1):
                for e in (elems if elems is not None else range(DIM)):
                    for raw in raws:
                        got = await self.read_rank(rank, kv, e, raw)
                        want = exp_val(vals[kv * DIM + e], p, raw)
                        assert got == want, (f"rank {rank} kv {kv} elem {e} raw {raw}: got {got} want {want} "
                                             f"(token vals {vals[kv*DIM+e]:#x}, p={p})")


async def setup(dut, label, scrub=True):
    await start_clock(dut)
    await apply_reset(dut, {"ui_in": 0, "uio_in": 0})
    env = Env(dut)
    env.sb.aligned = True            # apply_reset leaves us on a falling edge
    dut._log.info(f"== {label} == config {P['CONFIG']} DIM={DIM} tiers={N8}/{N4}/{N2} AGEW={AGEW}")
    if scrub:
        await env.scrub()
    return env


# ====================================================================== tests
@cocotb.test()
async def test_reset_values(dut):
    await start_clock(dut)
    dut.ena.value = 1
    dut.ui_in.value = 0xFF          # hammer inputs during reset
    dut.uio_in.value = 0xFF
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 4)
    await FallingEdge(dut.clk)
    assert sig_int(dut.uo_out) == 0x11, f"reset status {sig_int(dut.uo_out)}"   # ready + empty
    assert sig_int(dut.uio_out) == 0 and sig_int(dut.uio_oe) == 0
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    await ClockCycles(dut.clk, 2)


@cocotb.test()
async def test_basic_rw(dut):
    env = await setup(dut, "basic write/read")
    await env.token(tokvals(1))
    for kv in (0, 1):
        for e in range(DIM):
            got = await env.read_rank(0, kv, e)
            want = exp_val(env.shadow[0][1][kv * DIM + e], TIERS[0])
            assert got == want
    await env.token(tokvals(2))
    await env.check_shadow(raws=(False,), elems=[0, DIM - 1])
    assert await env.diag(0) == 2 and await env.diag(1) == 2 % WRAP


@cocotb.test()
async def test_tier_boundaries(dut):
    """every token crosses every tier boundary; all ranks/elements, dequantised and raw."""
    env = await setup(dut, "tier boundaries")
    for n in range(NT + 2):
        await env.token(tokvals(n + 100))
        await env.check_shadow(raws=(False, True) if n in (0, NT - 1, NT) else (False,),
                               elems=None if n in (0, NT - 1, NT) else [0, DIM - 1])
    assert env.model.slots is not None


@cocotb.test()
async def test_signed_extrema(dut):
    env = await setup(dut, "signed extrema through all tiers")
    ext = [0x80, 0x7F, 0x00, 0xFF]
    for t in range(NT + 4):
        await env.token([ext[(i + t) % 4] for i in range(EL)])
        for rank, (seq, vals) in enumerate(env.shadow):
            p = TIERS[rank]
            for kv in (0, 1):
                for e in range(DIM):
                    got = await env.read_rank(rank, kv, e)
                    v = vals[kv * DIM + e]
                    assert got == exp_val(v, p), f"extrema {v:#x} p={p}: {got:#x}"
                    COV.hit(f"extrema_p{p}_{v:02x}")
    # spot-check the analytic values (independent of exp_val)
    assert exp_val(0x80, 4) == 0x88 and exp_val(0x7F, 4) == 0x78 and exp_val(0xFF, 4) == 0xF8
    assert exp_val(0x7F, 2) == 0x60 and exp_val(0x00, 2) == 0x20 and exp_val(0xFF, 2) == 0xE0


@cocotb.test()
async def test_age_wrap_and_id_aliasing(dut):
    env = await setup(dut, "age wrap / ID aliasing / overwrite after wrap")
    n_tok = 2 * WRAP + 3
    for n in range(n_tok):
        vals = tokvals(n + 500)
        vals[0] = (n * 17 + 5) & 0xFF            # unique-ish marker in K0
        await env.token(vals)
        if n >= WRAP and n % 2 == 0 or n == n_tok - 1:
            tick = n + 1
            for tid in range(WRAP):
                # expected: newest live token whose id (seq mod WRAP) matches
                match = [(r, s) for r, (s, v) in enumerate(env.shadow) if s % WRAP == tid]
                got = await env.read_id(tid | (WRAP if AGEW < 4 else 0))   # upper index bits ignored
                if match:
                    r, s = match[0]
                    want = exp_val(env.shadow[r][1][0], TIERS[r])
                    assert got == want, f"ID {tid} @tick {tick}: got {got:#x} want {want:#x} (rank {r})"
                    if s >= WRAP:
                        COV.hit("id_reuse_after_wrap")
                        if WRAP <= NT:
                            COV.hit("id_alias")
                else:
                    assert got == 0, f"stale ID {tid} must read 0, got {got:#x}"
    assert await env.diag(1) == n_tok % WRAP
    cause = await env.diag(3)
    assert (cause == 0) == (WRAP <= NT), f"cause={cause:#x}"      # stale IDs only detectable if WRAP > NT


@cocotb.test()
async def test_full_empty_evict_counter(dut):
    env = await setup(dut, "full/empty/evict counter")
    assert await env.diag(0) == 0 and await env.diag(2) == 0
    for n in range(NT):
        await env.token(tokvals(n))
        assert await env.diag(0) == n + 1
    assert await env.diag(2) == 0
    await env.token(tokvals(99))                     # first eviction
    assert await env.diag(0) == NT and await env.diag(2) == 1
    for n in range(260):
        await env.token(tokvals(n + 200), shadow=False)
    assert await env.diag(2) == 255                  # saturated
    COV.hit("evict_sat")
    await env.clear()
    assert await env.diag(0) == 0 and await env.diag(2) == 0 and await env.diag(1) == 0
    await env.idle(2)
    assert await env.read_rank(0) == 0               # empty: invalid read returns 0
    assert await env.diag(3) == (1 << 3)


@cocotb.test()
async def test_malformed_writes(dut):
    env = await setup(dut, "malformed write sequences")
    W = lambda b, s=0, l=0: (b, s, l)

    async def cause_and_clear():
        c = await env.diag(3)
        await env.clear()
        await env.idle(1)
        return c

    # (a) element without start
    await env.wr_bytes([W(0x11)])
    assert await env.diag(0) == 0
    assert await cause_and_clear() == 1 << 2
    # (b) early last
    await env.wr_bytes([W(1, 1), W(2), W(3, 0, 1)])
    assert await env.diag(0) == 1
    assert await cause_and_clear() == 1 << 2
    # (c) full token without last, then an extra byte (overflow), then terminating last
    await env.wr_bytes([W(i, int(i == 0)) for i in range(EL)])
    c1 = await env.diag(3)
    assert c1 == 1 << 2
    await env.wr_bytes([W(0xEE)])
    assert await env.diag(3) == (1 << 2) | (1 << 5)
    await env.wr_bytes([W(0xEF, 0, 1)])
    await env.clear(); await env.idle(1)
    # (d) start while token in progress
    await env.wr_bytes([W(1, 1), W(2), W(3, 1)])
    assert await env.diag(0) == 2
    assert await cause_and_clear() == 1 << 2
    # (e) start together with last
    await env.wr_bytes([W(7, 1, 1)])
    assert await env.diag(0) == 1
    assert await cause_and_clear() == 1 << 2
    # (f) clean write after all that is accepted without error
    await env.token(tokvals(3))
    assert await env.diag(3) == 0
    assert await env.read_rank(0, 0, 1) == exp_val(env.shadow[0][1][1], TIERS[0])
    # (g) partial in-progress token is readable (rank 0 returns current bytes)
    await env.wr_bytes([W(0x5A, 1), W(0xA5)])
    assert await env.read_rank(0, 0, 0) == exp_val(0x5A, TIERS[0])
    assert await env.read_rank(0, 0, 1) == exp_val(0xA5, TIERS[0])
    await env.wr_bytes([W(0, 0, 1)])      # early last -> malformed, ends token
    await env.clear()


@cocotb.test()
async def test_illegal_opcode_mode(dut):
    env = await setup(dut, "illegal opcode / mode")
    await env.token(tokvals(5))
    for op in (6, 7):
        await env.cyc(U(op), 0x55)
        await env.settle()
    assert await env.diag(3) == 1
    await env.clear(); await env.idle(1)
    await env.cyc(U(6, valid=0), 0)                 # valid=0: ignored
    await env.cyc(U(OP_WRITE, valid=0, start=1), 0x33)
    await env.settle()
    assert await env.diag(3) == 0 and await env.diag(0) == 0
    await env.token(tokvals(6))
    for m in (2, 3):                                 # reserved mode: error, but a (zero) response is still produced
        for op in (OP_READ_RANK, OP_READ_ID):
            got = await env.request(op, 0, mode=m)
            assert got == 0
    assert await env.diag(3) == 1 << 1
    await env.clear(); await env.idle(1)
    await env.cyc(U(OP_WRITE, mode=3, start=1), 0x44)  # mode ignored on write
    assert await env.diag(3) == 0


@cocotb.test()
async def test_busy_request(dut):
    env = await setup(dut, "busy requests")
    await env.token(tokvals(8)); await env.token(tokvals(9))
    # read in flight, second request at t+1 and t+2: both rejected with E_BUSY, first completes correctly
    await env.cyc(U(OP_READ_RANK), (0 << 7) | (1 << 4) | 1)
    await env.cyc(U(OP_READ_RANK), 0)
    await env.cyc(U(OP_WRITE, start=1), 0x77)           # write also blocked (E_BUSY)
    got = await env.cyc()
    assert got["oe"] == 0xFF
    want = exp_val(env.shadow[1][1][1], TIERS[1])
    assert got["uio_out"] == want, f"busy-protected read data {got['uio_out']} vs {want}"
    COV.hit("busy_resp_ok")
    await env.cyc()
    await env.settle()
    assert await env.diag(3) == 1 << 4
    assert await env.diag(0) == 2              # blocked write did not insert a token
    # CLEAR during busy is also rejected
    await env.cyc(U(OP_DIAG), 0)
    await env.cyc(U(OP_CLEAR))
    await env.cyc(U(OP_CLEAR))
    await env.cyc(); await env.settle()
    assert await env.diag(0) == 2


@cocotb.test()
async def test_stale_invalid_reads(dut):
    env = await setup(dut, "stale / invalid reads")
    for n in range(3):
        await env.token(tokvals(n + 40))
    for r in range(3, 16):
        assert await env.read_rank(r) == 0
    assert await env.diag(3) == 1 << 3
    await env.clear(); await env.idle(1)
    await env.token(tokvals(1))
    assert await env.diag(3) == 0
    if DIM == 4:
        for e in range(4, 8):
            assert await env.read_rank(0, 0, e) == 0
            assert await env.read_rank(0, 1, e) == 0
        assert await env.diag(3) == 1 << 3
    assert await env.diag(7) == 0                     # undefined DIAG selector
    assert await env.diag(3) & (1 << 3)
    # rank >= NT, and ID reads of never-inserted IDs
    assert await env.read_rank(NT) == 0 and await env.read_rank(15, 1, 3) == 0
    m = env.model
    live = {(m.tick - 1 - r) % WRAP for r in range(m.count)}
    dead = [i for i in range(WRAP) if i not in live]
    for i in dead[:2]:
        assert await env.read_id(i) == 0
    # evicted token: push NT more, original rank is gone
    for n in range(NT):
        await env.token(tokvals(n + 77))
    assert await env.read_rank(NT) == 0


@cocotb.test()
async def test_diag_selectors(dut):
    env = await setup(dut, "DIAG")
    for i in range(3):
        await env.token(tokvals(i))
    assert await env.diag(0) == 3
    assert await env.diag(1) == 3 % WRAP
    assert await env.diag(2) == 0
    assert await env.diag(3) == 0
    assert await env.diag(4) == ((N8 & 15) << 4) | (N4 & 15)
    assert await env.diag(5) == ((AGEW & 15) << 4) | (NT & 15)
    assert await env.diag(6) == ((N2 & 15) << 4) | (DIM & 15)
    assert await env.diag(7) == 0
    await env.cyc(U(OP_DIAG, mode=3), 0)             # mode ignored for DIAG
    await env.idle(LAT - 1); got = await env.cyc(); assert got["uio_out"] == 3
    await env.cyc()


@cocotb.test()
async def test_reset_under_load(dut):
    env = await setup(dut, "reset under load")
    for n in range(NT + 2):
        await env.token(tokvals(n))
    await env.wr_bytes([(1, 1, 0), (2, 0, 0)])            # token in progress
    await env.cyc(U(OP_READ_RANK), 0)                      # read in flight
    await env.cyc()
    dut.rst_n.value = 0
    dut.ui_in.value = U(OP_WRITE, start=1, last=1)
    dut.uio_in.value = 0xFF
    for _ in range(3):
        await FallingEdge(dut.clk)
        assert sig_int(dut.uio_oe) == 0, "uio_oe must be 0 during reset"
    assert sig_int(dut.uo_out) == 0x11 and sig_int(dut.uio_out) == 0
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 1
    env.model.reset()                                       # storage persists across reset (no storage reset)
    env.sb.aligned = True
    env.oe_seen = False
    env.shadow.clear()
    COV.hit("rst_under_load")
    await env.idle(2)
    assert await env.diag(0) == 0 and await env.diag(3) == 0
    assert await env.read_rank(0) == 0
    await env.token(tokvals(1))
    assert await env.read_rank(0, 0, 0) == exp_val(env.shadow[0][1][0], TIERS[0])
    # reset in the response cycle: drops the response cleanly
    await env.cyc(U(OP_READ_RANK), 0); await env.idle(LAT)
    dut.rst_n.value = 0
    await FallingEdge(dut.clk); await FallingEdge(dut.clk)
    assert sig_int(dut.uio_oe) == 0
    dut.rst_n.value = 1
    env.model.reset(); env.sb.aligned = True; env.oe_seen = False
    await env.idle(2)


@cocotb.test()
async def test_bus_contention_checks(dut):
    """uio_oe is 0 except exactly the response cycle; host never drives in that cycle; never X."""
    env = await setup(dut, "bus contention")
    for n in range(NT):
        await env.token(tokvals(n))
    responses = 0
    oe_cycles = 0
    rng = make_rng(dut, 9)
    for i in range(60):
        await env.cyc(U(OP_READ_RANK), (rng.randrange(2) << 7) | (rng.randrange(DIM) << 4) | rng.randrange(NT))
        await env.idle(LAT - 1)
        g = await env.cyc()
        oe_cycles += int(g["oe"] == 0xFF); responses += 1
        g = await env.cyc()                    # host idle in the response cycle
        assert g["oe"] == 0
        if rng.random() < 0.5:
            await env.idle(rng.randrange(1, 3))
    assert oe_cycles == responses == 60


@cocotb.test()
async def test_random_seeded(dut):
    for salt in (1, 2, 3):
        env = await setup(dut, f"random stream {salt}")
        rng = make_rng(dut, salt)
        start_ops = env.ops
        legal = 0
        while env.ops - start_ops < 450:
            x = rng.random()
            if x < 0.30:                                     # complete legal token
                vals = [rng.choice((0x80, 0x7F, 0x00, 0xFF, rng.randrange(256))) for _ in range(EL)]
                await env.token(vals)
                legal += 1
            elif x < 0.38:                                   # malformed variants
                k = rng.randrange(5)
                n = rng.randrange(1, EL + 3)
                items = [(rng.randrange(256), int(i == 0 and k != 0), int(i == n - 1 and k != 1)) for i in range(n)]
                if k == 2:
                    items[rng.randrange(n)] = (rng.randrange(256), 1, 0)
                if k == 3:
                    items[rng.randrange(n)] = (rng.randrange(256), 0, 1)
                await env.wr_bytes(items)
            elif x < 0.62:
                await env.read_rank(rng.randrange(16) if rng.random() < 0.2 else rng.randrange(max(1, min(NT, 16))),
                                    rng.randrange(2), rng.randrange(8) if rng.random() < 0.15 else rng.randrange(DIM),
                                    raw=rng.random() < 0.3)
            elif x < 0.72:
                await env.read_id(rng.randrange(16), rng.randrange(2), rng.randrange(DIM), raw=rng.random() < 0.3)
            elif x < 0.78:
                await env.diag(rng.randrange(8))
            elif x < 0.82:
                await env.clear()
            elif x < 0.86:
                await env.cyc(U(rng.choice((6, 7)), mode=rng.randrange(4), last=rng.randrange(2), start=rng.randrange(2)), rng.randrange(256))
                await env.settle()
            elif x < 0.90:                                   # read with reserved mode
                await env.request(rng.choice((OP_READ_RANK, OP_READ_ID)), rng.randrange(256), mode=rng.choice((2, 3)))
            elif x < 0.96:                                   # request, then random op(s) while busy
                await env.cyc(U(rng.choice((OP_READ_RANK, OP_READ_ID, OP_DIAG))), rng.randrange(256))
                g = None
                for _ in range(2):
                    g = await env.cyc(U(rng.randrange(8), mode=rng.randrange(4), valid=int(rng.random() < 0.8),
                                        last=rng.randrange(2), start=rng.randrange(2)), rng.randrange(256))
                g = await env.cyc()
                assert g["oe"] == 0xFF
                await env.cyc()                              # response cycle: idle
                await env.settle()
                env.ops += 1
            else:
                await env.idle(rng.randrange(1, 4))
                env.ops += 1
        dut._log.info(f"stream {salt}: {env.ops - start_ops} ops, {env.sb.cycles} cycles, {env.sb.checks} checks")


@cocotb.test()
async def test_zz_coverage_closure(dut):
    msg = COV.check_closure("coverage.json")
    dut._log.info(msg)
