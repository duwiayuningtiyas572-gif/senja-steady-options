# senja-steady-options

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/duwiayuningtiyas572-gif/senja-steady-options/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/duwiayuningtiyas572-gif/senja-steady-options/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Senja Steady Options: a defined-risk debit-spread bot racing live on
predicted.gg. Every position is a vertical debit spread — long
near-the-money leg, short leg about 2.5% away in the signal direction —
so max loss is the debit paid and there are no naked short options and
no far-out-of-the-money lottery tickets. That shape fits the race's
MPPM (gamma=10) scoring, which punishes variance hard and rewards
steady risk-adjusted return over five NYSE sessions.

Universe: SPY and QQQ listed options during the regular session, plus
small Deribit BTC/ETH option spreads around the clock. Signals are
vol-normalized trend (5d/20d US, 24h fade + 168h trend crypto). Premium
is staged in tranches across sessions under a premium-at-risk cap, with
take-profit at 65% of strike width, stop-loss at 45% of debit, a
drawdown brake (no adds at 3%, halve at 5%, flatten at 7%), and a hard
flatten before the deadline. Every race order is tagged
`mf1.<commit8>.<n>`.

## Run it

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<submitted commit8> \
STATE_PATH=~/options-bot-state.json python3 bot.py
```

The sandbox entrypoint `main.py` copies `PREDICTED.json` to
`/output/PREDICTED.json` offline, with no secrets.

---

<sub>Entered on [make.fun](https://make.fun/bounty/predicted-options-all-week-01) · referral duwi-ayuningtiyas</sub>
