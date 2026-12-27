"""Compatibility import for vera_shared.inbox.delivery.assignment."""

import sys
from typing import TYPE_CHECKING

from vera_shared.inbox.delivery import assignment as _implementation

if TYPE_CHECKING:
    from vera_shared.inbox.delivery.assignment import (
        _FRESH as _FRESH,
    )
    from vera_shared.inbox.delivery.assignment import (
        _KNOWN as _KNOWN,
    )
    from vera_shared.inbox.delivery.assignment import (
        Assignee as Assignee,
    )
    from vera_shared.inbox.delivery.assignment import (
        _Alive as _Alive,
    )
    from vera_shared.inbox.delivery.assignment import (
        _alive as _alive,
    )
    from vera_shared.inbox.delivery.assignment import (
        _name as _name,
    )
    from vera_shared.inbox.delivery.assignment import (
        _paused as _paused,
    )
    from vera_shared.inbox.delivery.assignment import (
        _Session as _Session,
    )
    from vera_shared.inbox.delivery.assignment import (
        _sessions as _sessions,
    )
    from vera_shared.inbox.delivery.assignment import (
        assignee as assignee,
    )
    from vera_shared.inbox.delivery.assignment import (
        barred_author as barred_author,
    )
    from vera_shared.inbox.delivery.assignment import (
        denied as denied,
    )
    from vera_shared.inbox.delivery.assignment import (
        unproven as unproven,
    )

# Both entry points must share globals for callers that replace a collaborator.
sys.modules[__name__] = _implementation
