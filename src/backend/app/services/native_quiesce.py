"""Operator-initiated dispatch pauses, kept separate from backoff markers.

Cleanup and collection backoff use the same Redis keys the dispatcher consults.
An operator pause written there is indistinguishable from normal backoff and can
silently hold a project for the whole TTL (a real collection was blocked this
way). Pauses therefore use their own ``native:quiesce:`` namespace, and the
dispatcher checks them explicitly.
"""

QUIESCE_PREFIX = "native:quiesce:"
DEFAULT_TTL_SECONDS = 3600


def cleanup_key(cleanup_id):
    return f"{QUIESCE_PREFIX}cleanup:{cleanup_id}"


def collection_key(domain_id, project_id):
    return f"{QUIESCE_PREFIX}collection:{domain_id}:{project_id}"


def _value(reason):
    return "operator:" + str(reason)


def pause_cleanup(redis, cleanup_id, reason, ttl=DEFAULT_TTL_SECONDS):
    redis.set(cleanup_key(cleanup_id), _value(reason), ex=int(ttl))


def pause_collection(redis, domain_id, project_id, reason, ttl=DEFAULT_TTL_SECONDS):
    redis.set(collection_key(domain_id, project_id), _value(reason), ex=int(ttl))


def resume_cleanup(redis, cleanup_id):
    redis.delete(cleanup_key(cleanup_id))


def resume_collection(redis, domain_id, project_id):
    redis.delete(collection_key(domain_id, project_id))


def cleanup_paused(redis, cleanup_id):
    return redis.get(cleanup_key(cleanup_id)) is not None


def collection_paused(redis, domain_id, project_id):
    return redis.get(collection_key(domain_id, project_id)) is not None
