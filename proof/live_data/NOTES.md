# Notes on the live record

Context a reader needs and the tables cannot hold. 

## 2026-12-23: why December has few bets

The low bet counts of December come from missing data, not from a lack of
offers. A bet can be recorded only in a five-minute cycle in which both the
Polymarket books and the option chains arrived. One laptop collects the data
and records the bets, and from 2 December it was travelling (holidays,
airports): during many US sessions it was asleep or on a weak connection.

A full session has 78 cycles (14:30-20:55 UTC). No bet is taken on a
deadline's own day (4, 11 and 18 December).

| Day | Complete cycles | Bets recorded | What happened |
|---|---:|---:|---|
| 30 Nov | 73 | 0 | Bets went to a validation file while the new option source (Nasdaq) was checked (commits `3cd71fb`, `9fd2ae1`) |
| 1 Dec | 74 | 0 | Same |
| 2 Dec | 0 | 0 | 11 runs started, none completed |
| 3 Dec | 57 | 7 | |
| 7 Dec | 71 | 11 | |
| 8 Dec | 61 | 3 | |
| 9 Dec | 0 | 0 | 10 runs started, none completed |
| 10 Dec | 66 | 6 | |
| 14 Dec | 0 | 0 | 12 runs started, none completed |
| 15 Dec | 60 | 5 | 31 recorded; 26 removed because Polymarket had paused trading (commit `4a5beee`) |
| 16 Dec | 42 | 3 | Weak connection. A lost cycle costs two: the vol-jump rule compares with the chain of 15 minutes earlier, so the cycle 15 minutes after a lost one cannot bet either |
| 17 Dec | 7 | 0 | 31 runs started, 7 completed |
| 18 Dec | 0 | 0 | 27 runs started, none completed |
| 21 Dec | 0 | 0 | 11 runs started, none completed |
| 22 Dec | 0 | 0 | 13 runs started, none completed |

## 2026-12-28: 148 bets removed

The 148 bets recorded on 28 December between 15:00 and 16:33 UTC were priced
wrongly and have been removed from `BETS.md`. The code's exchange calendar
ended on 31 December 2026, so options expiring in January were treated as
expiring that day. This week's markets were priced from them, with far too high
a volatility: all 148 bets were YES, with a promised edge of 31 cents a share
on average against 4-5 cents before.

None had settled. The calendar now runs to the end of 2027. The removed rows remain
in the git history (last present in commit `789a001`).

## 2026-12-29: the bar goes from 3 to 2 cents

From the session of 29 December a bet needs a promised EV of 2 cents a share
instead of 3 (still 3 cents when the ask is above 90 cents). The reason is the
number of bets: with more of them, one bet decides less of a week. No bet
recorded before that day changes.
