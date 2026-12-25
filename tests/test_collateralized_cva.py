"""Collateralized CVA: CVA priced on the exposure left after the CSA."""

from __future__ import annotations

import pytest

from duw.data.loader import load_market_snapshot, load_seed_counterparties
from duw.domain.instruments import NettingSet
from duw.examples import examples
from duw.pipeline.orchestrator import Orchestrator, RunConfig, run_pipeline
from duw.risk.collateral import CSA
from duw.risk.cva import compute_collateralized_cva


def _run(csa_threshold: float | None = None, wwr: float = 0.0):
    snapshot = load_market_snapshot()
    example = examples()[0]
    counterparty = {c.counterparty_id: c for c in load_seed_counterparties()}[
        example.counterparty_id
    ]
    book = NettingSet(netting_set_id="NS", counterparty_id=counterparty.counterparty_id)
    config = RunConfig(n_paths=800, csa_threshold=csa_threshold, wwr_correlation=wwr)
    return run_pipeline(counterparty, book, example.trade, config, snapshot=snapshot)


def _inputs(results):
    cfg = RunConfig(
        **{
            k: v
            for k, v in results.run_config.items()
            if k in RunConfig.__dataclass_fields__
        }
    )
    discount, survival, lgd = Orchestrator(cfg).cva_credit_inputs(
        cfg,
        results.counterparty,
        results.credit_profile,
        results.snapshot,
        results.netting_set,
    )
    return cfg, discount, survival, lgd


def _pair(results, csa: CSA) -> tuple[float, float]:
    cfg, discount, survival, lgd = _inputs(results)
    return compute_collateralized_cva(
        results.net_mtm_cube,
        results.collateral.time_grid,
        csa,
        discount,
        survival,
        lgd,
        wwr_correlation=cfg.wwr_correlation,
    )


def test_open_csa_leaves_cva_unchanged() -> None:
    results = _run()
    uncollat, collat = _pair(results, CSA(threshold=1e15))
    assert uncollat == pytest.approx(results.cva.cva)
    assert collat == pytest.approx(uncollat)
    assert results.cva.collateralized_cva == pytest.approx(results.cva.cva)


def test_collateralized_cva_never_exceeds_uncollateralized_cva() -> None:
    results = _run()
    for threshold in (0.0, 50_000.0, 250_000.0, 1_000_000.0):
        uncollat, collat = _pair(results, CSA(threshold=threshold))
        assert 0.0 <= collat <= uncollat + 1e-9, (threshold, collat, uncollat)
    _, with_im = _pair(results, CSA(threshold=0.0, initial_margin=200_000.0))
    _, without_im = _pair(results, CSA(threshold=0.0))
    assert with_im <= without_im + 1e-9


def test_collateralized_cva_falls_as_the_threshold_tightens() -> None:
    results = _run()
    values = [
        _pair(results, CSA(threshold=t))[1]
        for t in (2_000_000.0, 500_000.0, 100_000.0, 0.0)
    ]
    assert all(b <= a + 1e-9 for a, b in zip(values, values[1:], strict=False)), values
    assert values[-1] < 0.5 * values[0]


def test_pipeline_records_collateralized_cva_for_its_csa() -> None:
    secured = _run(csa_threshold=0.0)
    assert secured.cva.collateralized_cva < secured.cva.cva
    # The headline CVA stays uncollateralized, which scenario scoring relies on.
    assert secured.cva.cva == pytest.approx(_run().cva.cva)
    _, expected = _pair(secured, CSA(threshold=0.0, mpor_days=10))
    assert secured.cva.collateralized_cva == pytest.approx(expected)


def test_wrong_way_tilt_applies_to_both_figures() -> None:
    plain = _run(csa_threshold=0.0)
    tilted = _run(csa_threshold=0.0, wwr=0.5)
    assert tilted.cva.cva > plain.cva.cva
    assert tilted.cva.collateralized_cva > plain.cva.collateralized_cva
    assert tilted.cva.collateralized_cva <= tilted.cva.cva


def test_collateral_tab_shows_cva_before_and_after_collateral(qapp) -> None:
    from duw.ui.tabs.collateral_tab import CollateralTab

    tab = CollateralTab()
    tab.set_results(_run())

    def shown() -> dict[str, str]:
        return {
            tab.table.item(i, 0).text(): tab.table.item(i, 1).text()
            for i in range(tab.table.rowCount())
        }

    tab.mta.setValue(0.0)
    tab.threshold.setValue(1e9)
    tab._recompute()
    loose = shown()
    assert loose["CVA collateralized"] == loose["CVA uncollateralized"]
    assert loose["CVA reduction"] == "0%"

    tab.threshold.setValue(0.0)
    tab._recompute()
    tight = shown()
    assert tight["CVA uncollateralized"] == loose["CVA uncollateralized"]
    assert float(tight["CVA collateralized"].replace(",", "")) < float(
        tight["CVA uncollateralized"].replace(",", "")
    )
    assert tight["CVA reduction"].endswith("%") and tight["CVA reduction"] != "0%"
