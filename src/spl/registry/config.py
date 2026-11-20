import os
from dataclasses import dataclass, field

from pydantic import TypeAdapter

from src.spl.ingestion.wire import Identifier


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    key_id: str
    client_key: bytes = field(repr=False)
    fingerprint_key: bytes = field(repr=False)
    audit_key: bytes = field(repr=False)
    service_id: str
    client_instance_id: str
    profile_id: str

    @classmethod
    def load(cls):
        keys = [bytes.fromhex(os.environ['SPL_' + name + '_KEY']) for name in ('CLIENT', 'FINGERPRINT', 'AUDIT')]
        if any(len(key) < 32 for key in keys) or len(set(keys)) != len(keys):
            raise ValueError('THREE_DISTINCT_KEYS_REQUIRED')
        identifier = TypeAdapter(Identifier)
        values = [identifier.validate_python(os.environ['SPL_' + name]) for name in
                  ('KEY_ID', 'SERVICE_ID', 'CLIENT_INSTANCE_ID', 'PROFILE_ID')]
        return cls(os.environ['SPL_DATABASE_URL'], values[0], *keys, *values[1:])

    @property
    def identity(self):
        return {'service_id': self.service_id, 'client_instance_id': self.client_instance_id,
                'profile_id': self.profile_id}
