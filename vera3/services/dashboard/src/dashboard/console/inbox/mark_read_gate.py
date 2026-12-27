"""Compatibility path for the shared inbox implementation."""
import sys

from vera_shared.inbox.runtime_rapid import mark_read_gate

sys.modules[__name__] = mark_read_gate
