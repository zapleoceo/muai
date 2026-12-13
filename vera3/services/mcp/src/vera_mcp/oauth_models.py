"""OAuth models are shared with the Telegram resource server.

`room_oauth_grants.source_kind` (migration 079) is the writer role the owner picked at consent."""
from vera_shared.db.models_room_oauth import RoomOAuthClient, RoomOAuthGrant

__all__ = ["RoomOAuthClient", "RoomOAuthGrant"]
