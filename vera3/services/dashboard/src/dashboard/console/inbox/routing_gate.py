"""Compatibility import for vera_shared.inbox.routing_gate."""
import sys

from vera_shared.inbox import routing_gate

sys.modules[__name__] = routing_gate
