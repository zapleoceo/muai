"""Compatibility import for vera_shared.inbox.delivery.delivery."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery import (
        SERVER_DISPATCHER as SERVER_DISPATCHER,
    )
    from vera_shared.inbox.delivery.delivery import (
        _advance as _advance,
    )
    from vera_shared.inbox.delivery.delivery import (
        deliver as deliver,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
