"""Optional Paper execution component (HERMES-09a: intents, authority, ledger).

This package is separate from the research runtime. Nothing outside it
imports it, the ``hermes-trading`` CLI has no command that reaches it, and it
has its own entry point (``hermes-trading-execution``), its own policy file
and its own ledger under ``HERMES_EXECUTION_DIR``.

What 09a provides:

* ``policy``: the execution policy file. Off unless the file exists and says
  ``enabled: true``. Paper only, one account, one strategy, US equity/ETF
  long. Every risk limit is required; a missing one is an error, never
  estimated.
* ``ledger``: a single-writer SQLite ledger bound to that account and
  strategy. Intents and their ``client_order_id`` are committed before any
  send; history is append-only.
* ``gate``: the checks for a new entry (explicit execution authorization,
  complete and attributed reconciliation, quote age, limit and quantity,
  buying power net of reservations, broker equity floor, duplicates, daily
  entries, CTS gate JSON statuses).
* ``entry``: ``prepare_entry`` (check, reserve, persist) and
  ``send_prepared`` (re-check, mark SUBMITTING, then send once).

A research ticket's ``APPROVED`` is never an execution authorization. This
release ships no broker sender: 09b adds the Alpaca Paper sender, order
status, cancels and recovery; 09c adds exits, protection and stop modes.
"""
