"""the two strategy shapes and the candidate they judge."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ..fingerprint import Fingerprint


@dataclass(frozen=True, slots=True)
class Candidate:
    """one click paired with the install we are trying to attribute."""

    click: Fingerprint
    install: Fingerprint


@runtime_checkable
class Gate(Protocol):
    """a hard filter. False disqualifies the candidate outright, no score."""

    @property
    def name(self) -> str: ...

    def passes(self, c: Candidate) -> bool: ...


@runtime_checkable
class Scorer(Protocol):
    """a weighted signal in [0, 1]. combined into the candidate's confidence."""

    @property
    def name(self) -> str: ...

    @property
    def weight(self) -> float: ...

    def score(self, c: Candidate) -> float: ...
