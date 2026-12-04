import json
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

GATES = os.environ.get("GATES", "no") == "yes"   # gate-level run: no hierarchical peeking


def seed_from_env(default=0xC0FFEE):
    s = int(os.environ.get("SEED", str(default)), 0)
    return s


def make_rng(dut, salt=0):
    s = seed_from_env() ^ salt
    dut._log.info(f"RNG seed = {s:#x} (salt {salt})")
    return random.Random(s)


def sig_int(sig):
    """int value of a signal, or None if it contains X/Z."""
    v = sig.value
    return int(v) if v.is_resolvable else None


async def start_clock(dut, period=10, unit="us"):
    c = Clock(dut.clk, period, unit=unit)
    cocotb.start_soon(c.start())
    return c


async def apply_reset(dut, idle_inputs, cycles=5):
    """idle_inputs: dict of signal-name -> idle value, applied while resetting."""
    dut.ena.value = 1
    for k, v in idle_inputs.items():
        getattr(dut, k).value = v
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, cycles)
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1


async def settle_to_falling(dut):
    await FallingEdge(dut.clk)


class RefModel:
    """Software golden model. Subclass; step(inp)->dict of expected outputs *after* the clock edge."""
    def reset(self):
        raise NotImplementedError

    def step(self, inp):
        raise NotImplementedError


class Coverage:
    """Named functional-coverage bins. hit() during sim; check_closure() at the end."""
    def __init__(self, bins):
        self.bins = {b: 0 for b in bins}

    def hit(self, name, n=1):
        if name not in self.bins:
            raise KeyError(f"unknown coverage bin {name}")
        self.bins[name] += n

    def missing(self):
        return [b for b, n in self.bins.items() if n == 0]

    def report(self, path="coverage.json"):
        with open(path, "w") as f:
            json.dump(self.bins, f, indent=1)
        hit = sum(1 for n in self.bins.values() if n)
        return f"coverage {hit}/{len(self.bins)} bins hit"

    def check_closure(self, path="coverage.json"):
        msg = self.report(path)
        assert not self.missing(), f"coverage holes: {self.missing()} ({msg})"
        return msg


class Scoreboard:
    """Lockstep checker. Per cycle: drive inputs at falling edge, model.step(), then at the
    next falling edge compare every DUT output named in model result.  `drive(inp)` is a
    callable that writes the DUT input pins; `sample()` returns {name: int|None} of DUT outputs;
    `invariants(dut_out, exp)` optional extra assertions each cycle; `on_step(inp, exp)` optional (coverage)."""
    def __init__(self, dut, model, drive, sample, invariants=None, on_step=None, log_every=0):
        self.dut, self.model, self.drive, self.sample = dut, model, drive, sample
        self.invariants, self.on_step = invariants, on_step
        self.cycles = 0
        self.checks = 0
        self.aligned = False   # True when we are already sitting on a falling edge

    async def cycle(self, inp):
        if not self.aligned:
            await FallingEdge(self.dut.clk)
        self.drive(inp)
        exp = self.model.step(inp)
        await FallingEdge(self.dut.clk)
        self.aligned = True
        got = self.sample()
        for k, e in exp.items():
            if e is None or got[k] is None:   # got None = signal not observable (gate-level)
                continue
            assert got[k] == e, (
                f"cycle {self.cycles}: {k} dut={got[k]} exp={e} inp={inp} "
                f"model={getattr(self.model, '__dict__', {})}")
            self.checks += 1
        if self.invariants:
            self.invariants(got, exp)
        if self.on_step:
            self.on_step(inp, exp)
        self.cycles += 1
        return got
