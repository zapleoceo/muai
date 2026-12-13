"""Common OAuth grant primitives."""
from vera_shared.db.oauth_grants import expiry_after, grant_alive, grant_hash

__all__ = ["expiry_after", "grant_alive", "grant_hash"]
