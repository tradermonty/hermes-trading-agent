Run the monthly trading process review.

Timezone label for the report: {{TIMEZONE}}.

Required output:
1. What worked.
2. What failed.
3. Setup-level patterns.
4. Process mistakes versus acceptable losses.
5. Hypotheses to test.
6. Skill/workflow improvements.
7. Next-month operating rules, each marked accept, modify, defer, or journal-only for the human to decide.

Use trade memory and postmortem skills when available. When closed-trade records exist, run trade-performance-coach after the postmortem to review process adherence, risk discipline, execution quality, and behavior patterns. If the coach is unavailable or there are no closed-trade records, state that and continue without it. The human's approval records the accept/modify/defer/journal-only decision but does not activate a rule; activation is a separate, explicit step in pre-trade-discipline-gate (`manage_approved_rules.py activate`). Do not report a rule as active unless that step has been run. If trade logs are missing, ask for the minimal input needed.

When manual decision records exist (`hermes-trading review summary` output or the saved summary), count passes, waits, data issues and expired cases in the denominators, not only trades taken. A rule you draft is a proposal: never change a rule candidate's state; the human does that at a terminal.
