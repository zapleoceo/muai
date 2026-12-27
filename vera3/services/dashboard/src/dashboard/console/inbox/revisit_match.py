"""Compatibility path for the shared inbox implementation."""
import sys

from vera_shared.inbox.runtime_rapid import revisit_match

sys.modules[__name__] = revisit_match
