"""Collateral (CSA) modeling.

Applies a Credit Support Annex to the net-MtM cube with a simplified margin-
period-of-risk (MPoR) model and reports collateralized exposure alongside the
uncollateralized profile so the risk mitigation is explicit.

CSA parameters:

- **threshold** — unsecured amount below which no collateral is called.
- **MTA** — minimum transfer amount; collateral only moves when the required
  amount clears it.
- **initial margin (IM)** — collateral held up front, independent of MtM.
- **MPoR** — the gap (in business days) over which collateral cannot be
  re-called, so exposure can drift before fresh margin arrives.

Model (path-wise, per node ``(path, t)``):

    E          = max(net MtM, 0)                         # uncollateralized
    VM         = max(value one MPoR ago - threshold, 0)  # variation margin held
    VM         = VM if VM >= MTA else 0                  # MTA gate
    E_collat   = max(E - VM - IM, 0)

The one-MPoR lag (``delta = mpor_days / 252``) is what leaves residual gap risk:
collateral reflects the exposure as of ``t - delta``, so a move over the MPoR is
uncollateralized. With no CSA (very large threshold, zero IM) the collateralized
exposure recovers the uncollateralized profile.

**One-way CSA.** Collateral is applied only against our positive exposure (the
counterparty posts when the net mark-to-market is in our favour). The model does
not post collateral the other way when the mark-to-market is negative to us.
That simplification is stated in the collateral commentary and the memo.

**Multi-currency collateral:** when collateral is posted in a currency other than
the netting-set currency, its value drifts with FX over the MPoR. This is modelled
with a supervisory-style ``fx_haircut`` applied to the posted collateral value
(variation and initial margin), so posting in a different currency mitigates less
than same-currency collateral. The haircut is applied only when
``collateral_currency`` and the exposure currency are both set and differ. A
``0`` haircut, or the same currency on both sides, recovers single-currency
behavior.

Pure numerics; no Qt.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from duw.domain.results import CollateralResult

# Business days per year, used to convert the MPoR from days to a year fraction.
BUSINESS_DAYS_PER_YEAR = 252.0


@dataclass(frozen=True)
class CSA:
    """Credit Support Annex parameters (amounts in the netting-set currency).

    ``collateral_currency`` is the currency the collateral is posted in.
    ``fx_haircut`` (a decimal, e.g. ``0.08``) discounts posted collateral only
    when that currency differs from the netting-set exposure currency. ``0``,
    a blank currency, or a matching currency leaves the collateral undiscounted.
    """

    threshold: float = 0.0
    mta: float = 0.0
    initial_margin: float = 0.0
    mpor_days: int = 10
    collateral_currency: str = ""
    fx_haircut: float = 0.0


#: Fixed seed for the Brownian-bridge noise in the MPoR lag, so a given cube and
#: CSA always produce the same collateralized exposure.
MPOR_BRIDGE_SEED = 20240101


def _lagged_values(
    cube: np.ndarray,
    time_grid: tuple[float, ...],
    delta: float,
    *,
    bridge: bool = True,
    seed: int = MPOR_BRIDGE_SEED,
) -> np.ndarray:
    """Return the netting-set value at ``t_k - delta`` for every node.

    The lag date usually falls between two simulated dates. Reading the value
    there by straight-line interpolation between the bracketing dates removes
    most of the move that happens inside the margin period of risk: on a grid
    step ``h`` the interpolated value keeps only about ``delta / h`` of the
    variance of a genuine ``delta``-long move. Collateralized exposure then
    shrinks as the grid gets coarser, which is backwards.

    With ``bridge=True`` (the default) the lagged value is instead drawn from a
    Brownian bridge pinned to the two bracketing simulated values: the linear
    interpolant plus zero-mean Gaussian noise with variance
    ``w (1 - w) h sigma_j**2``, where ``sigma_j**2`` is the cross-path variance
    of the change in netting-set value over that step, divided by the step.
    The noise is independent of the path's own endpoints, as a bridge requires.
    When the lag date lands on a simulated date the value is exact either way.
    Queries at or before ``t_0`` take the initial value (all paths share the
    deterministic ``t_0`` column). ``bridge=False`` restores plain linear
    interpolation, which is only useful for comparison.
    """
    grid = np.asarray(time_grid, dtype=float)
    lag = np.empty_like(cube, dtype=float)
    rng = np.random.default_rng(seed) if bridge else None
    for k, t in enumerate(grid):
        tl = t - delta
        if tl <= grid[0]:
            lag[:, k] = cube[:, 0]
            continue
        j = int(np.searchsorted(grid, tl, side="right")) - 1
        j = min(max(j, 0), len(grid) - 2)
        span = grid[j + 1] - grid[j]
        w = 0.0 if span <= 0 else (tl - grid[j]) / span
        lag[:, k] = (1.0 - w) * cube[:, j] + w * cube[:, j + 1]
        if rng is not None and 0.0 < w < 1.0 and span > 0.0:
            increments = cube[:, j + 1] - cube[:, j]
            rate = float(np.var(increments)) / span
            sd = np.sqrt(max(w * (1.0 - w) * span * rate, 0.0))
            if sd > 0.0:
                lag[:, k] += sd * rng.standard_normal(cube.shape[0])
    return lag


def effective_fx_haircut(csa: CSA, exposure_currency: str) -> float:
    """Haircut that actually discounts collateral, or ``0`` when it does not.

    The contractual ``fx_haircut`` applies only when collateral is posted in a
    different currency from the netting-set exposure. Same currency, a blank
    currency, or a missing exposure currency leaves the haircut unused so a
    same-currency CSA cannot be discounted by accident.
    """
    if csa.fx_haircut <= 0.0:
        return 0.0
    collateral = csa.collateral_currency.strip().upper()
    exposure = exposure_currency.strip().upper()
    if not collateral or not exposure or collateral == exposure:
        return 0.0
    return csa.fx_haircut


#: Plain-English statement of the one-way CSA simplification, shared by the
#: collateral tab and the underwriting memo.
ONE_WAY_CSA_NOTE = (
    "The collateral model is one-way: it reduces our exposure when the "
    "counterparty posts collateral, and does not model collateral we would "
    "post when the mark-to-market is in their favour."
)


def collateral_model_note(
    *,
    collateral_currency: str,
    fx_haircut: float,
    exposure_currency: str,
) -> str:
    """One-way disclosure, plus whether the FX haircut was actually applied."""
    parts = [ONE_WAY_CSA_NOTE]
    if fx_haircut > 0.0:
        applied = effective_fx_haircut(
            CSA(
                collateral_currency=collateral_currency,
                fx_haircut=fx_haircut,
            ),
            exposure_currency,
        )
        if applied > 0.0:
            parts.append(
                f"Collateral posted in {collateral_currency} is haircut by "
                f"{applied:.0%} relative to {exposure_currency} exposure."
            )
        elif (
            collateral_currency.strip()
            and exposure_currency.strip()
            and collateral_currency.strip().upper() == exposure_currency.strip().upper()
        ):
            parts.append(
                f"The {fx_haircut:.0%} FX haircut is not applied because collateral "
                f"is in {collateral_currency}, the same currency as the netting set."
            )
    return " ".join(parts)


def apply_csa(
    cube: np.ndarray,
    time_grid: tuple[float, ...],
    csa: CSA,
    *,
    exposure_currency: str = "",
) -> np.ndarray:
    """Return the collateralized exposure cube (non-negative) under ``csa``."""
    delta = csa.mpor_days / BUSINESS_DAYS_PER_YEAR
    exposure = np.maximum(cube, 0.0)
    lagged = _lagged_values(cube, time_grid, delta)
    variation_margin = np.maximum(lagged - csa.threshold, 0.0)
    # Minimum transfer amount: no collateral moves below the MTA.
    variation_margin = np.where(variation_margin >= csa.mta, variation_margin, 0.0)
    # FX haircut discounts collateral only when its currency differs.
    haircut = effective_fx_haircut(csa, exposure_currency)
    effective = (1.0 - haircut) * (variation_margin + csa.initial_margin)
    return np.maximum(exposure - effective, 0.0)


def _peak_pfe(exposure: np.ndarray, quantile: float = 95.0) -> float:
    """Peak over time of the exposure quantile across paths."""
    return float(np.percentile(exposure, quantile, axis=0).max())


def compute_collateral(
    cube: np.ndarray,
    time_grid: tuple[float, ...],
    csa: CSA,
    *,
    exposure_currency: str = "",
) -> CollateralResult:
    """Uncollateralized vs collateralized EE and peak PFE under ``csa``."""
    uncollat = np.maximum(cube, 0.0)
    collat = apply_csa(cube, time_grid, csa, exposure_currency=exposure_currency)
    return CollateralResult(
        threshold=csa.threshold,
        mta=csa.mta,
        initial_margin=csa.initial_margin,
        mpor_days=csa.mpor_days,
        collateral_currency=csa.collateral_currency,
        fx_haircut=csa.fx_haircut,
        exposure_currency=exposure_currency,
        time_grid=tuple(float(t) for t in time_grid),
        ee_uncollateralized=tuple(uncollat.mean(axis=0)),
        ee_collateralized=tuple(collat.mean(axis=0)),
        peak_pfe_uncollateralized=_peak_pfe(uncollat),
        peak_pfe_collateralized=_peak_pfe(collat),
    )
