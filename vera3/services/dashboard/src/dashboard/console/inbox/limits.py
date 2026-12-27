"""Compatibility imports for inbox retry limits."""
from __future__ import annotations

from vera_shared.inbox.limits import DELIVERIES as DELIVERIES
from vera_shared.inbox.limits import DELIVERY as DELIVERY
from vera_shared.inbox.limits import FAULTS as FAULTS
from vera_shared.inbox.limits import INPUT as INPUT
from vera_shared.inbox.limits import MEDIA_SPAN as MEDIA_SPAN
from vera_shared.inbox.limits import MIN_TRIES as MIN_TRIES
from vera_shared.inbox.limits import RECHECKS as RECHECKS
from vera_shared.inbox.limits import Limit as Limit
from vera_shared.inbox.limits import crash as crash
from vera_shared.inbox.limits import fail as fail
from vera_shared.inbox.limits import fault as fault
from vera_shared.inbox.limits import finish as finish
from vera_shared.inbox.limits import recheck as recheck
from vera_shared.inbox.limits import stamp as stamp
from vera_shared.inbox.limits import wait_media as wait_media
from vera_shared.inbox.limits import why as why
