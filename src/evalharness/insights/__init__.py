"""The insights registry: every ops question Azure leaves open, one module a group.

`all_insights(vocab)` is what the tests, the Azure packaging and the planner read.
A group module exposes `insights(vocab) -> tuple[Insight, ...]`.
"""

from __future__ import annotations

from importlib import import_module

from evalharness.insights.base import GENAI, Insight, Vocabulary

GROUPS = ("a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l")


WAITING: tuple[str, ...] = ()
"""Open questions whose insight is not written yet. Empty: every question Azure leaves open
has one (T-168, 19 Dec 2026). A question added to the catalog without one goes here."""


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
