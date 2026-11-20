import argparse
import fcntl
import io
import json
import os
import signal
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, sync_playwright

from .accounts import AccountStore
from .auth import ACCOUNT_INFO, account_identity, sign_in
from .files import Library, count_pages
from .model import Course, deduplicate, material_title
from .site import Site
from .terminal import MenuState, Progress, choose, progress


PROJECT = Path(__file__).resolve().parents[2]


def settings():
    config = json.loads((PROJECT / 'config' / 'settings.json').read_text(encoding='utf-8'))
    qr_size = config.setdefault('qr_size', 0.25)
    if type(qr_size) not in (int, float) or not 0 < qr_size <= 1:
        raise ValueError('config/settings.json 中的 qr_size 必须是大于 0 且不超过 1 的数字。')
    root = Path(config['download_dir']).expanduser()
    if not root.is_absolute():
        raise ValueError('config/settings.json 中的 download_dir 必须是绝对路径。')
    for key in ('login_timeout_seconds', 'page_timeout_seconds', 'download_timeout_seconds'):
        if type(config[key]) is not int or config[key] <= 0:
            raise ValueError(f'config/settings.json 中的 {key} 必须是正整数。')
    return root.resolve(), config


def term_sort(term):
    seasons = {'冬': '4', '秋': '3', '夏': '2', '春': '1'}
    return term[:4] + seasons.get(term[-1], '0') if term[:4].isdigit() else ''


def describe(item):
    kind = 'PDF' if item.kind != 'attachment' else '附件'
    pages = f'{item.pages}页' if item.pages else '页数待确认'
    stamp = item.date.replace('T', ' ') or '日期未标注'
    lesson = f' · 课时 {item.lesson_title}' if item.lesson_title and item.lesson_title != item.title else ''
    return f'{item.title} 〔{pages} · {stamp} · {kind}{lesson}〕'


def inspect_course(site, library, course):
    activities = site.activities(course)
    materials = []
    errors = 0
    print(f'\n检查 {course.label} 的课件', flush=True)
    for index, activity in enumerate(activities, 1):
        try:
            materials.extend(site.materials(course, activity))
        except (ValueError, BrowserError) as error:
            errors += 1
            print(f'\n  {activity.title}：{str(error).splitlines()[0]}')
        progress(index, len(activities), f'已检查 {index}/{len(activities)} 条学习日志')
    if activities:
        print()
    counts = Counter(material_title(item.title) for item in materials)
    for item in materials:
        title = material_title(item.title)
        if item.pages is not None or counts[title] < 2:
            continue
        try:
            if item.kind == 'attachment':
                body, suffix = site.attachment_bytes(item)
                item.pages = count_pages(io.BytesIO(body), suffix)
            else:
                item.pages = site.preview_pages(item)
        except (ValueError, BrowserError, OSError) as error:
            print(f'  {item.title}：暂时无法核对页数，将保留此版本。')
    unique = deduplicate(materials)
    pending = [item for item in unique if not library.saved(course, item)]
    if len(unique) > len(pending):
        print(f'已跳过 {len(unique) - len(pending)} 份已保存的课件。')
    if errors:
        print(f'有 {errors} 条日志暂时无法检查，重新运行可再次检查。')
    return pending


@dataclass
class DownloadSelection:
    courses: Optional[list[Course]] = None
    term_menu: MenuState = field(default_factory=MenuState)
    course_menus: dict = field(default_factory=dict)
    material_menus: dict = field(default_factory=dict)


def load_courses(site):
    courses = site.courses()
    if courses:
        try:
            archived = site.archive_count()
        except BrowserError:
            archived = 0
        if archived:
            print(f'网页另有 {archived} 个已归档班级。归档区仅显示班级，移出归档后可从课程列表读取课件。')
    return courses


def choose_materials(site, library, courses, state):
    position = 0
    direction = 1
    available = {}
    while position >= 0:
        if position == len(courses):
            queue = [
                (course, items[index])
                for course, items, menu in available.values()
                for index in menu.selected
            ]
            action = f'开始下载 {len(queue)} 份课件' if queue else '结束本次选择'
            back = '返回课件选择' if available else '返回课程选择'
            if choose('确认下载', [action], back_label=back) is not None:
                return queue
            direction = -1
        else:
            course = courses[position]
            key = id(course)
            if direction == 1 and key not in state.material_menus:
                try:
                    state.material_menus[key] = (inspect_course(site, library, course), MenuState())
                except (ValueError, BrowserError) as error:
                    print(f'\n{course.label}：{str(error).splitlines()[0]}')
            items, menu = state.material_menus.get(key, ([], None))
            if items:
                back = '返回上一门课的课件' if any(index < position for index in available) else '返回课程选择'
                available[position] = course, items, menu
                chosen = choose(f'选择「{course.label}」的课件', [describe(item) for item in items],
                                multiple=True, allow_empty=True, state=menu, back_label=back)
                direction = -1 if chosen is None else 1
        position += direction
    return None


def workflow(site, library, state=None):
    state = state if state is not None else DownloadSelection()
    if state.courses is None:
        state.courses = load_courses(site)
    courses = state.courses
    if not courses:
        print('「我听的课」里没有可选课程，已返回账号选择。')
        return None

    terms = sorted({course.term for course in courses}, key=term_sort, reverse=True)
    while True:
        term_choices = choose('选择开课时期', terms, state=state.term_menu, back_label='返回账号选择')
        if term_choices is None:
            return None
        term = terms[term_choices[0]]
        matching = [course for course in courses if course.term == term]
        menu = state.course_menus.setdefault(term, MenuState())
        while True:
            selected = choose('选择课程', [course.label for course in matching], multiple=True,
                              allow_empty=True, state=menu, back_label='返回开课时期')
            if selected is None:
                break
            if not selected:
                print('没有选择要保存的课件。')
                return 0
            queue = choose_materials(site, library, [matching[index] for index in selected], state)
            if queue is not None:
                return download_queue(site, library, queue, Counter(course.name for course in courses))


