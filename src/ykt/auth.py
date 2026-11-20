import base64
import io
import json
import os
import re
from time import monotonic
from urllib.parse import urlsplit

from PIL import Image
import zxingcpp
from playwright.sync_api import Error as BrowserError

from .terminal import MenuState, choose, show_qr

ORIGIN = 'https://changjiang.yuketang.cn'
INDEX = f'{ORIGIN}/v2/web/index'
LOGIN = f'{ORIGIN}/web'
ACCOUNT_INFO = '/v2/api/web/userinfo'
QR_IMAGE = '#qrcode-box img.logma:visible'
CHECKED_AGREEMENT = '#user-agreement-checkbox.icon-duoxuanxuanzhongnormal:visible'
UNCHECKED_AGREEMENT = '#user-agreement-checkbox.icon-duoxuanweixuanzhongnormal:visible'
LOGIN_CHALLENGE = (
    'iframe#tcaptcha_iframe_dy:visible, '
    'iframe[src*="turing.captcha.gtimg.com"]:visible, '
    'iframe[title*="hCaptcha challenge"]:visible'
)
MANUAL_LOGIN = '运行原命令并追加 --headed --login-only，可在 Chrome 中手动登录。'


def text_control(scope, name):
    return scope.get_by_text(name, exact=True).filter(visible=True).first


def remember(context, target):
    state = context.storage_state(indexed_db=True)
    state['cookies'] = [
        cookie for cookie in state['cookies']
        if cookie['domain'].lstrip('.') == 'yuketang.cn'
        or cookie['domain'].lstrip('.').endswith('.yuketang.cn')
    ]
    state['origins'] = [
        origin for origin in state['origins']
        if urlsplit(origin['origin']).hostname == 'changjiang.yuketang.cn'
    ]
    temporary = target.with_suffix('.tmp')
    try:
        with temporary.open('w', encoding='utf-8') as output:
            json.dump(state, output, ensure_ascii=False)
        temporary.chmod(0o600)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def signed_in(page):
    return page.get_by_role('tab', name='我听的课', exact=True).first.is_visible()


def account_identity(page, responses):
    if not responses:
        try:
            responses.append(page.wait_for_event(
                'response',
                predicate=lambda response: urlsplit(response.url).hostname == 'changjiang.yuketang.cn'
                and urlsplit(response.url).path == ACCOUNT_INFO,
                timeout=1800,
            ))
        except BrowserError:
            pass
    for response in reversed(responses):
        try:
            payload = response.json()
        except (BrowserError, ValueError):
            continue
        entries = payload.get('data') if isinstance(payload, dict) else None
        if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
            continue
        account = entries[0]
        name, identity = account.get('name'), account.get('user_id')
        if isinstance(name, str) and name.strip():
            return name, identity

    try:
        page.get_by_role('img', name='头像', exact=True).first.hover(timeout=1500)
        name = page.locator('.userInfoPopover p.name:visible').first.inner_text(timeout=1500)
        return name, None
    except BrowserError:
        return '', None


def click_first(controls):
    for control in controls:
        if control.is_visible():
            try:
                control.click(timeout=3500)
                return True
            except BrowserError:
                continue
    return False


def qr_payload(page):
    image = page.locator(QR_IMAGE).first
    if not image.is_visible():
        return None
    try:
        source = image.get_attribute('src', timeout=1500) or ''
        if source.startswith('data:image/') and ';base64,' in source:
            picture = base64.b64decode(source.split(',', 1)[1], validate=True)
        else:
            picture = image.screenshot(timeout=1500)
        with Image.open(io.BytesIO(picture)) as bitmap:
            result = zxingcpp.read_barcode(bitmap.convert('L'), formats=zxingcpp.BarcodeFormat.QRCode)
            return result.bytes if result else None
    except (BrowserError, OSError, ValueError):
        return None


def open_account(page):
    return click_first([
        page.locator('img[alt="账号密码登录"]:visible').first,
        text_control(page, '账号登录'),
    ])


def open_scan(page):
    if page.get_by_text(re.compile(r'首次使用需先关注公众号')).first.is_visible():
        return True
    return click_first([
        page.locator('img[alt="二维码登录"]:visible').first,
        text_control(page, '扫码登录'),
        text_control(page, '二维码登录'),
    ])


def confirm_scan_agreement(page, state):
    checked = page.locator(CHECKED_AGREEMENT)
    unchecked = page.locator(UNCHECKED_AGREEMENT)
    agree = page.locator('#support-socket .ma-agreement .agree-btn:visible')
    if not (checked.is_visible() or unchecked.is_visible() or agree.is_visible()):
        return True

    print('请阅读雨课堂登录页上的协议。')
    for name in ('雨课堂用户协议', '隐私政策'):
        link = page.get_by_role('link', name=name, exact=True).filter(visible=True).first
        if link.is_visible():
            address = link.get_attribute('href')
            if address and urlsplit(address).scheme == 'https':
                print(f'  {name}  {address}')
    options = ['我已阅读并同意，继续登录']
    if choose('确认雨课堂用户协议和隐私政策', options, state=state, back_label='返回登录方式') is None:
        return False
    if unchecked.is_visible():
        unchecked.click()
        checked.wait_for(timeout=4000)
    elif not checked.is_visible() and agree.is_visible():
        agree.click()
        agree.wait_for(state='hidden', timeout=4000)
    return True


