"""Compatibility import for vera_shared.inbox.delivery.delivery_safety."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery_safety as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery_safety import (
        _lease_proof as _lease_proof,
    )
    from vera_shared.inbox.delivery.delivery_safety import (
        _private_wait as _private_wait,
    )
    from vera_shared.inbox.delivery.delivery_safety import (
        _safe as _safe,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
