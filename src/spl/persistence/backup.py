import argparse
import os
import re
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.engine import make_url

DUMP_NAME = re.compile(r'spl-\d{8}T\d{6}Z-[a-f0-9]{32}\.dump')


def snapshot(directory, database_url, now):
    url = make_url(database_url)
    if url.get_backend_name() != 'postgresql' or not url.database:
        raise ValueError('POSTGRES_DATABASE_REQUIRED')
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith(('SPL_', 'PG')):
            environment.pop(name)
    if set(url.query) - {'sslmode', 'sslrootcert'}:
        raise ValueError('BACKUP_DATABASE_OPTIONS_UNSUPPORTED')
    for key, value in {'PGHOST': url.host, 'PGPORT': url.port, 'PGUSER': url.username, 'PGPASSWORD': url.password,
                       'PGDATABASE': url.database, 'PGSSLMODE': url.query.get('sslmode'),
                       'PGSSLROOTCERT': url.query.get('sslrootcert')}.items():
        if value is not None:
            environment[key] = str(value)
    destination = directory / f'spl-{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex}.dump'
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix='.spl-', suffix='.tmp', delete=False) as output:
            temp = Path(output.name)
            subprocess.run(['pg_dump', '--format=custom', '--no-password'], env=environment,
                           stdout=output, stderr=subprocess.DEVNULL, check=True, timeout=900)
        subprocess.run(['pg_restore', '--list', str(temp)], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=60)
        temp.replace(destination)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return destination


def rotate(directory, now, apply=False):
    cutoff = now - timedelta(days=14)
    eligible = []
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_file() or not DUMP_NAME.fullmatch(path.name):
            continue
        try:
            created = datetime.strptime(path.name[4:20], '%Y%m%dT%H%M%SZ').replace(tzinfo=UTC)
        except ValueError:
            continue
        if created < cutoff:
            eligible.append(path)
    if apply:
        for path in eligible:
            path.unlink()
    return len(eligible)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['create', 'rotate'])
    parser.add_argument('directory', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if not args.directory.is_dir() or args.directory.is_symlink():
        parser.error('Provide an existing private backup directory (not a symlink)')
    if args.apply and args.command != 'rotate':
        parser.error('--apply is only for rotation')
    now = datetime.now(UTC)
    try:
        if args.command == 'create':
            result = snapshot(args.directory, os.environ['SPL_DATABASE_URL'], now)
            print(f'Backup created: {result.name}')
        else:
            count = rotate(args.directory, now, args.apply)
            print(f'{"Deleted" if args.apply else "Eligible"} backups: {count}')
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        parser.exit(1, 'BACKUP_OPERATION_FAILED\n')


if __name__ == '__main__':
    main()
