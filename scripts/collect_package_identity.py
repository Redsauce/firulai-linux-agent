#!/usr/bin/env python3
"""Standalone, read-only Linux package evidence collection; never runs package files.

Only writes a new JSON report. No network, sudo, installation or service changes.
The report is diagnostic evidence, not a matcher verdict or proof of absence.
"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import time

PREFIXES = ('/bin/', '/sbin/', '/usr/bin/', '/usr/sbin/', '/usr/libexec/')
MAX_FILE = 8 * 1024 * 1024


def command(arguments):
    result = subprocess.run(arguments, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=20, env={**os.environ, 'LC_ALL': 'C'})
    if result.returncode:
        raise RuntimeError('Package query failed: ' + ' '.join(arguments[:2]))
    if len(result.stdout) > 4 * 1024 * 1024:
        raise RuntimeError('Package query exceeded output limit')
    return result.stdout


def package_info(package, manager):
    if manager == 'dpkg':
        fmt = '${Package}\t${Version}\t${Architecture}\t${source:Package}\t${source:Version}\t${db:Status-Status}\n'
        records = command(['dpkg-query', '-W', '-f=' + fmt, '--', package]).splitlines()
        if len(records) != 1:
            raise RuntimeError('Package identity is ambiguous')
        fields = records[0].split('\t')
        if len(fields) != 6 or fields[0] != package or fields[5] != 'installed':
            raise RuntimeError('Requested package is not installed')
        return dict(package=fields[0], version=fields[1], architecture=fields[2],
                    source_package=fields[3] or fields[0], source_version=fields[4] or fields[1])
    text = command(['pacman', '-Qi', '--', package])
    fields = {}
    for line in text.splitlines():
        if ':' in line and not line.startswith(' '):
            key, value = line.split(':', 1)
            fields[key.strip()] = value.strip()
    if fields.get('Name') != package or not fields.get('Version') or not fields.get('Architecture'):
        raise RuntimeError('Package identity is missing or ambiguous')
    # pacman does not establish an independent source-package identity here.
    return dict(package=package, version=fields['Version'], architecture=fields['Architecture'],
                package_description=fields.get('Description'), package_url=fields.get('URL'),
                packager=fields.get('Packager'), build_date=fields.get('Build Date'))


def fingerprint(path, budget):
    path = Path(path)
    if time.monotonic() >= budget['deadline']:
        return dict(error='time_limit')
    try:
        if path.is_symlink():
            return dict(error='symlink_not_measured', resolved_path=str(path.resolve()))
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(str(path), flags), 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                return dict(error='not_regular_file')
            if before.st_size > min(MAX_FILE, budget['bytes']):
                return dict(error='size_limit')
            digest, length = hashlib.sha256(), 0
            while True:
                if time.monotonic() >= budget['deadline']:
                    return dict(error='time_limit')
                chunk = stream.read(65536)
                if not chunk:
                    break
                budget['bytes'] -= len(chunk)
                length += len(chunk)
                if length > before.st_size or budget['bytes'] < 0:
                    return dict(error='file_changed_or_size_limit')
                digest.update(chunk)
            after = os.fstat(stream.fileno())
        current = path.stat()
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        # Windows Python may expose different ctime semantics through fstat
        # and path.stat. Keep the descriptor change check, and compare the
        # same inode, size and mtime when checking the path on that platform.
        path_identity = lambda s: identity(s)[:-1] if os.name == 'nt' else identity(s)
        if path.is_symlink() or identity(before) != identity(after) or path_identity(after) != path_identity(current):
            return dict(error='file_changed')
        return dict(sha256=digest.hexdigest(), size_bytes=length,
                    mtime_ns=after.st_mtime_ns, resolved_path=str(path.resolve()))
    except OSError as exc:
        return dict(error=type(exc).__name__)


def collect(package, manager):
    observed = time.time()
    before = package_info(package, manager)
    query = ['dpkg-query', '-L', '--', package] if manager == 'dpkg' else ['pacman', '-Qlq', '--', package]
    listing = command(query)
    paths = sorted(set(line for line in listing.splitlines()
                       if line.startswith(PREFIXES) and not line.endswith('/')))
    if len(paths) > 512:
        raise RuntimeError('Package exceeds 512 command paths; use a scoped collection')
    rows = []
    budget = dict(bytes=128 * 1024 * 1024, deadline=time.monotonic() + 45)
    for value in paths:
        if len(value) > 1024 or any(ord(c) < 32 for c in value) or os.path.normpath(value) != value:
            raise RuntimeError('Invalid package-owned path')
        path = Path(value)
        try:
            mode = path.stat().st_mode
            if stat.S_ISDIR(mode):
                continue
            executable = stat.S_ISREG(mode) and bool(mode & 0o111)
            row = dict(path=value, present=True, executable=executable)
            if executable:
                row.update(fingerprint(path, budget))
        except OSError as exc:
            row = dict(path=value, present=None, executable=None, error=type(exc).__name__)
        rows.append(row)
    after = package_info(package, manager)
    listing_after = command(query)
    unchanged = before == after and listing == listing_after
    release = {}
    for line in Path('/etc/os-release').read_text().splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            if key in ('ID', 'VERSION_ID', 'VERSION_CODENAME', 'PRETTY_NAME'):
                release[key] = value.strip('"')
    return dict(schema='firulai-package-identity-audit-v1', hostname=platform.node(),
                os_release=release, kernel=platform.release(), manager=manager, package=before,
                observed_at=observed, finished_at=time.time(), package_unchanged=unchanged,
                package_after=after if not unchanged else None, files=rows,
                hashed_files=sum('sha256' in row for row in rows),
                incomplete_files=sum(bool(row.get('error')) for row in rows),
                coverage='package_owned_command_paths_only', absence_verified=False,
                automatic_exclusion_authorized=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--package', required=True)
    parser.add_argument('--manager', choices=('dpkg', 'pacman'))
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if platform.system() != 'Linux':
        parser.error('Run this script on the affected Linux machine')
    if not re.fullmatch(r'[a-z0-9][a-z0-9+_.-]{0,127}', args.package):
        parser.error('Invalid package name')
    manager = args.manager
    if not manager:
        available = [m for m, binary in [('dpkg', 'dpkg-query'), ('pacman', 'pacman')] if shutil.which(binary)]
        if len(available) != 1:
            parser.error('Specify --manager dpkg or --manager pacman')
        manager = available[0]
    hostname = re.sub(r'[^A-Za-z0-9_.-]', '_', platform.node())[:64]
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    output = args.output or Path('firulai-identity-' + hostname + '-' + stamp + '.json')
    if output.exists():
        parser.error('Output already exists; it will not be overwritten')
    try:
        report = collect(args.package, manager)
        with output.open('x', encoding='utf8') as stream:
            json.dump(report, stream, ensure_ascii=True, indent=2)
            stream.write('\n')
        print(str(output.resolve()))
        print('Hashed: %s; incomplete: %s; package unchanged: %s' %
              (report['hashed_files'], report['incomplete_files'], report['package_unchanged']))
        return 0 if report['package_unchanged'] and not report['incomplete_files'] else 2
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print('Collection failed: ' + str(exc), file=__import__('sys').stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
