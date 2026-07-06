"""matching strategies: gates (veto a candidate) and scorers (weighted [0,1] signal).

composable and independently testable.
a candidate that fails any gate is disqualified. otherwise its score is the weighted average of the scorers.
"""

from .base import Candidate, Gate, Scorer
from .gates import BotGate, FutureClickGate, PlatformGate, TimeWindowGate
from .scorers import DeviceModelScorer, IpScorer, OsVersionScorer

__all__ = [
    "BotGate",
    "Candidate",
    "DeviceModelScorer",
    "FutureClickGate",
    "Gate",
    "IpScorer",
    "OsVersionScorer",
    "PlatformGate",
    "Scorer",
    "TimeWindowGate",
]
