"""Compatibility import for vera_shared.inbox.delivery.delivery_reoffer."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery_reoffer as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery_reoffer import (
        _recover_offer as _recover_offer,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
