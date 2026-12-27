"""Compatibility import for vera_shared.inbox.delivery.delivery_hold."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery_hold as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery_hold import (
        HOLD_CHECK as HOLD_CHECK,
    )
    from vera_shared.inbox.delivery.delivery_hold import (
        _hold as _hold,
    )
    from vera_shared.inbox.delivery.delivery_hold import (
        _withdrawn as _withdrawn,
    )
    from vera_shared.inbox.delivery.delivery_hold import (
        shared as shared,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
