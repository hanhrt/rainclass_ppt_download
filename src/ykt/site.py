import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from .auth import INDEX, ORIGIN, text_control
from .model import Activity, Course, Material, clean, date_term, explicit_term

COURSE_SELECTOR = '[role="tabpanel"]:visible .box-card:visible'
LOG_SELECTOR = '.activity__wrap:visible'
SLIDE_THUMBNAILS = '.slide-item .slide-img img:visible'
DECK_MENU = '.print-btn .ppt-list-item:visible'
DECK_ARROW = '.print-btn .icon-jiantoudan-xiangxia:visible'
LESSON_INFO = '/api/v3/classroom-report/student/lesson-info'
LESSON_DETAIL = '/api/v3/classroom-report/student/detail'
PRINT_PAGES = '.cards-panel .print-page:visible'
PRINT_IMAGES = '.cards-panel img.pptimg:visible'
FORMATS = {'.ppt', '.pptx', '.pdf'}
READ_CARDS = """
cards => cards.map(card => ({
  name: (card.querySelector('h1')?.textContent || '').trim(),
  teacher: (card.querySelector('.teacherName')?.textContent || '').trim(),
  group: (card.querySelector('.className')?.textContent || '').trim(),
  audit: Boolean(card.querySelector('.auditor'))
}))
"""
READ_LOG = """
nodes => nodes.map(node => {
  let card = node.closest('.studentCard');
  while (card && !card.querySelector(':scope > .date-box')) {
    card = card.previousElementSibling;
  }
  const kind = node.querySelector('.tag use');
  return {
    title: node.querySelector('h2')?.textContent.trim() || '',
    kind: (kind?.getAttribute('href') || kind?.getAttribute('xlink:href') || '').split('-').pop(),
    date: (card?.querySelector(':scope > .date-box')?.textContent.trim() || '') + ' ' +
        (node.closest('.activity-box')?.querySelector('.time')?.textContent.trim() || '')
  };
})
"""
READ_LINKS = """
links => links.map(link => ({
    url: link.href,
    name: (link.getAttribute('download') || link.getAttribute('title') || link.innerText).trim()
}))
"""


def teacher_name(text):
    return re.sub(r'\s*[（(]\d+[)）]$', '', text) or '教师未标注'


