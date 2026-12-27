"""Compatibility path for the shared inbox jobs."""
import sys

from vera_shared.inbox import jobs

sys.modules[__name__] = jobs