def verification_required(page):
    # The login page preloads a security iframe well outside the viewport.
    return page.locator(LOGIN_CHALLENGE).evaluate_all("""frames => frames.some(frame => {
        const bounds = frame.getBoundingClientRect();
        const x = bounds.left + bounds.width / 2;
        const y = bounds.top + bounds.height / 2;
        if (document.elementFromPoint(x, y) !== frame) return false;
        for (let element = frame; element; element = element.parentElement) {
            if (Number(getComputedStyle(element).opacity) === 0) return false;
        }
        return true;
    })""")


def wait_for_scan(page, seconds, *, headed, qr_size=1, qr_image=None):
    print('正在获取雨课堂登录二维码。', flush=True)
    deadline = monotonic() + seconds
    qr_deadline = min(deadline, monotonic() + 15)
    previous = None
    refreshed = False
    verification_hint = False
    while monotonic() < deadline:
        if signed_in(page):
            return

        if verification_required(page):
            if not headed:
                raise ValueError(f'雨课堂要求完成安全验证。{MANUAL_LOGIN}')
            if not verification_hint:
                print('请在打开的 Chrome 中完成雨课堂的安全验证。', flush=True)
                verification_hint = True
            qr_deadline = min(deadline, monotonic() + 15)
        else:
            payload = qr_payload(page)
            if payload and payload != previous:
                path = qr_image() if qr_image is not None else None
                show_qr(payload, size=qr_size, image_path=path)
                previous = payload
            retry = page.locator('#qrcode-box .load-fail .fetch-btn:visible').first
            if retry.is_visible():
                if refreshed:
                    raise ValueError(f'雨课堂未能生成有效二维码。{MANUAL_LOGIN}')
                if click_first([retry]):
                    refreshed = True
                    qr_deadline = min(deadline, monotonic() + 15)
                    print('正在重新获取二维码。', flush=True)
            if not previous and monotonic() >= qr_deadline:
                raise ValueError(f'未在 15 秒内获得可识别的登录二维码。{MANUAL_LOGIN}')
        page.wait_for_timeout(650)
    raise ValueError('等待扫码登录超时。重新运行脚本即可获取新二维码。')


def sign_in(page, seconds, *, headed, menu_state=None, restore=True, qr_size=1, qr_image=None):
    if restore:
        page.goto(INDEX, wait_until='domcontentloaded')
        try:
            page.get_by_role('tab', name='我听的课', exact=True).wait_for(timeout=8000)
        except BrowserError:
            pass
        if signed_in(page):
            print('已恢复雨课堂登录。')
            return True

    location = urlsplit(page.url)
    if location.hostname != 'changjiang.yuketang.cn' or location.path.rstrip('/') != '/web':
        page.goto(LOGIN, wait_until='domcontentloaded')
    page.get_by_text(re.compile(r'欢迎使用|我听的课')).first.wait_for()
    if signed_in(page):
        print('已恢复雨课堂登录。')
        return True

    options = []
    if open_scan(page):
        options.append(('scan', '微信或雨课堂 App 扫码（二维码显示在终端）'))
        if headed and text_control(page, '微信快捷登录').is_visible():
            options.append(('quick', '微信快捷登录（在 Chrome 确认）'))
    if headed and open_account(page):
        text_control(page, '手机登录').wait_for(timeout=6000)
        for label, description in [
            ('手机登录', '手机号和密码'),
            ('短信登录', '手机号和短信验证码'),
            ('邮箱登录', '邮箱和密码'),
        ]:
            control = text_control(page, label)
            if control.is_visible():
                options.append((label, description))
    if not headed:
        if not options:
            raise ValueError('网页当前没有可用的终端扫码入口。可运行 ./run --headed --login-only。')
        print('手机号、短信、邮箱和微信快捷登录可用 ./run --headed --login-only。')
    if not options:
        options = [('browser', '在 Chrome 中选择网页提供的登录方式')]
    agreement_state = MenuState()
    while True:
        selection = choose('选择登录方式（登录后可复用会话）', [name for _, name in options],
                           state=menu_state, back_label='返回账号选择')
        if selection is None:
            return None
        selected, _ = options[selection[0]]
        if selected in {'scan', 'quick'}:
            open_scan(page)
        if selected != 'scan' or headed or confirm_scan_agreement(page, agreement_state):
            break

    if selected == 'quick':
        print('请在 Chrome 中阅读页面提示并点击「微信快捷登录」。')
    elif selected == 'scan':
        if headed:
            print('如果网页要求同意协议，请在打开的 Chrome 中操作。')
        wait_for_scan(page, seconds, headed=headed, qr_size=qr_size, qr_image=qr_image)
        print('登录成功，已进入雨课堂。')
        return False
    elif selected != 'browser':
        if not text_control(page, selected).is_visible():
            open_account(page)
        click_first([text_control(page, selected)])
        print('请直接在 Chrome 网页填写登录信息并提交。')
    else:
        print('请在 Chrome 中完成登录。')

    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if signed_in(page):
            print('登录成功，已进入雨课堂。')
            return False
        page.wait_for_timeout(850)
    raise ValueError('等待登录超时，请重新运行脚本。')
