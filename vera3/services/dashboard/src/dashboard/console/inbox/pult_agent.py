"""Compatibility path for the shared inbox implementation."""
import sys

from vera_shared.inbox.runtime_rapid import pult_agent

sys.modules[__name__] = pult_agent
