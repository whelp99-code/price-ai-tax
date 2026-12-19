"""Owner-confirmed treatments for finance rows the mapper must not guess.

The file lives outside the repository because it names counterparties and amounts.
A decision applies only when date, gross, and party all agree with one row.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import PositiveMoney

ADVANCE_PURPOSE = "가지급금"


class OwnerDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_date: date
    gross: PositiveMoney
    party: Annotated[str, Field(min_length=2, max_length=160)]
    # not_invoice: a purchase row that is really a payment without a tax invoice.
    # exempt: a tax-free invoice. advance: money advanced to a person (가지급금).
    treatment: Literal["not_invoice", "exempt", "advance"]
    evidence: Annotated[str, Field(min_length=1, max_length=500)]
    decided_on: date


def load_decisions(path: Path | None) -> list[OwnerDecision]:
    if path is None:
        return []
    return [OwnerDecision.model_validate(item) for item in json.loads(path.read_text(encoding="utf-8"))]


def find_decision(
    decisions: Iterable[OwnerDecision], event_date: date | None, gross: int | None, party: str,
) -> OwnerDecision | None:
    for decision in decisions:
        if decision.event_date == event_date and decision.gross == gross and decision.party in party:
            return decision
    return None
