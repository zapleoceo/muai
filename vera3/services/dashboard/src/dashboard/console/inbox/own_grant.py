"""Compatibility path for the shared inbox implementation."""
import sys

from vera_shared.inbox.runtime_rapid import own_grant

sys.modules[__name__] = own_grant
