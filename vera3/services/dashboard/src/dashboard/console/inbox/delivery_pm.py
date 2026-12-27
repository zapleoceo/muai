"""Compatibility import for vera_shared.inbox.delivery.delivery_pm."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery_pm as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery_pm import (
        _complete_pm_issue as _complete_pm_issue,
    )
    from vera_shared.inbox.delivery.delivery_pm import (
        _deliver_pm as _deliver_pm,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
