import time
import uuid

from pydantic import BaseModel, ConfigDict, Field

from src.spl.ingestion.wire import Fault, Identifier, Scope, stamp


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    policy_version: Identifier
    tools: list[Identifier] = Field(max_length=40)
    recipients: list[Identifier] = Field(max_length=40)
    review_threshold: int = Field(ge=0, le=100)
    review_seconds: int = Field(ge=1, le=900)


def _active_key(settings, profile_id):
    return 'active_profile' if profile_id == settings.profile_id else f'active_profile:{profile_id}'


def current(store, connection, settings, profile_id=None):
    profile_id = profile_id or settings.profile_id
    active = store.get(connection, 'control', _active_key(settings, profile_id))
    if active is None and profile_id == settings.profile_id:
        # Legacy single-profile key from before per-service profiles.
        active = store.get(connection, 'control', 'active_profile')
    if active is None:
        raise Fault(503, 'PROFILE_UNAVAILABLE')
    profile = store.get(connection, 'profile', active.body['profile_version']).body
    if profile['profile_id'] != profile_id:
        raise Fault(503, 'REGISTRY_MISMATCH')
    if any(profile[key] != value for key, value in settings.identity.items() if key != 'profile_id'):
        raise Fault(503, 'REGISTRY_MISMATCH')
    return profile


def public(profile):
    return {key: profile[key] for key in Scope.model_fields}


def new_profile(store, connection, settings, config, actor, reason, expected=None, profile_id=None):
    profile_id = profile_id or settings.profile_id
    key = _active_key(settings, profile_id)
    active = store.get(connection, 'control', key)
    if active is None and profile_id == settings.profile_id:
        active = store.get(connection, 'control', 'active_profile')
    previous = active.body['profile_version'] if active else None
    if previous != expected:
        raise Fault(409, 'PROFILE_CHANGED')
    version = uuid.uuid4().hex
    identity = {**settings.identity, 'profile_id': profile_id}
    profile = {**identity, **config.model_dump(), 'profile_version': version,
               'created_at': stamp(time.time()), 'actor': actor, 'reason': reason}
    store.put(connection, 'profile', version, profile)
    store.append(connection, 'PROFILE_CHANGED', version, actor=actor, reason=reason, before=previous)
    if active:
        store.replace(connection, 'control', key, {'profile_version': version})
    else:
        store.put(connection, 'control', key, {'profile_version': version})
    return profile
