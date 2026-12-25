"""Margin-period-of-risk lag: Brownian-bridge sampling of the collateral lag.

Straight-line interpolation of the lagged value removes most of the move inside
the margin period on a coarse grid, so collateralized exposure used to shrink
as the grid got coarser. The bridge keeps that gap variance.
"""

from __future__ import annotations

import numpy as np
import pytest

from duw.data.loader import load_market_snapshot
from duw.domain.instruments import IRS, NettingSet
from duw.examples import examples
from duw.risk.collateral import CSA, _lagged_values, apply_csa
from duw.risk.exposure import ExposureEngine

MPOR_YEARS = 10 / 252


def _brownian_cube(
    grid: np.ndarray, n_paths: int = 40_000, seed: int = 1
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    steps = rng.standard_normal((n_paths, len(grid) - 1)) * np.sqrt(np.diff(grid))
    return np.concatenate([np.zeros((n_paths, 1)), np.cumsum(steps, axis=1)], axis=1)


def _irs_cube(
    n_steps: int, n_paths: int = 2000
) -> tuple[np.ndarray, tuple[float, ...]]:
    trade = examples()[0].trade
    assert isinstance(trade, IRS)
    ns = NettingSet(
        netting_set_id="NS", counterparty_id=trade.counterparty_id, trades=(trade,)
    )
    engine = ExposureEngine(ns, load_market_snapshot())
    grid = engine.build_time_grid(n_steps)
    return engine.simulate_cube(grid, n_paths=n_paths, seed=12345), grid


def test_bridge_keeps_gap_risk_on_a_coarse_grid() -> None:
    # Reference: a grid whose step equals the MPoR, so every lag date is a
    # simulated date and the collateralized exposure is exact up to MC noise.
    csa = CSA(threshold=0.0, mta=0.0, initial_margin=0.0, mpor_days=10)
    fine = np.arange(0, 51) * MPOR_YEARS
    reference = apply_csa(_brownian_cube(fine, seed=2), tuple(fine), csa).mean(axis=0)

    coarse = np.linspace(0.0, fine[-1], 9)
    cube = _brownian_cube(coarse)
    bridged = apply_csa(cube, tuple(coarse), csa).mean(axis=0)[2:]
    expected = np.interp(coarse[2:], fine, reference)
    assert np.allclose(bridged, expected, rtol=0.08), (bridged, expected)

    lag = _lagged_values(cube, tuple(coarse), MPOR_YEARS, bridge=False)
    linear = np.maximum(np.maximum(cube, 0.0) - np.maximum(lag, 0.0), 0.0).mean(axis=0)[
        2:
    ]
    assert linear.mean() < 0.6 * expected.mean()


def test_bridge_moves_coarse_grid_exposure_toward_the_fine_grid() -> None:
    # A real swap cube on the app's default 12-step grid. Plain interpolation
    # understates the collateralized peak PFE badly there; the bridge roughly
    # doubles it toward the fine-grid value. The peak still rises as the grid
    # is refined, because a uniform grid misses exposure spikes around coupon
    # dates, so this checks the direction and size of the correction rather
    # than full grid independence.
    csa = CSA(threshold=0.0, mpor_days=10)

    def peak(cube: np.ndarray, grid: tuple[float, ...]) -> float:
        return float(np.percentile(apply_csa(cube, grid, csa), 95, axis=0).max())

    def linear_peak(cube: np.ndarray, grid: tuple[float, ...]) -> float:
        delta = csa.mpor_days / 252.0
        lag = _lagged_values(cube, grid, delta, bridge=False)
        exposure = np.maximum(cube, 0.0)
        vm = np.maximum(lag - csa.threshold, 0.0)
        return float(np.percentile(np.maximum(exposure - vm, 0.0), 95, axis=0).max())

    coarse_cube, coarse_grid = _irs_cube(12)
    fine_cube, fine_grid = _irs_cube(126)
    bridged = peak(coarse_cube, coarse_grid)
    linear = linear_peak(coarse_cube, coarse_grid)
    fine = peak(fine_cube, fine_grid)
    assert bridged > 1.5 * linear, (bridged, linear)
    assert abs(bridged - fine) < abs(linear - fine), (bridged, linear, fine)
    # Where every lag lands on a simulated date the bridge adds nothing.
    assert fine == pytest.approx(linear_peak(fine_cube, fine_grid), rel=0.02)


def test_lag_on_a_grid_date_is_exact() -> None:
    grid = np.linspace(0.0, 1.0, 11)  # step 0.1
    cube = _brownian_cube(grid, n_paths=500)
    lag = _lagged_values(cube, tuple(grid), 0.2)
    assert np.allclose(lag[:, 5], cube[:, 3])
    assert np.allclose(lag[:, 1], cube[:, 0])


def test_bridge_is_deterministic_for_a_fixed_seed() -> None:
    grid = tuple(np.linspace(0.0, 2.0, 13))
    cube = _brownian_cube(np.asarray(grid), n_paths=800)
    first = _lagged_values(cube, grid, 0.037)
    second = _lagged_values(cube, grid, 0.037)
    assert np.array_equal(first, second)
    other = _lagged_values(cube, grid, 0.037, seed=7)
    assert not np.array_equal(first, other)
    csa = CSA(threshold=0.0, mpor_days=10)
    assert np.array_equal(apply_csa(cube, grid, csa), apply_csa(cube, grid, csa))


def test_bridge_noise_vanishes_when_mpor_is_zero() -> None:
    grid = tuple(np.linspace(0.0, 1.0, 9))
    cube = _brownian_cube(np.asarray(grid), n_paths=300)
    lag = _lagged_values(cube, grid, 0.0)
    assert np.allclose(lag, cube)
