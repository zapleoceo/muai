"""Compatibility import for vera_shared.inbox.delivery.selection."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import selection as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.selection import (
        LABELS as LABELS,
    )
    from vera_shared.inbox.delivery.selection import (
        PM as PM,
    )
    from vera_shared.inbox.delivery.selection import (
        PROFILES as PROFILES,
    )
    from vera_shared.inbox.delivery.selection import (
        PROJECTS as PROJECTS,
    )
    from vera_shared.inbox.delivery.selection import (
        SPECIALTIES as SPECIALTIES,
    )
    from vera_shared.inbox.delivery.selection import (
        _account as _account,
    )
    from vera_shared.inbox.delivery.selection import (
        _active as _active,
    )
    from vera_shared.inbox.delivery.selection import (
        _manager as _manager,
    )
    from vera_shared.inbox.delivery.selection import (
        _Route as _Route,
    )
    from vera_shared.inbox.delivery.selection import (
        active_goal as active_goal,
    )
    from vera_shared.inbox.delivery.selection import (
        declared_models as declared_models,
    )
    from vera_shared.inbox.delivery.selection import (
        pickup_request as pickup_request,
    )
    from vera_shared.inbox.delivery.selection import (
        pm_routes as pm_routes,
    )
    from vera_shared.inbox.delivery.selection import (
        presence as presence,
    )
    from vera_shared.inbox.delivery.selection import (
        project_for as project_for,
    )
    from vera_shared.inbox.delivery.selection import (
        project_name as project_name,
    )
    from vera_shared.inbox.delivery.selection import (
        request_pickup as request_pickup,
    )
    from vera_shared.inbox.delivery.selection import (
        reserved_slots as reserved_slots,
    )
    from vera_shared.inbox.delivery.selection import (
        route_reason as route_reason,
    )
    from vera_shared.inbox.delivery.selection import (
        select_executor as select_executor,
    )
    from vera_shared.inbox.delivery.selection import (
        waiting_for as waiting_for,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