def download_queue(site, library, queue, names):
    if not queue:
        print('没有选择要保存的课件。')
        return 0

    success = 0
    for index, (course, item) in enumerate(queue, 1):
        status = Progress(f'\n[{index}/{len(queue)}] 正在保存 {course.name} / {item.title}')
        try:
            with tempfile.TemporaryDirectory(prefix='ykt-export-') as staging:
                source = Path(staging) / 'download'
                if item.kind == 'attachment':
                    status.update(0, 1, '正在接收网页附件', force=True)
                    body, suffix = site.attachment_bytes(item)
                    source.write_bytes(body)
                else:
                    suffix = '.pdf'
                    resolved = site.print_pdf(item, source, status)
                    if item.pages and resolved != item.pages:
                        raise ValueError('课件页数已经变化，请重新选择。')
                    item.pages = resolved
                    if count_pages(source, suffix) < 1:
                        raise ValueError('打印结果没有可用页面。')
                path = library.save(course, item, source, suffix, item.title,
                                    shared_name=names[course.name] > 1, progress=status)
            status.finish('已保存')
            print(f'  {path}')
            success += 1
        except (ValueError, OSError, BrowserError) as error:
            print(f'\n  保存失败：{str(error).splitlines()[0]}')
    print(f'\n完成，已保存 {success}/{len(queue)} 份。')
    return 0 if success == len(queue) else 1


def run(args, state_dir):
    root, config = settings()
    accounts = AccountStore(state_dir)
    account_menu = MenuState()
    download_states = {}
    login_states = {}
    with ExitStack() as cleanup:
        qr_folder = None
        qr_count = 0

        def qr_image():
            nonlocal qr_folder, qr_count
            if qr_folder is None:
                qr_folder = Path(cleanup.enter_context(
                    tempfile.TemporaryDirectory(prefix='雨课堂扫码-', dir=PROJECT)
                ))
            qr_count += 1
            filename = '雨课堂扫码.png' if qr_count == 1 else f'雨课堂扫码-{qr_count}.png'
            return qr_folder / filename

        while True:
            saved = [] if args.reauth else accounts.list_accounts()
            names = Counter(account.name for account in saved)
            labels = [f'{account.name} · {account.key[-6:]}' if names[account.name] > 1 else account.name
                      for account in saved]
            labels.append('换个账号重新登录' if saved else '登录新账号')
            choice = choose('选择雨课堂账号', labels, state=account_menu, back_label='退出脚本')
            if choice is None:
                return 0
            index = choice[0]
            selected = saved[index] if index < len(saved) else None
            previous_key = selected.key if selected else None
            login_state = login_states.setdefault(previous_key, MenuState())
            result, account_key = run_account(
                args, root, config, accounts, selected, login_state, download_states, qr_image
            )
            if result is not None:
                return result

            if account_key and account_key != previous_key and not args.reauth:
                for index, account in enumerate(accounts.list_accounts()):
                    if account.key == account_key:
                        account_menu.selected = [index]
                        account_menu.current = index
                        break


def run_account(args, root, config, accounts, selected, login_state, download_states, qr_image):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel='chrome', headless=not args.headed, chromium_sandbox=True
        )
        try:
            state = str(selected.session_path) if selected else None
            context = browser.new_context(storage_state=state, locale='zh-CN', viewport={'width': 1360, 'height': 900})
            page = context.new_page()
            profile_responses = []

            def track_profile(response):
                address = urlsplit(response.url)
                if address.hostname == 'changjiang.yuketang.cn' and address.path == ACCOUNT_INFO:
                    profile_responses.append(response)

            page.on('response', track_profile)
            try:
                site = Site(page, config['page_timeout_seconds'], config['download_timeout_seconds'])
                restored = sign_in(page, config['login_timeout_seconds'], headed=args.headed,
                                   menu_state=login_state, restore=state is not None,
                                   qr_size=config['qr_size'], qr_image=qr_image)
                if restored is None:
                    return None, None
                name, identity = account_identity(page, profile_responses)
            finally:
                page.remove_listener('response', track_profile)

            account = accounts.save(context, name, identity, previous=selected if restored else None)
            if args.login_only:
                return 0, account.key
            selection = download_states.setdefault(account.key, DownloadSelection())
            with closing(Library(account.downloads_path, root)) as library:
                return workflow(site, library, selection), account.key
        finally:
            browser.close()


def exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description='下载长江雨课堂可打印课件与教师附件')
    parser.add_argument('--reauth', action='store_true', help='忽略已保存会话并重新登录')
    parser.add_argument('--login-only', action='store_true', help='登录后退出')
    parser.add_argument('--headed', action='store_true', help='打开 Chrome 窗口供手动登录')
    args = parser.parse_args()
    state_dir = PROJECT / '.state'
    os.umask(0o077)
    try:
        state_dir.mkdir(mode=0o700, exist_ok=True)
        with (state_dir / 'run.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('已有一个雨课堂脚本正在运行。')
            with ExitStack() as handlers:
                for signum in (signal.SIGHUP, signal.SIGTERM):
                    previous = signal.signal(signum, exit_on_signal)
                    handlers.callback(signal.signal, signum, previous)
                return run(args, state_dir)
    except (OSError, KeyError, ValueError, BrowserError) as error:
        print(f'雨课堂：{str(error).splitlines()[0]}', file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print('\n已结束。')
        return 130


if __name__ == '__main__':
    sys.exit(main())
