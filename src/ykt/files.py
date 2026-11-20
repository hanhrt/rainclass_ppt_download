import hashlib
import os
import re
import sqlite3
import tempfile
import unicodedata
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from pypdf import PdfReader

from .terminal import Progress


def safe_name(text):
    text = unicodedata.normalize('NFC', text)
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', '＿', text).strip(' .')
    return text.encode()[:150].decode(errors='ignore').strip(' .') or '未命名'


def count_pages(file, suffix):
    if suffix == '.pdf':
        return len(PdfReader(file).pages)
    if suffix == '.pptx':
        with ZipFile(file) as deck:
            root = ElementTree.fromstring(deck.read('ppt/presentation.xml'))
        return len(root.findall('./{*}sldIdLst/{*}sldId'))
    return None


def digest(path):
    sha = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            sha.update(block)
    return sha.hexdigest()


class Library:
    def __init__(self, database, root):
        self.root = root.resolve()
        self.db = sqlite3.connect(str(database))
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS courses (
                root TEXT, course TEXT, folder TEXT,
                PRIMARY KEY(root, course), UNIQUE(root, folder)
            );
            CREATE TABLE IF NOT EXISTS saved (
                root TEXT, course TEXT, material TEXT, version TEXT,
                file TEXT, bytes INTEGER,
                PRIMARY KEY(root, course, material, version)
            );
        """)

    def close(self):
        self.db.close()

    def saved(self, course, item):
        found = self.db.execute(
            'SELECT file, bytes FROM saved WHERE root=? AND course=? AND material=? AND version=?',
            (str(self.root), course.path, self.material_key(item), item.date),
        ).fetchone()
        if not found:
            return False
        try:
            return (self.root / found[0]).stat().st_size == found[1]
        except FileNotFoundError:
            return False

    @staticmethod
    def material_key(item):
        if item.deck_count > 1:
            return f'{item.kind}:{item.path}:deck:{item.deck_id or item.deck_index}'
        return f'{item.kind}:{item.path}:{item.link_index}'

    def folder(self, course, *, shared_name):
        root = str(self.root)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            existing = self.db.execute(
                'SELECT folder FROM courses WHERE root=? AND course=?', (root, course.path)
            ).fetchone()
            if existing:
                return self.root / existing[0]
            base = safe_name(course.name)
            if shared_name:
                base = safe_name(f'{course.name}-{course.teacher}')
            folder = base
            attempt = 0
            used = {row[0].casefold() for row in self.db.execute(
                'SELECT folder FROM courses WHERE root=?', (root,))}
            while folder.casefold() in used:
                attempt += 1
                group = safe_name(course.group).encode()[:80].decode(errors='ignore')
                folder = f'{base}（{group}）' if attempt == 1 else f'{base}（{attempt}）'
            self.db.execute('INSERT INTO courses VALUES (?,?,?)', (root, course.path, folder))
        return self.root / folder

    def save(self, course, item, source, suffix, name, *, shared_name, progress):
        folder = self.folder(course, shared_name=shared_name)
        if self.root not in folder.resolve().parents:
            raise ValueError('课程文件夹指向保存目录以外的位置。')
        folder.mkdir(parents=True, exist_ok=True)
        stem = safe_name(Path(name).stem if name.lower().endswith(suffix) else name)
        target = folder / f'{stem}{suffix}'
        size = source.stat().st_size
        if not size:
            raise ValueError('收到的文件为空。')
        fd, temporary = tempfile.mkstemp(prefix='.雨课堂-', suffix='.part', dir=str(folder))
        temporary = Path(temporary)
        try:
            with os.fdopen(fd, 'wb') as destination, source.open('rb') as content:
                written = 0
                for block in iter(lambda: content.read(1024 * 1024), b''):
                    destination.write(block)
                    written += len(block)
                    progress.update(written, size, f'写入 {written / 1024**2:.1f}/{size / 1024**2:.1f} MiB')
                destination.flush()
                os.fsync(destination.fileno())
            attempt = 0
            while True:
                try:
                    os.link(str(temporary), str(target))
                    break
                except FileExistsError:
                    if (not target.is_symlink() and target.is_file()
                            and target.stat().st_size == size and digest(target) == digest(temporary)):
                        break
                    attempt += 1
                    detail = f'{item.pages}页' if item.pages else item.date[:10] or '另一版本'
                    detail = detail if attempt == 1 else f'{detail}-{attempt}'
                    target = folder / f'{stem}（{detail}）{suffix}'
            with self.db:
                self.db.execute(
                    'INSERT OR REPLACE INTO saved VALUES (?,?,?,?,?,?)',
                    (str(self.root), course.path, self.material_key(item), item.date,
                     str(target.relative_to(self.root)), size),
                )
            return target
        finally:
            temporary.unlink(missing_ok=True)
