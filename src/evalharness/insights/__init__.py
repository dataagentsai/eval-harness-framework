"""The insights registry: every ops question Azure leaves open, one module a group.

`all_insights(vocab)` is what the tests, the Azure packaging and the planner read.
A group module exposes `insights(vocab) -> tuple[Insight, ...]`.
"""

from __future__ import annotations

from importlib import import_module

from evalharness.insights.base import GENAI, Insight, Vocabulary

GROUPS = ("a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l")


WAITING: tuple[str, ...] = (
    "A4",
    "B2",
    "B4",
    "B5",
    "C1",
    "C2",
    "C3",
    "C4",
    "C7",
    "D3",
    "D4",
    "D6",
    "E1",
    "E2",
    "E3",
    "E4",
    "F1",
    "F2",
    "F6",
    "F7",
    "G2",
    "G4",
    "G5",
    "G6",
    "H1",
    "I1",
    "I3",
    "J2",
    "J3",
    "J4",
    "K1",
    "K2",
    "K4",
    "L2",
    "L3",
)
"""Open questions (Azure verdict thin or build) whose insight is not written yet; this
list shrinks to nothing as the groups are built, and a question in it that an insight
covers fails a test."""


def all_insights(vocab: Vocabulary = GENAI) -> tuple[Insight, ...]:
    out: list[Insight] = []
    for g in GROUPS:
        try:
            module = import_module(f"evalharness.insights.group_{g}")
        except ModuleNotFoundError as exc:
            if exc.name == f"evalharness.insights.group_{g}":
                continue  # a group not built yet
            raise
        out.extend(module.insights(vocab))
    return tuple(out)


__all__ = ["GROUPS", "Insight", "all_insights"]
