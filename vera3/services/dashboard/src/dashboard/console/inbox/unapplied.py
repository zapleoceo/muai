"""Compatibility path for the shared inbox implementation."""
import sys

from vera_shared.inbox.runtime_rapid import unapplied

sys.modules[__name__] = unapplied
