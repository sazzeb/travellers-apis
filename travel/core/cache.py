from redis import Redis

from .settings import settings

destination_cache = Redis.from_url(
    str(settings.redis_url), socket_connect_timeout=1, socket_timeout=1
)
