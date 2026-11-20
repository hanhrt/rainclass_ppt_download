import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .auth import remember


ACCOUNT_KEY = re.compile(r'(?:site-[a-f0-9]{64}|local-[a-f0-9]{32})')


@dataclass(frozen=True)
class Account:
    key: str
    name: str
    session_path: Path
    downloads_path: Path


class AccountStore:
    def __init__(self, state_dir):
        self.state_dir = Path(state_dir)
        self.directory = self.state_dir / 'accounts'

    def list_accounts(self):
        profiles = self._profiles()
        accounts = [account for account, _ in profiles]
        legacy_session = self.state_dir / 'session.json'
        if legacy_session.is_file() and not any(meta.get('legacy_imported') for _, meta in profiles):
            accounts.append(Account('legacy', '原先保存的账号', legacy_session,
                                    self.state_dir / 'downloads.sqlite3'))
        return sorted(accounts, key=lambda account: (account.name.casefold(), account.key))

    def save(self, context, name, identity, previous=None):
        profiles = self._profiles()
        identifier = str(identity).strip() if identity is not None else ''
        site_key = 'site-' + hashlib.sha256(identifier.encode()).hexdigest() if identifier else ''
        existing, metadata = next(
            ((account, meta) for account, meta in profiles
             if previous is not None and account.key == previous.key),
            (None, {}),
        )
        if existing is None and site_key:
            existing, metadata = next(
                ((account, meta) for account, meta in profiles
                 if account.key == site_key or meta.get('site_key') == site_key),
                (None, {}),
            )

        key = existing.key if existing else site_key or f'local-{uuid4().hex}'
        folder = self.directory / key
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(mode=0o700, exist_ok=True)
        label = ' '.join(''.join(char if char.isprintable() else ' ' for char in (name or '')).split())
        label = label[:100] or (existing.name if existing else '雨课堂账号')
        account = Account(key, label, folder / 'session.json', folder / 'downloads.sqlite3')

        importing = previous is not None and previous.key == 'legacy'
        if importing and previous.downloads_path.is_file() and not account.downloads_path.exists():
            self._copy_database(previous.downloads_path, account.downloads_path)
        remember(context, account.session_path)
        self._write_metadata(folder / 'profile.json', {
            'name': account.name,
            'site_key': site_key or metadata.get('site_key', ''),
            'legacy_imported': importing or bool(metadata.get('legacy_imported')),
        })
        return account

    def _profiles(self):
        if not self.directory.is_dir():
            return []
        profiles = []
        for folder in self.directory.iterdir():
            session = folder / 'session.json'
            if not ACCOUNT_KEY.fullmatch(folder.name) or not session.is_file():
                continue
            try:
                metadata = json.loads((folder / 'profile.json').read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(metadata, dict) or not isinstance(metadata.get('name'), str):
                continue
            account = Account(folder.name, metadata['name'], session, folder / 'downloads.sqlite3')
            profiles.append((account, metadata))
        return profiles

    @staticmethod
    def _write_metadata(path, metadata):
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.profile-', delete=False) as output:
            temporary = Path(output.name)
            try:
                json.dump(metadata, output, ensure_ascii=False)
                output.flush()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _copy_database(source, target):
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.downloads-', delete=False) as output:
            temporary = Path(output.name)
        try:
            with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as original:
                with closing(sqlite3.connect(temporary)) as destination:
                    original.backup(destination)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
