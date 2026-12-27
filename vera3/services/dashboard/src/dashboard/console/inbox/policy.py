"""Compatibility import for vera_shared.inbox.read_policy."""
import sys

from vera_shared.inbox import read_policy

sys.modules[__name__] = read_policy
