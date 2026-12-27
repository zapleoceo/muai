"""Compatibility import for vera_shared.inbox.delivery.device_delivery."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import device_delivery as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.device_delivery import (
        deliver_device as deliver_device,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
