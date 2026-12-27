"""Compatibility import for vera_shared.inbox.delivery.delivery_reroute."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import delivery_reroute as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.delivery_reroute import (
        _reroute as _reroute,
    )
    from vera_shared.inbox.delivery.delivery_reroute import (
        _retry_automatic as _retry_automatic,
    )
    from vera_shared.inbox.delivery.delivery_reroute import (
        _role as _role,
    )
    from vera_shared.inbox.delivery.delivery_reroute import (
        _unfit_name as _unfit_name,
    )
    from vera_shared.inbox.delivery.delivery_reroute import (
        _warn_owner as _warn_owner,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
