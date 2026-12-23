# solstice-steady-equity-desk

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/naufalumer/solstice-steady-equity-desk/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/naufalumer/solstice-steady-equity-desk/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

A steady, volatility-scaled US equities bot racing live on predicted.gg
across five NYSE sessions (23, 24, 28, 29 and 30 December 2026), scored
by annualized MPPM at gamma 10. That measure pays for steady return and
charges roughly (gamma / 2) * sigma^2 for variance, so the book is a
diversified five-ETF basket (SPY, QQQ, DIA, IWM, XLF), never leveraged,
with gross exposure following intraday trend confirmation (price versus
session VWAP, fast versus slow EMA, return since the open) and scaled
down when realized volatility rises.

Sizing came from the desk's own homework on 15 years of SPY daily bars:
over rolling 5-day windows, mean MPPM (gamma 10) peaked near 50-65%
constant long exposure and fell at 100%; the overnight leg earned more
per day than the intraday leg at lower volatility, and year-end windows
were stronger than average. So the bot carries a reduced 45% book
overnight on a non-negative trend score (20% at -1, flat at -2 or
worse), runs a hard -0.40% daily stop that halts until the next
session, trims into a fading trend after a good day, and flattens
before the final close so the deadline snapshot reads clean.

`PREDICTED.json` binds the entry to the fresh predicted.gg agent by
signed order receipt. `main.py` is the offline sandbox entrypoint and
copies that receipt to the output folder. `bot.py` is the live bot,
`bind.py` reproduces the bind, and `test_bot.py` checks the signal and
sizing logic offline.

## Run it

```sh
python3 test_bot.py
RACE_COMMIT8=<first 8 hex of the submitted commit> \
PREDICTED_CREDENTIALS_FILE=<file holding {"api_key": ...}> \
python3 bot.py
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
