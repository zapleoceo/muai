"""Compatibility import for vera_shared.inbox.delivery.delivery_wait."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery_wait as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery_wait import (
        _wait_with_server as _wait_with_server,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
