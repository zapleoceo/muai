"""Compatibility path for the shared inbox receipt store."""
import sys

from vera_shared.inbox import receipt_store

sys.modules[__name__] = receipt_store
