# Pump.fun Paper Sprint Bot

A deterministic momentum bot for the 6-hour pump.fun paper-trading sprint: it watches every mint that trades, buys young bonding curves with a few SOL of real reserves whose price and reserves are rising over the last few hundred slots (but which are not yet parabolic), sizes each stake by signal strength under the 1%-of-reserves order cap, and exits mechanically on take-profit, stop-loss, a trailing stop, or a time stop. It tracks its round-trip pace against elapsed slots and relaxes into small probe trades if needed to clear the 20-distinct-mint guardrail, stops opening new positions late in the window, force-sells before the end, and shrinks stakes if equity draws down.

[![make.fun competition](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/m1651/makefun-pump-fun-paper-sprint/rank.svg)](https://make.fun/leaderboard)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/m1651/makefun-pump-fun-paper-sprint/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
