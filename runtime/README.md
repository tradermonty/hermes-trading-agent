# hermes-trading-runtime

Runtime package for the `trading-research-assistant` Hermes profile. It lives
in the same repository as the profile but installs separately, so it runs
from any working directory, not only from a source checkout.

```bash
python3.11 -m pip install "<profile-or-repo>/runtime"   # Python 3.11+
hermes-trading doctor            # key-free diagnosis
hermes-trading example           # synthetic example, no API keys
hermes-trading state init        # create the profile-external state layout
hermes-trading market session    # New York market state; degraded without a calendar
# with the [alpaca] extra, as the broker adapter's user (read-only, no orders):
hermes-trading alpaca capture    # account, positions, orders, activities, calendar, clock
hermes-trading alpaca normalize --capture <id>   # CTS normalizer on a complete capture
```

Design, settings and the upgrade/rollback procedure are in
`docs/10-runtime-integration.md` at the repository root.
