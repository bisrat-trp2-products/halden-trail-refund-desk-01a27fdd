"""Load the mold (the product's design basis) and expose its policy numbers.

All money is in US cents (the world uses minor units). Every value in mold.json carries its
source: a logged conversation answer, the policy page, or a marked DEFAULT with a reason.
"""

import json
import os
from dataclasses import dataclass, field
from datetime import date


@dataclass
class Policy:
    version: str = "1.0.0"
    refund_window_days: int = 30          # R1
    late_window_days: int = 60            # R2
    defect_cover_days: int = 365          # R3
    label_fee_cents: int = 800            # R5
    incomplete_deduction_pct: int = 15    # R7
    approval_limit_cents: int = 25000     # R10 (strictly above waits)
    handoff_returns_over: int = 3         # R11 (more than 3 in the window)
    handoff_returns_days: int = 90        # R11
    late_credit_bonus_pct: int = 0        # change order: +10% on late-return credit, after label fee
    holiday_window_days: int | None = None  # change order: 45 days ...
    holiday_from: str | None = None       # ... for deliveries from this date (MM-DD) ...
    holiday_to: str | None = None         # ... to this date (MM-DD), inclusive
    approval_channel: str = "refund-approvals"
    refund_notify_channel: str | None = None  # change order: also post every refund in this channel
    signature: str = "Halden Trail Support"
    timezone: str = "America/New_York"
    extra: dict = field(default_factory=dict)

    def window_for(self, delivered: date) -> int:
        """Full-refund window for an order delivered on this date (holiday rule if active)."""
        if self.holiday_window_days and self.holiday_from and self.holiday_to:
            start = date(delivered.year, *map(int, self.holiday_from.split("-")))
            end = date(delivered.year, *map(int, self.holiday_to.split("-")))
            if start <= delivered <= end:
                return self.holiday_window_days
        return self.refund_window_days


def load_policy(path: str | None = None) -> Policy:
    """Read mold.json: {"policy": {"name": {"value": ..., "source": ..., "default": bool}}}."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "mold.json")
    with open(path) as f:
        mold = json.load(f)
    values = {k: (v["value"] if isinstance(v, dict) and "value" in v else v)
              for k, v in mold.get("policy", {}).items()}
    known = {k: v for k, v in values.items() if k in Policy.__dataclass_fields__}
    policy = Policy(**known)
    policy.version = mold.get("version", policy.version)
    return policy
