"""Compatibility import for vera_shared.office.pm_recovery."""

import sys
from typing import TYPE_CHECKING

from vera_shared.office import pm_recovery as _implementation

if TYPE_CHECKING:
    from vera_shared.office.pm_recovery import (
        _blocked_by_dependency as _blocked_by_dependency,
    )
    from vera_shared.office.pm_recovery import (
        _busy_elsewhere as _busy_elsewhere,
    )
    from vera_shared.office.pm_recovery import (
        _dependency_block as _dependency_block,
    )
    from vera_shared.office.pm_recovery import (
        _early as _early,
    )
    from vera_shared.office.pm_recovery import (
        _event_came as _event_came,
    )
    from vera_shared.office.pm_recovery import (
        _event_counts as _event_counts,
    )
    from vera_shared.office.pm_recovery import (
        _held_back as _held_back,
    )
    from vera_shared.office.pm_recovery import (
        _may_return as _may_return,
    )
    from vera_shared.office.pm_recovery import (
        _parked_for_quota as _parked_for_quota,
    )
    from vera_shared.office.pm_recovery import (
        _scheduled_return as _scheduled_return,
    )
    from vera_shared.office.pm_recovery import (
        _taken as _taken,
    )
    from vera_shared.office.pm_recovery import (
        is_external as is_external,
    )
    from vera_shared.office.pm_recovery import (
        ready_for_event as ready_for_event,
    )
    from vera_shared.office.pm_recovery import (
        recover as recover,
    )
    from vera_shared.office.pm_recovery import (
        worth_locking as worth_locking,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
