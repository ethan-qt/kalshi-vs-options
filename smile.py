"""One smooth curve through all option quotes (SVI), and the chance it implies.

SVI describes total variance (volatility squared x time) across strikes:

    w(x) = a + b * ( rho * (x - m) + sqrt((x - m)^2 + sigma^2) )

x is the distance from the oil price, measured in typical moves, so the five
numbers stay in a sensible range for quiet and wild days alike.
"""

import numpy as np
from scipy.optimize import least_squares
from scipy.special import ndtr

MIN_SIDE = 5            # two-sided quotes needed on each side of the oil price
MIN_INSIDE = 0.60       # share of central quotes the curve must land inside
YEAR_HOURS = 365 * 24


def black_call(forward, strike, total_sd):
    """Call price with no interest, which is negligible over 12 hours."""
    total_sd = np.maximum(total_sd, 1e-9)
    d1 = np.log(forward / strike) / total_sd + total_sd / 2
    return forward * ndtr(d1) - strike * ndtr(d1 - total_sd)


class Smile:
    def __init__(self, forward, scale, params, inside, step=0.01, shift=0.25):
        self.forward, self.scale, self.params, self.inside = forward, scale, params, inside
        self.step, self.shift = step, shift     # 0.01 and 0.25 for oil, 0.1 and 5 for the S&P 500

    def total_sd(self, strike):
        a, b, rho, m, sigma = self.params
        x = np.log(np.asarray(strike, float) / self.forward) / self.scale
        shape = a + b * (rho * (x - m) + np.sqrt((x - m) ** 2 + sigma ** 2))
        return self.scale * np.sqrt(np.maximum(shape, 1e-6))

    def call(self, strike):
        return black_call(self.forward, np.asarray(strike, float), self.total_sd(strike))

    def fair(self, strike):
        """Chance of settling at or above the strike (rules: a small step each side)."""
        strike = np.asarray(strike, float)
        return (self.call(strike - self.step) - self.call(strike + self.step)) / (2 * self.step)

    def barrels(self, strike):
        """Hedge size: change in the chance when the price moves by 1."""
        strike = np.asarray(strike, float)
        return (self.fair(strike - self.shift) - self.fair(strike + self.shift)) / (2 * self.shift)


def fit(rows, step=0.01, shift=0.25, tick=0.005):
    """Fit one entry time. rows: type (C/P), strike, bid, ask. Returns (Smile or None, reason)."""
    mids = rows.assign(mid=(rows["bid"] + rows["ask"]) / 2)
    calls = mids[mids["type"] == "C"].set_index("strike")
    puts = mids[mids["type"] == "P"].set_index("strike")
    shared = calls.index.intersection(puts.index)
    if len(shared) < 3:
        return None, "too few option quotes"
    difference = calls.loc[shared, "mid"] - puts.loc[shared, "mid"]
    near = difference.abs().nsmallest(5).index
    forward = float((near.to_series() + difference[near]).median())

    use_puts, use_calls = puts[puts.index < forward], calls[calls.index >= forward]
    if len(use_puts) < MIN_SIDE or len(use_calls) < MIN_SIDE:
        return None, "too few option quotes"
    strikes = np.concatenate([use_puts.index, use_calls.index]).astype(float)
    # Puts become calls: C = P + F - K
    price = np.concatenate([use_puts["mid"] + forward - use_puts.index, use_calls["mid"]])
    half = np.concatenate([(use_puts["ask"] - use_puts["bid"]) / 2,
                           (use_calls["ask"] - use_calls["bid"]) / 2])

    closest = min(shared, key=lambda k: abs(k - forward))
    straddle = calls.loc[closest, "mid"] + puts.loc[closest, "mid"]
    scale = straddle / forward / 0.7979          # at-the-money straddle = 0.8 typical moves
    if not np.isfinite(scale) or scale <= 0:
        return None, "no at-the-money price"
    keep = np.abs(np.log(strikes / forward)) <= 5 * scale
    strikes, price, half = strikes[keep], price[keep], half[keep]
    if len(strikes) < 2 * MIN_SIDE:
        return None, "too few option quotes"

    grid = forward * np.exp(np.linspace(-3, 3, 61) * scale)

    def error(params, strict):
        smile = Smile(forward, scale, params, 0, step, shift)
        a, b, rho, _, sigma = params
        lowest = a + b * sigma * np.sqrt(1 - rho ** 2)
        # Tight quotes count more; half a tick stops a zero-width quote dominating
        parts = [(smile.call(strikes) - price) / (half + tick), [50 * min(lowest - 0.01, 0)]]
        if strict:   # the chance of settling above a strike can never rise with the strike
            parts.append(500 * np.maximum(np.diff(smile.fair(grid)) + 1e-4, 0))
        return np.concatenate(parts)

    smile = None
    for strict in (False, True):      # refit with the extra condition only if needed
        best = None
        for b0, rho0 in ((0.1, 0.0), (0.3, -0.4), (0.3, 0.4)):
            result = least_squares(error, [1 - b0 * 0.8, b0, rho0, 0.0, 0.8], loss="soft_l1",
                                   bounds=([-3, 0, -0.98, -4, 0.05], [5, 5, 0.98, 4, 6]),
                                   args=(strict,))
            if best is None or result.cost < best.cost:
                best = result
        candidate = Smile(forward, scale, best.x, 0, step, shift)
        chance = candidate.fair(grid)
        # Rounding-size slips far from the oil price are harmless: only 5-95% is traded
        if np.all(np.diff(chance) <= 2e-4) and chance.min() > -0.005 and chance.max() < 1.005:
            smile = candidate
            break
    if smile is None:
        return None, "curve implies impossible chances"
    central = (smile.fair(strikes) > 0.03) & (smile.fair(strikes) < 0.97)
    miss = np.abs(smile.call(strikes) - price)
    smile.inside = float(np.mean(miss[central] <= half[central] + tick)) if central.any() else 0.0
    if smile.inside < MIN_INSIDE:
        return None, "curve does not match the quotes"
    return smile, ""
