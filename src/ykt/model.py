import re
import unicodedata
from dataclasses import dataclass
from typing import Optional


def clean(text):
    return ' '.join(text.split())


def explicit_term(text):
    match = re.search(r'(?<!\d)(20\d{2}|\d{2})\s*年?\s*[（(]?([春夏秋冬])', text)
    if match:
        year, season = match.groups()
        return f'{int(year) + (2000 if len(year) == 2 else 0)}{season}'
    return None


def date_term(text):
    match = re.search(r'(20\d{2})[-/年](\d{1,2})[-/月]\d{1,2}', text)
    if not match:
        return None
    year, month = map(int, match.groups())
    if month == 1:
        return f'{year - 1}秋'
    if 2 <= month <= 6:
        return f'{year}春'
    if month == 7:
        return f'{year}夏'
    if 8 <= month <= 12:
        return f'{year}秋'
    return None


@dataclass
class Course:
    name: str
    teacher: str
    group: str
    audit: bool
    occurrence: int = 0
    term: str = '学期未标注'
    path: str = ''

    @property
    def label(self):
        suffix = ' [旁听]' if self.audit else ''
        return f'{self.name}-{self.teacher}{suffix} 〔{self.group}〕'


@dataclass
class Activity:
    index: int
    title: str
    kind: str
    date: str


@dataclass
class Material:
    path: str
    title: str
    date: str
    kind: str
    pages: Optional[int]
    order: int
    link_index: int = 0
    deck_id: str = ''
    deck_index: int = 0
    deck_count: int = 1
    lesson_title: str = ''


def material_title(title):
    name = unicodedata.normalize('NFC', clean(title)).casefold()
    return re.sub(r'\.(pptx?|pdf)$', '', name).strip()


def deduplicate(materials):
    """每个标题和已核实页数的组合保留日期最新的一项。"""
    winners = {}
    for item in sorted(materials, key=lambda m: (m.date, -m.order), reverse=True):
        name = material_title(item.title)
        version = item.pages
        if version is None:
            position = item.deck_index if item.deck_count > 1 else item.link_index
            version = item.path, item.deck_id or position
        winners.setdefault((name, version), item)
    return list(winners.values())
