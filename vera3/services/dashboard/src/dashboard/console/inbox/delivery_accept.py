"""Compatibility import for vera_shared.inbox.delivery.delivery_accept."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery_accept as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery_accept import (
        _accepted as _accepted,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
