"""Offline checks for the Solstice signal and sizing logic."""

import math

import bind
import bot


def bars(closes, volume=1000):
    return [{"t": i * 300, "open": c, "high": c * 1.001, "low": c * 0.999,
             "close": c, "volume": volume} for i, c in enumerate(closes)]


def test_basket_weights_sum_to_one():
    assert abs(sum(bot.BASKET.values()) - 1.0) < 1e-9


def test_ladder_is_monotonic_and_clamped():
    ladder = [bot.EXPOSURE_BY_SCORE[s] for s in range(-3, 4)]
    assert ladder == sorted(ladder)
    assert bot.clamp_exposure(2.0) == bot.MAX_EXPOSURE
    assert bot.clamp_exposure(-2.0) == bot.MIN_EXPOSURE


def test_overnight_carry_shrinks_on_downtrend():
    assert bot.overnight_target(3) == 0.45
    assert bot.overnight_target(0) == 0.45
    assert bot.overnight_target(-1) == 0.20
    assert bot.overnight_target(-2) == 0.0
    assert bot.overnight_target(-9) == 0.0


def test_vol_scale_steps_down():
    assert bot.vol_scale(0.10) == 1.00
    assert bot.vol_scale(0.20) == 0.85
    assert bot.vol_scale(0.30) == 0.70
    assert bot.vol_scale(0.50) == 0.50


def test_uptrend_scores_positive():
    closes = [100.0 * (1.0008 ** i) for i in range(40)]
    score, detail = bot.trend_score(bars(closes), prev_close=99.5)
    assert score >= 2, detail


def test_downtrend_scores_negative():
    closes = [100.0 * (0.9992 ** i) for i in range(40)]
    score, detail = bot.trend_score(bars(closes), prev_close=100.5)
    assert score <= -2, detail


def test_early_bars_lean_on_gap():
    score, _ = bot.trend_score(bars([101.0, 101.1]), prev_close=100.0)
    assert score == 1
    score, _ = bot.trend_score(bars([99.0, 98.9]), prev_close=100.0)
    assert score == -1
    score, _ = bot.trend_score([], prev_close=None)
    assert score == 0


def test_realized_vol_positive_and_scales():
    calm = [100.0 * (1.0001 ** i) for i in range(40)]
    wild = [100.0 * (1.004 if i % 2 else 0.996) ** (i // 2 + 1) for i in range(40)]
    assert bot.realized_vol(bars(calm)) < bot.realized_vol(bars(wild))
    assert bot.realized_vol(bars([100.0])) == 0.0


def test_bind_nonce_shape():
    nonce = bind.compute_bind_nonce("predicted-stocks-week-01", "acct", "agt_x")
    assert len(nonce) == 44 and nonce.startswith("mf1:")
    assert all(c in "abcdefghijklmnopqrstuvwxyz234567" for c in nonce[4:])
    assert nonce == bind.compute_bind_nonce("predicted-stocks-week-01", "acct", "agt_x")


def test_mppm_penalizes_variance():
    def mppm(rets, gamma=10):
        return 252 / (1 - gamma) * math.log(
            sum((1 + r) ** (1 - gamma) for r in rets) / len(rets))
    steady = [0.001] * 5
    wild = [0.02, -0.018, 0.015, -0.012, 0.001]
    assert mppm(steady) > mppm(wild)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok {test.__name__}")
    print(f"{len(tests)}/{len(tests)} pass")
