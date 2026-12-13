"""OAuth models are shared with the Telegram resource server."""
from vera_shared.db.models_room_oauth import RoomOAuthClient, RoomOAuthGrant

__all__ = ["RoomOAuthClient", "RoomOAuthGrant"]
