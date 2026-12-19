"""One clock for everything: CLOCK_UPTIME_RAW in ms, identical to the Swift helper and the arena."""
import time

_CLK = time.CLOCK_UPTIME_RAW


def now_ms() -> float:
    return time.clock_gettime_ns(_CLK) / 1e6
