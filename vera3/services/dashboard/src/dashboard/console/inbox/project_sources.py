"""Compatibility path for the shared inbox implementation."""
import sys

from vera_shared.inbox.runtime_rapid import project_sources

sys.modules[__name__] = project_sources
