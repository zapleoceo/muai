"""Compatibility path for the shared inbox implementation."""
import sys

from vera_shared.inbox.runtime_rapid import known_browsers

sys.modules[__name__] = known_browsers
