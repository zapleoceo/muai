"""Compatibility import for vera_shared.inbox.delivery.coordinator."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import coordinator as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.coordinator import (
        _NAMES as _NAMES,
    )
    from vera_shared.inbox.delivery.coordinator import (
        _RESERVE as _RESERVE,
    )
    from vera_shared.inbox.delivery.coordinator import (
        RECIPIENT as RECIPIENT,
    )
    from vera_shared.inbox.delivery.coordinator import (
        Pick as Pick,
    )
    from vera_shared.inbox.delivery.coordinator import (
        _offered as _offered,
    )
    from vera_shared.inbox.delivery.coordinator import (
        choose as choose,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
