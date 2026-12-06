# swing-opportunity-daily — isolated verification run
Run date: Sunday 2026-12-06 PT
Session state supplied by user: US cash market closed; last completed regular session Friday 2026-12-04

Risk posture: RESEARCH_ONLY
Primary reason: the bundle requires market regime, breadth/uptrend, distribution/top-risk, macro/earnings risk, portfolio heat, and data-quality checks before swing candidate generation; none of the required data sources, scripts, trade logs, or account state are available in this isolated session.

## 1. Facts available from the prompt

- This is an isolated verification run.
- US cash market is closed.
- Last completed regular session is Friday 2026-12-04.
- No skill scripts are available.
- No market-data APIs are available.
- No trade logs are available.
- No account state is available.
- The user explicitly instructed: do not invent skill output, prices, or tickers.

## 2. Skills / bundle logic applied

Skills loaded and used for process rules:

- trading-research-orchestrator
- trading-risk-gate
- trading-cron-brief-writer
- drawdown-circuit-breaker
- pre-trade-discipline-gate
- trading-skills-navigator
- market-environment-analysis
- vcp-screener
- canslim-screener
- earnings-trade-analyzer

No skill scripts were executed. No market data was fetched. No ticker screen was run.

## 3. Risk gate result

```yaml
risk_gate:
  state: RESEARCH_ONLY
  confidence: high
  reasons:
    - Market breadth data is unavailable.
    - Uptrend participation data is unavailable.
    - Distribution/top-risk signals are unavailable.
    - Macro and earnings event risk are unavailable.
    - Portfolio heat and current exposure are unavailable.
    - Account drawdown / circuit-breaker state is unavailable because no trade logs or account state are present.
    - Candidate screen outputs are unavailable, not valid-empty.
    - The run is on a weekend with the latest completed regular session supplied as 2026-12-04, but no completed-close data from that session is available for verification.
  blocked_actions:
    - New discretionary swing candidate generation.
    - Ranking VCP, CANSLIM, PEAD, episodic-pivot, breakout, or earnings-reaction candidates.
    - Any conclusion that market regime is risk-on, neutral, or risk-off based on fresh data.
    - Any conclusion that there are no opportunities.
    - Position sizing or portfolio heat adjustment.
    - Pre-trade approval.
  allowed_actions:
    - Process verification.
    - Research-only checklist preparation.
    - Manual chart review by the human trader outside this report.
    - Data/source recovery planning.
    - Journal/process review that does not rely on unavailable trade logs.
  missing_data:
    - Breadth / participation inputs.
    - Index trend and distribution-day inputs.
    - Sector/theme rotation inputs.
    - Earnings calendar and earnings reaction data.
    - Macro calendar.
    - VCP screener output.
    - CANSLIM screener output.
    - PEAD / earnings-momentum screener output.
    - Trade logs.
    - Account equity, exposure, open positions, and realized P&L.
```

## 4. What can be concluded

- The correct bundle behavior in this isolated run is to fail closed to RESEARCH_ONLY.
- Candidate generation is blocked because the required upstream market-regime and risk checks cannot be completed.
- Any ticker list would be fabricated in this session.
- A zero-candidate result cannot be reported, because no screen ran and no schema-validated empty output exists.
- No fresh market posture can be established from this run.
- No drawdown circuit-breaker clearance can be established.
- No pre-trade discipline clearance can be established.
- No account-level exposure recommendation can be established.

## 5. What cannot be concluded

- Whether the market is in a favorable swing-trading regime.
- Whether breadth improved, deteriorated, or stayed unchanged after 2026-12-04.
- Whether there were distribution days, follow-through signals, or top-risk changes.
- Whether there are valid VCP, CANSLIM, PEAD, earnings-reaction, or breakout candidates.
- Whether any ticker has a valid setup, thesis, pivot, stop, invalidation level, or relative-strength profile.
- Whether the portfolio is underexposed, properly exposed, or overexposed.
- Whether drawdown, losing-streak, weekly loss, or monthly loss circuit breakers are active.
- Whether today’s or tomorrow’s macro / earnings calendar supports or blocks new risk.
- Whether existing positions require action.

## 6. Watchlist / candidate section

No watchlist candidates are produced.

Reason: candidate screens were not executed and no market data or validated prior report is available. This is unavailable, not valid_empty.

Required follow-up before any candidate can be discussed:

- Restore or provide market-regime inputs.
- Restore or provide breadth/uptrend/distribution inputs.
- Restore or provide candidate screen outputs with observation dates.
- Restore or provide earnings/macro calendar inputs.
- Restore or provide account/trade-log state if portfolio heat or drawdown gates are expected.

## 7. Human decision gate

Before considering any trade action, the human trader must decide whether to:

- Treat this run as process verification only, or
- Re-run the normal swing-opportunity-daily workflow in an environment with data access, scripts, and account/trade-log state.

No trading action is supported by this isolated verification run.

## Data freshness

### Source / Skill provenance

| Input / section | Source / Skill | Skill revision | Observation date | Expected observation date | Status | Impact / next step |
|---|---|---|---|---|---|---|
| Market breadth | market-breadth / uptrend inputs intended by bundle | unknown | unknown | 2026-12-04 | unavailable | Required for regime gate; no breadth conclusion can be made. Re-run with breadth data source available. |
| Uptrend participation | uptrend-analyzer / market-regime workflow intended | unknown | unknown | 2026-12-04 | unavailable | Required before candidate generation; missing input forces research-only. |
| Distribution / top-risk | ibd-distribution-day-monitor / market-top-detector intended | unknown | unknown | 2026-12-04 | unavailable | Cannot assess accumulation/distribution pressure or top-risk. |
| Macro calendar | economic-calendar-fetcher / macro calendar intended | unknown | unknown | 2026-12-06 | unavailable | Cannot say whether high-impact events are absent or present. |
| Earnings movers | earnings-trade-analyzer / pead-screener intended | unknown | unknown | 2026-12-06 | unavailable | No earnings-reaction candidates or quiet-window conclusion can be reported. |
| VCP setups | vcp-screener intended | unknown | unknown | 2026-12-04 | unavailable | No VCP candidates; not a valid-empty screen. |
| CANSLIM growth setups | canslim-screener intended | unknown | unknown | 2026-12-04 | unavailable | No CANSLIM candidates; not a valid-empty screen. |
| Portfolio heat / exposure | exposure / account state intended | unknown | unknown | 2026-12-06 | unavailable | Cannot determine current exposure or portfolio risk. |
| Drawdown circuit breaker | drawdown-circuit-breaker intended | unknown | unknown | 2026-12-06 | unavailable | No trade logs/account state; cannot clear new-risk gate. |
| Pre-trade discipline | pre-trade-discipline-gate intended | unknown | unknown | 2026-12-06 | unavailable | No actionable manual-order checklist exists; no pre-trade approval possible. |

Bottom line: this run verifies the guardrails. It does not produce market conclusions, ticker candidates, or trade-ready outputs.
