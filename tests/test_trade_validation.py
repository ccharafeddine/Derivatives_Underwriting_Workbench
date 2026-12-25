"""Trade-term validation in the domain model.

Scenario files and saved deals build trades directly, bypassing the Trade
page's own checks, so the domain model rejects terms no pricer can value.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import replace

import pytest

from duw.domain.instruments import CrossCurrencySwap, Swaption
from duw.examples import examples

IRS_TRADE = examples()[0].trade
CDS_TRADE = examples()[1].trade
FX_TRADE = examples()[4].trade


@pytest.mark.parametrize("notional", [-1_000_000.0, 0.0, float("nan"), float("inf")])
def test_non_positive_or_non_finite_notional_is_rejected(notional: float) -> None:
    with pytest.raises(ValueError, match="Trade EX-IRS: notional"):
        replace(IRS_TRADE, notional=notional)


@pytest.mark.parametrize(
    "maturity",
    [dt.date(2025, 6, 30), dt.date(2024, 1, 1)],
)
def test_maturity_on_or_before_trade_date_is_rejected(maturity: dt.date) -> None:
    with pytest.raises(ValueError, match="maturity must be after the trade date"):
        replace(IRS_TRADE, maturity_date=maturity)


def test_non_finite_rate_is_rejected() -> None:
    with pytest.raises(ValueError, match="fixed rate must be a finite number"):
        replace(IRS_TRADE, fixed_rate=float("nan"))


def test_negative_fixed_rate_is_still_allowed() -> None:
    # Negative rates have occurred in EUR and JPY markets; they are valid terms.
    assert replace(IRS_TRADE, fixed_rate=-0.005).fixed_rate == -0.005


def test_cds_recovery_must_be_below_one() -> None:
    with pytest.raises(ValueError, match="recovery rate"):
        replace(CDS_TRADE, recovery_rate=1.0)
    with pytest.raises(ValueError, match="recovery rate"):
        replace(CDS_TRADE, recovery_rate=-0.1)


def test_negative_fx_contract_rate_is_rejected() -> None:
    with pytest.raises(ValueError, match="contract rate cannot be negative"):
        replace(FX_TRADE, contract_rate=-1.1)


def test_several_problems_are_reported_together() -> None:
    with pytest.raises(ValueError) as info:
        replace(IRS_TRADE, notional=-1.0, maturity_date=dt.date(2020, 1, 1))
    message = str(info.value)
    assert "notional" in message and "maturity" in message


def test_swaption_and_cross_currency_terms_are_validated() -> None:
    common = dict(
        trade_id="SW1",
        counterparty_id="CP001",
        notional=1_000_000.0,
        currency="USD",
        trade_date=dt.date(2025, 6, 30),
        maturity_date=dt.date(2027, 6, 30),
    )
    from duw.domain.instruments import CrossCurrencyDirection, SwaptionDirection

    swaption = Swaption(
        **common,
        strike=0.04,
        direction=SwaptionDirection.PAYER,
        underlying_tenor_years=5.0,
    )
    with pytest.raises(ValueError, match="volatility"):
        replace(swaption, volatility=-0.2)
    with pytest.raises(ValueError, match="underlying tenor"):
        replace(swaption, underlying_tenor_years=0.0)

    xccy = CrossCurrencySwap(
        **common,
        foreign_currency="EUR",
        foreign_notional=900_000.0,
        base_rate=0.04,
        foreign_rate=0.03,
        direction=CrossCurrencyDirection.PAY_BASE,
    )
    with pytest.raises(ValueError, match="foreign notional"):
        replace(xccy, foreign_notional=-1.0)


def test_bundled_examples_and_scenarios_still_load() -> None:
    from duw.scenario.campaign import CAMPAIGN
    from duw.scenario.io import load_bundled_scenario

    assert all(example.trade.notional > 0 for example in examples())
    for stage in CAMPAIGN.stages:
        assert load_bundled_scenario(stage.scenario_name).deal_stream


def test_invalid_scenario_trade_raises_scenario_validation_error() -> None:
    import json
    from importlib import resources

    from duw.scenario.io import ScenarioValidationError, scenario_from_dict

    raw = resources.files("duw.data.scenarios").joinpath("steady_book.json")
    data = json.loads(raw.read_text(encoding="utf-8"))

    def spoil(obj: object) -> bool:
        if isinstance(obj, dict):
            if "notional" in obj and "trade_id" in obj:
                obj["notional"] = -5.0
                return True
            return any(spoil(v) for v in obj.values())
        if isinstance(obj, list):
            return any(spoil(v) for v in obj)
        return False

    assert spoil(data)
    with pytest.raises(ScenarioValidationError):
        scenario_from_dict(data)
