"""Compatibility import for vera_shared.ingest.event_text."""
import sys

from vera_shared.ingest import event_text

sys.modules[__name__] = event_text
