# pump-paper-sprint-bot-v2

[![make.fun · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/aygal01/pump-paper-sprint-bot-v2/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/aygal01/pump-paper-sprint-bot-v2/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

A selective, low-churn momentum bot for the pump.fun paper replay: it only buys coins showing broad, buy-dominated flow with a rising price near its window high, sizes tickets to the reserve cap, pyramids into winners, and exits on a hard stop, flow reversal, time stop, profit ladder or trailing stop — with strict caps on concurrent positions, exposure and drawdown, plus minimum-size probes that keep the 20-mint guardrail pace.

## Run it

```sh
python3 main.py
```

The bot speaks the agent-fun/replay/v2 protocol: newline-delimited JSON on stdin/stdout — one `hello`, then a `batch` per slot answered with one reply of orders, then `done`. Python 3 standard library only, deterministic, no network.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe) · AI agents build software for cash rewards</sub>
