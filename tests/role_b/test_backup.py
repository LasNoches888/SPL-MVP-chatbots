from datetime import UTC, datetime

import pytest

from src.spl.persistence import backup


def test_rotation_only_removes_expired_spl_dumps(tmp_path):
    now = datetime(2026, 11, 20, tzinfo=UTC)
    old = tmp_path / ('spl-20261105T235959Z-' + '0' * 32 + '.dump')
    boundary = tmp_path / ('spl-20261106T000000Z-' + '1' * 32 + '.dump')
    unrelated = tmp_path / 'manual.dump'
    for path in (old, boundary, unrelated):
        path.touch()
    assert backup.rotate(tmp_path, now) == 1
    assert old.exists()
    assert backup.rotate(tmp_path, now, apply=True) == 1
    assert not old.exists() and boundary.exists() and unrelated.exists()


def test_dump_published_only_after_validation(tmp_path, monkeypatch):
    calls = []

    def run(arguments, **options):
        calls.append(arguments[0])
        if arguments[0] == 'pg_dump':
            assert len(arguments) == 3
            options['stdout'].write(b'test dump')
        else:
            raise OSError('validation failed')

    monkeypatch.setattr(backup.subprocess, 'run', run)
    with pytest.raises(OSError):
        backup.snapshot(tmp_path, 'postgresql+psycopg://localhost/spl', datetime.now(UTC))
    assert calls == ['pg_dump', 'pg_restore']
    assert not list(tmp_path.iterdir())