def local_path(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname != 'changjiang.yuketang.cn':
        raise ValueError('页面跳转到了长江雨课堂以外。')
    return parsed.path + (f'?{parsed.query}' if parsed.query else '')


def event_date(text):
    date = re.search(r'(20\d{2})[-/](\d{1,2})[-/](\d{1,2})', text)
    if not date:
        return ''
    time = re.search(r'(\d{1,2}):(\d{2})', text[date.end():])
    hour, minute = map(int, time.groups()) if time else (0, 0)
    return datetime(*map(int, date.groups()), hour, minute).isoformat(timespec='minutes')


def date_from_log(label, course_start):
    match = re.search(r'(\d{1,2})[-/](\d{1,2}).*?(\d{1,2}):(\d{2})', label)
    if not match or not course_start:
        return ''
    month, day, hour, minute = map(int, match.groups())
    start_month = int(course_start[5:7])
    year = int(course_start[:4]) + (1 if start_month >= 8 and month < start_month else 0)
    return datetime(year, month, day, hour, minute).isoformat(timespec='minutes')


class Site:
    def __init__(self, page, page_timeout, download_timeout):
        self.page = page
        self.timeout = page_timeout * 1000
        self.download_timeout = download_timeout * 1000
        page.set_default_timeout(self.timeout)
        notice = page.get_by_role('dialog', name='提示', exact=True).filter(
            has_text='截止时间已到，完成情况已自动提交，继续观看进度将不被记录'
        )
        page.add_locator_handler(notice, lambda: notice.get_by_role('button', name='我知道了', exact=True).click())

    def goto(self, path):
        if path == '/web' or not path.startswith('/v2/web/'):
            raise ValueError('意外的雨课堂课程页面。')
        self.page.goto(ORIGIN + path, wait_until='domcontentloaded', timeout=self.timeout)
        if not self.page.url.startswith(ORIGIN + '/v2/web/'):
            raise ValueError('登录会话可能已过期，请重新运行脚本。')

    def students(self):
        if self.page.url.split('?')[0].rstrip('/') != INDEX:
            self.goto('/v2/web/index')
        student = self.page.get_by_role('tab', name='我听的课', exact=True)
        if student.get_attribute('aria-selected') != 'true':
            student.click()
        self.page.locator(COURSE_SELECTOR).first.or_(
            self.page.get_by_role('tabpanel', name='我听的课', exact=True).get_by_text(
                re.compile(r'没有.*课程|还没有.*课程|暂无课程')).filter(visible=True).first
        ).first.wait_for()

    def scroll_more(self, rows):
        # The site appends another page when its scroll container reaches the bottom.
        count = rows.count()
        if not count:
            return False
        rows.last.evaluate("""el => {
          let scroller = el.parentElement;
          while (scroller && (!/(auto|scroll)/.test(getComputedStyle(scroller).overflowY) ||
              scroller.scrollHeight <= scroller.clientHeight)) {
            scroller = scroller.parentElement;
          }
          if (scroller) {
            scroller.scrollTop = scroller.scrollHeight;
          } else {
            el.scrollIntoView({block: 'end'});
          }
        }""")
        try:
            rows.nth(count).wait_for(state='attached', timeout=min(self.timeout, 4500))
        except BrowserTimeout:
            return False
        return rows.count() > count

    def load_all(self, rows):
        while rows.count() and not text_control(self.page, '到底了').is_visible():
            if not self.scroll_more(rows):
                break

    def courses(self):
        self.students()
        cards = self.page.locator(COURSE_SELECTOR)
        self.load_all(cards)
        occurrences = Counter()
        courses = []
        for card in cards.evaluate_all(READ_CARDS):
            if not card['name']:
                continue
            card['teacher'] = teacher_name(card['teacher'])
            key = card['name'], card['teacher'], card['group']
            card['occurrence'] = occurrences[key]
            occurrences[key] += 1
            course = Course(**card)
            term = explicit_term(course.group) or explicit_term(course.name)
            if term:
                course.term = term
            courses.append(course)

        if any(course.term == '学期未标注' for course in courses):
            print('正在核对名称中未标注学期的班级。', flush=True)
        for course in courses:
            if course.term != '学期未标注':
                continue
            try:
                start = self.open_course(course)
                course.term = date_term(start) or course.term
            except (BrowserError, ValueError):
                print(f'  {course.name}：网页未返回开课时间，列入「学期未标注」。')
        return courses

    def open_course(self, course):
        if course.path:
            self.goto(course.path)
        else:
            self.students()
            cards = self.page.locator(COURSE_SELECTOR)
            while True:
                current = cards.evaluate_all(READ_CARDS)
                matches = [
                    index for index, row in enumerate(current)
                    if row['name'] == course.name and row['group'] == course.group
                    and teacher_name(row['teacher']) == course.teacher
                ]
                if course.occurrence < len(matches):
                    break
                if not self.scroll_more(cards):
                    raise ValueError('课程卡片已变化，请重新运行脚本。')
            cards.nth(matches[course.occurrence]).locator('h1').click()
            self.page.wait_for_url(re.compile(r'/v2/web/studentLog/'))
            course.path = local_path(self.page.url)
        self.page.get_by_text('学习日志', exact=True).first.wait_for()
        header = self.page.get_by_text(re.compile(r'^开课时间\s*[:：]')).first
        return event_date(header.inner_text(timeout=3500)) if header.is_visible() else ''

    def archive_count(self):
        self.students()
        entry = text_control(self.page, '我的归档')
        if not entry.is_visible():
            return 0
        entry.click()
        dialog = self.page.get_by_role('dialog').filter(visible=True)
        try:
            tab = dialog.get_by_role('tab', name=re.compile(r'我听的课\s*\(\d+\)'))
            match = re.search(r'\((\d+)\)', tab.inner_text(timeout=5000))
            return int(match.group(1)) if match else 0
        finally:
            cancel = text_control(dialog, '取消')
            if cancel.is_visible():
                cancel.click()

    def activities(self, course):
        start = self.open_course(course)
        rows = self.page.locator(LOG_SELECTOR)
        self.wait_logs(rows)
        self.load_all(rows)
        return [
            Activity(index, item['title'], item['kind'], date_from_log(item['date'], start))
            for index, item in enumerate(rows.evaluate_all(READ_LOG))
            if item['title'] and item['kind'] in {'ketang', 'kejian', 'gonggao'}
        ]

    def wait_logs(self, rows):
        nothing = self.page.get_by_text(re.compile(r'老师还没有发布教学活动|暂无.*日志')).first
        rows.first.or_(nothing).first.wait_for()

    def open_activity(self, course, activity):
        if not self.page.url.startswith(ORIGIN + course.path):
            self.open_course(course)
        rows = self.page.locator(LOG_SELECTOR)
        self.wait_logs(rows)
        while rows.count() <= activity.index and self.scroll_more(rows):
            pass
        row = rows.nth(activity.index)
        heading = row.locator('h2')
        if clean(heading.inner_text()) != clean(activity.title):
            raise ValueError('课件列表顺序已变化，请重新运行脚本。')
        old = self.page.url
        heading.click()
        self.page.wait_for_url(lambda value: value != old)
        return local_path(self.page.url)

    def print_control(self, item_kind):
        if item_kind == 'ketang':
            scope = self.page.frame_locator('iframe').first
            tab = text_control(scope, '课件')
            try:
                tab.wait_for(timeout=min(self.timeout, 9000))
            except BrowserTimeout:
                return scope, text_control(scope, '打印课件')
            tab.click()
        else:
            scope = self.page
            print_control = text_control(scope, '打印课件')
            reader = scope.get_by_text(
                re.compile(r'^(继续学习课件|开始学习课件|查看课件|继续学习|开始学习)$')
            ).filter(visible=True).first
            try:
                print_control.or_(reader).first.wait_for(timeout=min(self.timeout, 7500))
            except BrowserTimeout:
                return scope, print_control
            if not print_control.is_visible() and reader.is_visible():
                try:
                    reader.click(timeout=min(self.timeout, 3500))
                except BrowserTimeout:
                    # The site can open the reader while its summary is still rendering.
                    print_control.wait_for(timeout=min(self.timeout, 5000))
        return scope, text_control(scope, '打印课件')

    def materials(self, course, activity):
        if activity.kind == 'ketang':
            return self.classroom_materials(course, activity)

        path = self.open_activity(course, activity)
        if activity.kind == 'gonggao':
            self.page.wait_for_load_state('domcontentloaded')
            return self.attachment_items(path, activity)

        _, control = self.print_control(activity.kind)
        try:
            control.wait_for(timeout=min(self.timeout, 3500))
        except BrowserTimeout:
            return self.attachment_items(local_path(self.page.url), activity)
        path = local_path(self.page.url)
        content = self.page.locator('body').inner_text()
        count = re.search(r'共\s*(\d+)\s*页|[（(]\s*(\d+)\s*页[）)]', content)
        pages = int(count.group(1) or count.group(2)) or None if count else None
        date = self.material_date(activity)
        printed = Material(path, activity.title, date, activity.kind, pages, activity.index)
        return [printed, *self.attachment_items(path, activity)]

    def material_date(self, activity):
        header = self.page.get_by_text(re.compile(r'^(开课时间|发布时间)\s*[:：]')).filter(visible=True).first
        date = event_date(header.inner_text()) if header.is_visible() else ''
        return date or activity.date

    def classroom_materials(self, course, activity):
        responses = {}

        def record(response):
            address = urlsplit(response.url)
            if address.hostname == 'changjiang.yuketang.cn' and address.path in (LESSON_INFO, LESSON_DETAIL):
                responses[address.path] = response

        self.page.on('response', record)
        try:
            self.open_activity(course, activity)
            scope, control = self.print_control('ketang')
            path = local_path(self.page.url)
            thumbnails = scope.locator(SLIDE_THUMBNAILS)
            try:
                control.wait_for(timeout=min(self.timeout, 3500))
                thumbnails.first.wait_for(timeout=min(self.timeout, 9000))
            except BrowserTimeout:
                return self.attachment_items(path, activity)

            lesson = {}
            for key, response in responses.items():
                try:
                    payload = response.json()
                    if isinstance(payload, dict) and payload.get('code') == 0 and isinstance(payload.get('data'), dict):
                        lesson[key] = payload['data']
                except (BrowserError, ValueError):
                    continue
        finally:
            self.page.remove_listener('response', record)

        date = self.material_date(activity)
        details = lesson.get(LESSON_DETAIL, {}).get('presentation') or []
        records = {str(deck['presentationId']): deck for deck in details
                   if isinstance(deck, dict) and deck.get('presentationId')}
        lesson_ids = lesson.get(LESSON_INFO, {}).get('presentationIds') or records
        ids = [str(identifier) for identifier in lesson_ids]
        if ids and all(identifier in records for identifier in ids):
            materials = []
            for index, identifier in enumerate(ids):
                deck = records[identifier]
                visibility = deck.get('showPresentation')
                if visibility == 'all_not':
                    continue
                name = clean(deck.get('title') or '')
                if not name:
                    name = f'课件 {index + 1}（网页未提供原名）'
                pages = thumbnails.count() if len(ids) == 1 else deck.get('totalCount')
                if visibility == 'part' or not isinstance(pages, int) or pages <= 0:
                    pages = None
                materials.append(Material(path, name, date, activity.kind, pages, activity.index,
                                          deck_id=identifier, deck_index=index, deck_count=len(ids),
                                          lesson_title=activity.title))
        elif scope.locator(DECK_ARROW).is_visible():
            control.click()
            rows = scope.locator(DECK_MENU)
            rows.first.wait_for(timeout=self.timeout)
            names = rows.locator('.ppt-title').all_inner_texts()
            materials = [
                Material(path, clean(name), date, activity.kind, None, activity.index,
                         deck_index=index, deck_count=len(names), lesson_title=activity.title)
                for index, name in enumerate(names) if name.strip()
            ]
        else:
            materials = [Material(path, f'{activity.title}（网页未提供课件原名）', date,
                                  activity.kind, thumbnails.count(), activity.index,
                                  lesson_title=activity.title)]
        return [*materials, *self.attachment_items(path, activity)]

    def attachment_items(self, path, activity):
        return [
            Material(path, name, activity.date, 'attachment', None, activity.index, index)
            for index, (_, name) in enumerate(self.attachments())
        ]

    def attachments(self):
        result = []
        for row in self.page.locator('a[href]:visible').evaluate_all(READ_LINKS):
            url, title = row['url'], row['name']
            address = urlsplit(url)
            if address.scheme != 'https':
                continue
            basename = Path(unquote(address.path)).name
            suffix = Path(title).suffix.lower()
            if suffix not in FORMATS:
                if Path(basename).suffix.lower() not in FORMATS:
                    continue
                title = basename
            result.append((url, clean(title)))
        return list(dict.fromkeys(result))

    def attachment_bytes(self, item):
        self.goto(item.path)
        links = self.attachments()
        if item.link_index >= len(links) or links[item.link_index][1] != item.title:
            raise ValueError('网页附件列表已变化，请重新选择。')
        url, name = links[item.link_index]
        response = self.page.request.get(url, timeout=self.download_timeout)
        try:
            if not response.ok:
                raise ValueError(f'附件服务器返回 HTTP {response.status}。')
            data = response.body()
            suffix = Path(name).suffix.lower()
            expected = {'.pdf': b'%PDF-', '.pptx': b'PK', '.ppt': b'\xd0\xcf\x11\xe0'}
            if not data.startswith(expected[suffix]):
                raise ValueError(f'附件内容与 {suffix} 格式不符。')
            return data, suffix
        finally:
            response.dispose()

    def open_print(self, item):
        self.goto(item.path)
        scope, control = self.print_control(item.kind)
        if item.kind == 'ketang':
            # Rain Classroom renders the print button before its slide data is ready.
            try:
                scope.locator(SLIDE_THUMBNAILS).first.wait_for(timeout=self.timeout)
            except BrowserTimeout as error:
                raise ValueError('课堂课件尚未加载出缩略图，无法打开打印预览。') from error
        control.wait_for(timeout=self.timeout)
        if item.kind == 'ketang' and item.deck_count > 1:
            control.click()
            rows = scope.locator(DECK_MENU)
            row = rows.nth(item.deck_index)
            label = row.locator('.ppt-title')
            actual = clean(label.inner_text(timeout=self.timeout))
            if actual != item.title:
                raise ValueError('打印菜单里的课件已变化，请重新选择。')
            control = row
        try:
            with self.page.expect_popup(timeout=self.timeout) as popup:
                control.click()
            preview = popup.value
        except BrowserTimeout as error:
            if 'waiting for event "popup"' not in str(error):
                raise
            raise ValueError('点击「打印课件」后，雨课堂未打开预览。请稍后重试。') from error
        try:
            preview.wait_for_url(re.compile(r'^https://changjiang\.yuketang\.cn/web/print(?:[/?#]|$)'))
            preview.locator(PRINT_PAGES).first.wait_for(timeout=self.timeout)
            return preview
        except BaseException:
            preview.close()
            raise

    def preview_pages(self, item):
        preview = self.open_print(item)
        try:
            return preview.locator(PRINT_PAGES).count()
        finally:
            preview.close()

    def print_pdf(self, item, destination, progress):
        preview = self.open_print(item)
        try:
            pages = preview.locator(PRINT_PAGES).count()
            images = preview.locator(PRINT_IMAGES)
            images.evaluate_all("images => images.forEach(image => image.loading = 'eager')")
            total = images.count()
            for _ in range(self.download_timeout // 250):
                loaded = images.evaluate_all(
                    'images => images.filter(i => i.complete && i.naturalWidth > 0).length'
                )
                if total:
                    progress.update(loaded, total, f'加载课件图片 {loaded}/{total}')
                if loaded == total:
                    break
                preview.wait_for_timeout(250)
            else:
                raise ValueError(f'打印页只加载了 {loaded}/{total} 张，稍后可重试。')
            preview.pdf(path=str(destination), print_background=True, prefer_css_page_size=True, format='A4')
            return pages
        finally:
            preview.close()
