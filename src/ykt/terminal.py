import base64
import io
import math
import os
import select
import shlex
import shutil
import subprocess
import sys
import termios
import time
import tty
import unicodedata
from dataclasses import dataclass, field


@dataclass
class MenuState:
    selected: list[int] = field(default_factory=list)
    current: int = 0


def _display_width(character):
    if unicodedata.combining(character):
        return 0
    return 2 if unicodedata.east_asian_width(character) in ('F', 'W') else 1


def _display_lines(value, width):
    text = ''.join(c if c.isprintable() else ' ' if c.isspace() else '' for c in str(value)).strip()
    width = max(2, width)
    lines = []
    line = []
    remaining = width
    for character in text:
        size = _display_width(character)
        if size > remaining:
            lines.append(''.join(line))
            line = []
            remaining = width
        line.append(character)
        remaining -= size
    lines.append(''.join(line))
    return lines


def _draw_menu(prompt, items, current, selected, hint, warning, *, back_armed):
    columns, rows = os.get_terminal_size(sys.stdout.fileno())
    columns = max(columns or 80, 10) - 1
    rows = rows or 24
    heading = _display_lines(prompt, columns)[:2]
    footer = _display_lines(warning or hint, columns)
    current_text = _display_lines(items[current], columns - 8)
    detail_budget = max(0, rows - len(heading) - len(footer) - 4)
    detail = current_text[:min(4, detail_budget)] if len(current_text) > 1 else []
    available = max(1, rows - len(heading) - len(detail) - len(footer) - 3)
    top = max(0, min(current - available // 2, len(items) - available))
    bottom = min(top + available, len(items))

    lines = [*heading, '']
    for index in range(top, bottom):
        focus = '>' if index == current else ' '
        check = '✓' if index in selected or (index == current and back_armed) else ' '
        label = _display_lines(items[index], columns - 8)
        first_line = label[0] if len(label) == 1 else _display_lines(label[0], columns - 10)[0] + '…'
        lines.append(f'{focus} [{check}] {first_line}')
    lines.append(_display_lines(f'第 {top + 1}–{bottom} 项，共 {len(items)} 项 | 已选 {len(selected)} 项', columns)[0])
    if detail:
        lines.extend(f'  {line}' for line in detail)
    lines.extend(footer)

    sys.stdout.write('\x1b[H\x1b[2J' + '\r\n'.join(lines))
    sys.stdout.flush()


def _read_key(fd):
    key = os.read(fd, 1)
    if key in (b'', b'\x04'):
        raise EOFError
    if key != b'\x1b':
        return key

    if not select.select([fd], [], [], 0.08)[0]:
        return 'escape'
    prefix = os.read(fd, 1)
    if prefix not in (b'[', b'O'):
        return None
    sequence = bytearray()
    while len(sequence) < 16 and select.select([fd], [], [], 0.08)[0]:
        character = os.read(fd, 1)
        if not character:
            raise EOFError
        sequence.extend(character)
        if 0x40 <= character[0] <= 0x7e:
            return {b'A': 'up', b'B': 'down'}.get(bytes(sequence))
    return None


def choose(prompt, items, *, multiple=False, allow_empty=False, state=None, back_label=None):
    entries = list(items)
    item_count = len(entries)
    back_index = item_count if back_label is not None else -1
    if back_label is not None:
        entries.append(back_label)
    if not entries:
        if allow_empty:
            return []
        raise ValueError('没有可选项。')
    if not sys.stdin.isatty() or not sys.stdout.isatty() or os.environ.get('TERM') == 'dumb':
        raise ValueError('请在支持方向键的交互式终端中运行脚本。')

    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    current = max(0, min(state.current, item_count - 1)) if state is not None else 0
    last_choice = current
    restored = [index for index in state.selected if 0 <= index < item_count] if state is not None else []
    selected = dict.fromkeys(restored if multiple else restored[-1:])
    hint = '↑/↓ 移动  空格选中或取消  Enter 确认  Ctrl+C 退出'
    if multiple:
        hint += '  A 全选或清空'
    if allow_empty:
        hint += '  未选时回车跳过'
    if back_label is not None:
        hint += '  Esc 返回'
    warning = ''
    back_armed = False
    go_back = False
    try:
        tty.setcbreak(fd)
        sys.stdout.write('\x1b[?1049h\x1b[?25l')
        while True:
            _draw_menu(prompt, entries, current, selected, hint, warning, back_armed=back_armed)
            key = _read_key(fd)
            warning = ''
            if key in ('up', 'down'):
                step = -1 if key == 'up' else 1
                current = (current + step) % len(entries)
                if current != back_index:
                    last_choice = current
                back_armed = False
            elif key == 'escape' and back_label is not None:
                go_back = True
                break
            elif key == b' ':
                if current == back_index:
                    back_armed = not back_armed
                elif current in selected:
                    del selected[current]
                else:
                    if not multiple:
                        selected.clear()
                    selected[current] = None
            elif multiple and key in (b'a', b'A'):
                selected = {} if len(selected) == item_count else dict.fromkeys(range(item_count))
                back_armed = False
            elif key in (b'\r', b'\n'):
                if back_armed:
                    go_back = True
                    break
                if current == back_index:
                    warning = f'请先按空格选中「{back_label}」。'
                elif selected or allow_empty:
                    break
                else:
                    warning = '请先按空格选中一项。'
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, original)
        sys.stdout.write('\x1b[?25h\x1b[?1049l')
        sys.stdout.flush()

    result = list(selected)
    if state is not None:
        state.selected = result.copy()
        state.current = last_choice
    return None if go_back else result


def progress(done, total, label):
    width = 24
    filled = min(width, int(width * done / total)) if total else 0
    track = '█' * filled + '░' * (width - filled)
    suffix = '\033[K' if sys.stdout.isatty() else ''
    if sys.stdout.isatty() or done == total:
        print(f'\r[{track}] {label}{suffix}', end='', flush=True)


def _save_and_open_qr(image, path):
    image.save(path, format='PNG')
    print(f'二维码图片已保存到 {path}', flush=True)
    try:
        subprocess.run(
            ['/usr/bin/open', str(path)], check=True, timeout=5,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        print('未能自动打开二维码图片。可在另一个终端标签页运行下面的命令。')
        print(f'  open {shlex.quote(str(path))}', flush=True)


def _show_qr_image(qr, size, path):
    from PIL import Image

    matrix_width = qr.modules_count + qr.border * 2
    width = max(matrix_width, round(matrix_width * qr.box_size * math.sqrt(size)))
    picture = qr.make_image().get_image()
    picture = picture.resize((width, width), Image.Resampling.NEAREST)
    _save_and_open_qr(picture, path)
    print('请使用微信或雨课堂 App 扫描二维码。', flush=True)
    if sys.stdout.isatty() and os.environ.get('TERM_PROGRAM') == 'iTerm.app' and not os.environ.get('TMUX'):
        buffer = io.BytesIO()
        picture.save(buffer, format='PNG')
        image = base64.b64encode(buffer.getvalue()).decode('ascii')
        columns = max(1, round(matrix_width * math.sqrt(size)))
        print(f'\033]1337;File=inline=1;width={columns};preserveAspectRatio=1:{image}\a', flush=True)


def show_qr(payload, *, size=1, image_path=None):
    import qrcode
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=4)
    qr.add_data(payload)
    qr.make(fit=True)
    if size != 1:
        _show_qr_image(qr, size, image_path)
        return
    if image_path is not None:
        _save_and_open_qr(qr.make_image(), image_path)
    matrix = qr.get_matrix()
    if len(matrix) > shutil.get_terminal_size().columns - 2:
        if image_path is None:
            print('终端窗口太窄。请加宽终端后重新运行，或使用 --headed 模式。')
        else:
            print('终端窗口太窄，请扫描二维码图片。')
        return
    if len(matrix) % 2:
        matrix.append([False] * len(matrix[0]))
    print('\n请使用微信或雨课堂 App 扫描此二维码。')
    for top, bottom in zip(matrix[::2], matrix[1::2]):
        row = []
        previous = None
        for a, b in zip(top, bottom):
            colors = (30 if a else 97, 40 if b else 107)
            if colors != previous:
                row.append(f'\033[{colors[0]};{colors[1]}m')
                previous = colors
            row.append('▀')
        print(''.join(row) + '\033[0m')
    print(flush=True)


class Progress:
    def __init__(self, title):
        self.last = 0.0
        print(title)

    def update(self, done, total, label, *, force=False):
        now = time.monotonic()
        if force or done == total or now - self.last > 0.12:
            progress(done, total, label)
            self.last = now

    def finish(self, label):
        self.update(1, 1, label, force=True)
        print()
