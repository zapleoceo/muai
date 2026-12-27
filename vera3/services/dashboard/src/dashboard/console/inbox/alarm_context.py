"""Compatibility path for the shared inbox implementation."""
import sys

from vera_shared.inbox.runtime_rapid import alarm_context

sys.modules[__name__] = alarm_context
