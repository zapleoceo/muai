"""Compatibility import for vera_shared.inbox.delivery.pool_limits."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import pool_limits as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.pool_limits import (
        KIND as KIND,
    )
    from vera_shared.inbox.delivery.pool_limits import (
        MISSES as MISSES,
    )
    from vera_shared.inbox.delivery.pool_limits import (
        OFFERS as OFFERS,
    )
    from vera_shared.inbox.delivery.pool_limits import (
        PAUSE as PAUSE,
    )
    from vera_shared.inbox.delivery.pool_limits import (
        answered as answered,
    )
    from vera_shared.inbox.delivery.pool_limits import (
        closed as closed,
    )
    from vera_shared.inbox.delivery.pool_limits import (
        missed as missed,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
