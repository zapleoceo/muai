"""Compatibility import for vera_shared.inbox.delivery.delivery_issue."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery_issue as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery_issue import (
        ACK as ACK,
    )
    from vera_shared.inbox.delivery.delivery_issue import (
        CHECK as CHECK,
    )
    from vera_shared.inbox.delivery.delivery_issue import (
        PRINCIPALS as PRINCIPALS,
    )
    from vera_shared.inbox.delivery.delivery_issue import (
        _record_sent as _record_sent,
    )
    from vera_shared.inbox.delivery.delivery_issue import (
        issue as issue,
    )
    from vera_shared.inbox.delivery.delivery_issue import (
        issue_initial_pm as issue_initial_pm,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
