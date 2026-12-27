"""Compatibility import for vera_shared.inbox.delivery.pickup_backoff."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import pickup_backoff as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.pickup_backoff import (
        _CLAIMS as _CLAIMS,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        EXHAUSTED as EXHAUSTED,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        LIMIT as LIMIT,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        MARGIN as MARGIN,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        MISSES as MISSES,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        PAUSES as PAUSES,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        RETRY as RETRY,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        UNREAD as UNREAD,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        WAIT as WAIT,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _asked as _asked,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _Backoff as _Backoff,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _binding as _binding,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _bindings as _bindings,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _contact_since as _contact_since,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _next as _next,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _poll as _poll,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _read_since as _read_since,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _unread_until as _unread_until,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        _visit as _visit,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        assess as assess,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        assigned_at as assigned_at,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        closes_at as closes_at,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        forget as forget,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        reason as reason,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        settle as settle,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        unavailable as unavailable,
    )
    from vera_shared.inbox.delivery.pickup_backoff import (
        unread_until as unread_until,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
