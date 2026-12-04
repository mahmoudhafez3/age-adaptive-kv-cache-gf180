"""tbkit: reusable cocotb testbench pattern (reference model / scoreboard, seeded
random + directed tests, assertions, functional coverage).  Design-agnostic.
"""
from .core import (  # noqa: F401
    GATES, seed_from_env, make_rng, start_clock, apply_reset, sig_int,
    RefModel, Scoreboard, Coverage, settle_to_falling,
)
