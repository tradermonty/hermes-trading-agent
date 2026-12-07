"""VCP shadow monitoring scaffold (HERMES-07).

The judge is CTS ``vcp-intraday-entry``; this package only builds its input,
runs it, records what it said and delivers live ``ALERT_READY`` results to a
local outbox. Nothing here sends, changes or cancels orders, and the
capability stays off until the pinned CTS revision ships the skill
(``contract.check_availability``).
"""
