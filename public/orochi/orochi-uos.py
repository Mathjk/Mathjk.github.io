#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Orochi V2 · UOS Desktop 20 (x86_64) · https://mathjk.github.io/orochi/

Run once as the desktop user: python3 -I orochi-uos.py --install
Update an existing copy: python3 -I orochi-uos-1.5.py --update
Remove: python3 -I ~/.local/share/mathjk-orochi/assistant.py --uninstall
Battery only: python3 -I ~/.local/share/mathjk-orochi/assistant.py --check

The user socket accepts authenticated local requests on loopback only.
No background polling, automatic downloads or extra dependencies.
A desktop fallback closes after 30 idle minutes on systems without systemd user sockets.
Reference: docs.kernel.org/hid/hidraw.html and github.com/sanicxt/orochi-monitor
"""
import fcntl
import os
import platform
import re
import shutil
import secrets
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from functools import reduce
from operator import xor
from pathlib import Path

VERSION = '1.5'
ORIGIN = 'https://mathjk.github.io'
BASE = ORIGIN + '/orochi/?uos=1&v=' + VERSION
LOOPBACK = ('127.0.0.1', 28644)
HOME = Path.home()
ROOT = HOME / '.local' / 'share' / 'mathjk-orochi'
PROGRAM = ROOT / 'assistant.py'
ICON = ROOT / 'orochi.svg'
META = ROOT / '.owner'
MARK = 'mathjk-orochi-uos-1\n'
APP_ID = 'io.github.mathjk.OrochiBattery.desktop'
SCHEME = 'mathjk-orochi'
MIME = 'x-scheme-handler/' + SCHEME
HANDLER = 'io.github.mathjk.OrochiRead.desktop'
RULE_PATH = Path('/etc/udev/rules.d/70-mathjk-orochi-0094.rules')
RULE = ('# mathjk-orochi v1: local seat, USB 1532:0094, mouse interface 00 only\n'
        'SUBSYSTEM=="hidraw", KERNEL=="hidraw*", ATTRS{idVendor}=="1532", ATTRS{idProduct}=="0094", ENV{.MJK_OROCHI}="1"\n'
        'SUBSYSTEM=="hidraw", ENV{.MJK_OROCHI}=="1", ATTRS{bInterfaceNumber}=="00", TAG+="uaccess"\n')
SYS = Path('/sys/class/hidraw')
DEV = Path('/dev')
MESSAGES = {
    'missing': '未找到八岐大蛇 V2 的 1532:0094 接收器，请插好接收器。',
    'multiple': '检测到多只同型号接收器，请只保留要查询的那一只。',
    'permission': '没有设备权限。若刚配置过，请重新插拔接收器后再试。',
    'sleep': '鼠标未响应，请拨到 2.4 档并移动鼠标唤醒。',
    'busy': '鼠标忙，请稍后再试。',
    'invalid': '鼠标应答校验未通过，未显示电量。',
    'io': '未能完成电量查询，请重新插拔接收器并唤醒鼠标。',
    'unsupported': '当前平台不受支持，需要 x86_64 Linux。',
}

def xdg_path(name, fallback):
    value = os.environ.get(name)
    return Path(value) if value and os.path.isabs(value) else fallback

APPS = xdg_path('XDG_DATA_HOME', HOME / '.local' / 'share') / 'applications'
CONFIG = xdg_path('XDG_CONFIG_HOME', HOME / '.config')

def run(args, capture=False, timeout=10):
    """Run a user desktop utility, without a shell or extra privileges."""
    try:
        result = subprocess.run([str(arg) for arg in args], timeout=timeout,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL)
        if result.returncode == 0:
            return result.stdout.decode('utf-8', 'replace').strip() if capture else True
    except (OSError, subprocess.TimeoutExpired):
        pass
    return '' if capture else False

def find_mice():
    out = []
    for node in SYS.glob('hidraw*'):
        if not re.fullmatch(r'hidraw[0-9]+', node.name):
            continue
        parent = node / 'device'
        try:
            ids = (parent / 'uevent').read_bytes().splitlines()
            if b'HID_ID=0003:00001532:00000094' not in ids:
                continue
            if (parent / '..' / 'bInterfaceNumber').read_bytes().strip() != b'00':
                continue
            out.append(DEV / node.name)
        except OSError:
            continue
    return out

def read_battery():
    if sys.platform != 'linux' or platform.machine() not in ('x86_64', 'amd64'):
        return 'unsupported'
    paths = find_mice()
    if len(paths) != 1:
        return 'multiple' if paths else 'missing'
    try:
        fd = os.open(str(paths[0]), os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            # Revalidate the open descriptor before sending anything.  A hidraw
            # number can be reused if the receiver is unplugged during startup.
            if not stat.S_ISCHR(os.fstat(fd).st_mode):
                return 'missing'
            bus, vendor, product = struct.unpack('=IHH', fcntl.ioctl(fd, 0x80084803, bytes(8)))
            if (bus, vendor, product) != (3, 0x1532, 0x0094) or find_mice() != paths:
                return 'missing'
            # Linux hidraw uses a zero report-ID prefix plus 90 payload bytes.
            q = bytearray(91)
            q[2], q[6], q[7], q[8], q[89] = 0x1f, 2, 7, 0x80, 0x85
            r = bytearray(91)
            fcntl.ioctl(fd, 0xC05B4806, q)
            time.sleep(0.45)
            n = fcntl.ioctl(fd, 0xC05B4807, r)
        finally:
            os.close(fd)
    except PermissionError:
        return 'permission'
    except OSError:
        return 'io'
    if n < 90:
        return 'invalid'
    if r[1] in (0, 1):
        return 'busy'
    if r[1] == 4:
        return 'sleep'
    if r[1] != 2 or r[2] != 0x1f or r[6:9] != q[6:9] or reduce(xor, r[3:89]) != r[89]:
        return 'invalid'
    return r[10] if r[10] else 'sleep'

def description(value):
    if isinstance(value, int):
        return '当前电量 %.1f%%' % (value * 100 / 255)
    return MESSAGES[value]

# The socket belongs to the current user. systemd owns it while the reader is
# asleep. Only a paired page on our HTTPS origin can ask for a reading.
UNIT = 'mathjk-orochi'
UNITS = CONFIG / 'systemd' / 'user'
SOCKET = UNITS / (UNIT + '.socket')
SERVICE = UNITS / (UNIT + '.service')
UNIT_TAG = '# Managed by Mathjk Orochi for this user\n'
CREDENTIAL = ROOT / '.pair-key'
INVITATION = ROOT / '.pair-once'
SESSION = ROOT / '.desktop-session'
PAIR_SECONDS = 600
SESSION_IDLE = 1800
READY = '/orochi/v2/ready'

def private_text(path):
    # Shutdown or re-pairing can remove a file between its stat and open.
    # Treat any missing or inaccessible credential as unauthorized.
    try:
        if not path.is_file() or path.is_symlink():
            return ''
        s = path.stat()
        if s.st_uid != os.geteuid() or s.st_mode & 0o077:
            return ''
        return path.read_text(encoding='ascii').strip()
    except (OSError, UnicodeError):
        return ''

def client_key():
    current = private_text(CREDENTIAL)
    if not re.fullmatch('[0-9a-f]{64}', current):
        current = secrets.token_hex(32)
        write_file(CREDENTIAL, current, 0o600)
    return current

def invite():
    # Never put the reusable credential in a link, log, or shell command.
    code = secrets.token_hex(24)
    write_file(INVITATION, str(int(time.time())) + ' ' + code, 0o600)
    return code

def authorize(value):
    if not re.fullmatch(r'[0-9a-f]{48}|[0-9a-f]{64}', value):
        return None
    if len(value) == 64:
        saved = private_text(CREDENTIAL)
        return '' if saved and secrets.compare_digest(value, saved) else None
    ticket = private_text(INVITATION).split()
    if len(ticket) != 2 or not ticket[0].isdigit() or not secrets.compare_digest(value, ticket[1]):
        return None
    if not 0 <= time.time() - int(ticket[0]) <= PAIR_SECONDS:
        return None
    INVITATION.unlink()
    return client_key()

def snapshot(result, token):
    return '#uos3/' + str(int(time.time())) + '/' + str(result) + '/' + token

def read_once():
    # Serialize a desktop click and a browser refresh; never queue HID traffic.
    handle = os.open(str(ROOT / '.read-lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'busy'
        return read_battery()
    finally:
        os.close(handle)

def inherited_socket():
    if (os.environ.get('LISTEN_PID') != str(os.getpid()) or
            os.environ.get('LISTEN_FDS') != '1'):
        raise RuntimeError('需要由用户级套接字激活。')
    sock = socket.socket(fileno=3)
    if (sock.family != socket.AF_INET or sock.getsockname() != LOOPBACK or
            not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
        sock.close()
        raise RuntimeError('本机连接地址不匹配。')
    return sock

def serve(inherited=None, session=None):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    expected_host = '%s:%d' % LOOPBACK
    activated = inherited is not None
    idle = 2.0 if activated else SESSION_IDLE

    class Reply(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def host_ok(self):
            return (self.client_address[0] == '127.0.0.1'
                    and self.headers.get_all('Host') == [expected_host])

        def origin_ok(self):
            return self.host_ok() and self.headers.get_all('Origin') == [ORIGIN]

        def reply(self, status, body='', key=None):
            data = body.encode('ascii')
            self.send_response_only(status)
            if self.origin_ok():
                self.send_header('Access-Control-Allow-Origin', ORIGIN)
                self.send_header('Vary', 'Origin')
                if self.command == 'OPTIONS' and status == 204:
                    self.send_header('Access-Control-Allow-Methods', 'GET')
                    self.send_header('Access-Control-Allow-Headers', 'X-Orochi-Key')
                    self.send_header('Access-Control-Max-Age', '600')
                    if self.headers.get('Access-Control-Request-Private-Network') == 'true':
                        self.send_header('Access-Control-Allow-Private-Network', 'true')
                if key:
                    self.send_header('Access-Control-Expose-Headers', 'X-Orochi-Key')
                    self.send_header('X-Orochi-Key', key)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Type', 'text/plain; charset=us-ascii')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Connection', 'close')
            self.end_headers()
            if data:
                self.wfile.write(data)

        def do_HEAD(self):
            # Local health test only. No device or credential access.
            if self.host_ok() and self.path == READY and not self.headers.get('Origin'):
                self.send_response_only(204)
                self.send_header('X-Orochi-Version', VERSION)
                self.send_header('X-Orochi-Mode', 'socket' if activated else 'session')
                self.send_header('Connection', 'close')
                self.end_headers()
            else:
                self.reply(403)

        def request_id(self):
            if self.origin_ok():
                return re.fullmatch(r'/orochi/v2/read/([0-9a-f]{32})', self.path)
            return None

        def do_OPTIONS(self):
            if self.request_id() and self.headers.get('Access-Control-Request-Method') == 'GET':
                self.reply(204)
            else:
                self.reply(403)

        def do_GET(self):
            match = self.request_id()
            if not match:
                return self.reply(403)
            keys = self.headers.get_all('X-Orochi-Key') or []
            issued = authorize(keys[0]) if len(keys) == 1 else None
            if issued is None:
                return self.reply(401)
            self.server.deadline = time.monotonic() + idle
            try:
                result = read_once()
            except OSError:
                result = 'io'
            self.reply(200, snapshot(result, match.group(1)), issued)
            self.server.deadline = time.monotonic() + idle

    class LocalServer(HTTPServer):
        allow_reuse_address = True

        def get_request(self):
            sock, addr = super().get_request()
            sock.settimeout(1.5)
            return sock, addr

        def handle_error(self, request, client_address):
            # Do not log headers, DOM tokens, or client disconnects.
            pass

    with LocalServer(LOOPBACK, Reply, bind_and_activate=not activated) as server:
        if activated:
            server.socket.close()
            server.socket = inherited
        server.deadline = time.monotonic() + idle
        while True:
            if not activated and private_text(SESSION) != session:
                break
            server.timeout = server.deadline - time.monotonic()
            if server.timeout <= 0:
                break
            server.handle_request()
    return 0

def check_service():
    from http.client import HTTPConnection, HTTPException
    conn = HTTPConnection(*LOOPBACK, timeout=1.8)
    try:
        conn.request('HEAD', READY)
        answer = conn.getresponse()
        if answer.status == 204 and answer.getheader('X-Orochi-Version') == VERSION:
            return answer.getheader('X-Orochi-Mode')
    except (OSError, HTTPException):
        pass
    finally:
        conn.close()
    return ''

def unit_files():
    return {
        SOCKET: UNIT_TAG + (
            '[Unit]\nDescription=Orochi V2 local battery request socket\n\n'
            '[Socket]\nListenStream=127.0.0.1:28644\nAccept=no\nBacklog=8\n\n'
            '[Install]\nWantedBy=sockets.target\n'),
        SERVICE: UNIT_TAG + (
            '[Unit]\nDescription=Orochi V2 on-demand battery reader\n'
            'StartLimitIntervalSec=10\nStartLimitBurst=12\n\n'
            '[Service]\nType=simple\nUMask=0077\nNoNewPrivileges=yes\n'
            'ExecStart=/usr/bin/python3 -I "%h/.local/share/mathjk-orochi/assistant.py" --serve\n')
    }

def systemctl(*args):
    return run(['systemctl', '--user'] + list(args), timeout=12)

def owned_unit(path):
    return not path.is_symlink() and path.is_file() and path.read_bytes().startswith(UNIT_TAG.encode())

def stop_session():
    if SESSION.is_file() and not SESSION.is_symlink():
        SESSION.unlink()
        check_service()  # wake any waiting session so it can exit immediately

def enable_socket():
    stop_session()
    if not shutil.which('systemctl') or not systemctl('show', '-p', 'Version'):
        return False
    units = unit_files()
    if any(p.is_symlink() or (p.exists() and not owned_unit(p)) for p in units):
        print('已有其他同名用户单元，已保留原文件。')
        return False
    if owned_unit(SOCKET):
        systemctl('stop', SOCKET.name, SERVICE.name)
    for path, text in units.items():
        write_file(path, text, 0o600)
    if (systemctl('daemon-reload') and systemctl('enable', '--now', SOCKET.name)
            and systemctl('is-active', '--quiet', SOCKET.name)):
        for _ in range(3):
            if check_service() == 'socket':
                return True
            time.sleep(0.25)
    systemctl('disable', '--now', SOCKET.name)
    systemctl('stop', SERVICE.name)
    return False

def remove_socket():
    stop_session()
    if owned_unit(SOCKET):
        systemctl('disable', '--now', SOCKET.name)
    if owned_unit(SERVICE):
        systemctl('stop', SERVICE.name)
    for path in (SOCKET, SERVICE):
        if owned_unit(path):
            path.unlink()
    systemctl('daemon-reload')

def desktop_session():
    # Fallback for UOS sessions without a working systemd user bus. It only
    # starts from the desktop icon. It never polls HID or starts on login.
    if check_service() in ('socket', 'session'):
        return True
    session = secrets.token_hex(16)
    write_file(SESSION, session, 0o600)
    try:
        subprocess.Popen(['/usr/bin/python3', '-I', str(PROGRAM), '--session', session],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if check_service() in ('socket', 'session'):
            return True
    return False

def configure_refresh():
    try:
        if enable_socket():
            print('已启用本机按需读取。登录后用户级套接字自动就绪，空闲时读取进程退出。')
            return True
    except OSError as exc:
        print('按需启动不可用：', exc)
    print('改用桌面会话模式。每次登录后从桌面图标打开，空闲 30 分钟后助手退出。')
    return False

def launch():
    # Desktop entry only. No user-provided host, path or command.
    online = desktop_session()
    result = read_once()
    # This invitation can be redeemed once, on the first refresh. The URL
    # fragment isn't sent to Pages. It is erased from the location by the page.
    suffix = '/' + invite() if online else '/offline'
    url = BASE + snapshot(result, 'desktop') + suffix
    print(description(result), flush=True)
    # Do not wait for the browser itself to exit.
    for opener in (['xdg-open', url], ['gio', 'open', url]):
        try:
            child = subprocess.Popen(opener, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                if child.wait(timeout=2.0) == 0:
                    return 0
            except subprocess.TimeoutExpired:
                return 0
        except OSError:
            continue
    run(['notify-send', '八岐大蛇 V2', description(result) + '（未能打开浏览器）'])
    return 1

def desktop_dir():
    name = run(['xdg-user-dir', 'DESKTOP'], capture=True)
    if name and os.path.isabs(name) and Path(name) != HOME:
        return Path(name)
    for directory in (HOME / '桌面', HOME / 'Desktop'):
        if directory.is_dir():
            return directory
    return HOME / 'Desktop'

def desktop_file():
    # Quote the file path using the freedesktop Exec syntax, not shell syntax.
    script = str(PROGRAM)
    if any(ch in script for ch in '\r\n"\\$' + chr(96)):
        raise RuntimeError('主目录路径含桌面启动器不支持的特殊字符。')
    exec_line = '/usr/bin/python3 -I "' + script.replace('%', '%%') + '" --open'
    extra = 'Categories=Utility;\n'
    return ('[Desktop Entry]\nType=Application\nVersion=1.0\nX-Mathjk-Orochi=true\n'
            'Name=八岐大蛇电量\nComment=读取一次电量并打开 Hello Kitty 鼠标页面\n'
            'Terminal=false\nStartupNotify=false\nIcon=' + str(ICON) +
            '\nExec=' + exec_line + '\n' + extra)

def write_file(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise RuntimeError('不会覆盖符号链接：' + str(path))
    blob = data if isinstance(data, bytes) else data.encode('utf-8')
    fd, temp = tempfile.mkstemp(dir=str(path.parent), prefix='.orochi-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(blob)
        os.chmod(temp, mode)
        os.replace(temp, str(path))
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

def ours(path):
    return (not path.is_symlink() and path.is_file()
            and b'X-Mathjk-Orochi=true' in path.read_bytes().splitlines())

def manager(action):
    """Limit admin work to a known udev file and rule reload."""
    if RULE_PATH.is_symlink() or (RULE_PATH.exists() and
                                  (not RULE_PATH.is_file() or RULE_PATH.read_bytes() != RULE.encode())):
        print('同名设备规则不属于本工具，已保留原文件。')
        return False
    if action == 'add':
        if not RULE_PATH.exists():
            print('将为本机当前桌面用户配置鼠标 1532:0094 的 00 接口权限。')
            print('只在此步骤需要管理员权限，请按系统提示输入密码。', flush=True)
            # noclobber prevents replacing an existing rule. Only the fixed rule
            # text goes to root. Do not run this installer or the reader as root.
            result = subprocess.run(['sudo', '/bin/sh', '-C', '-c',
                                     'umask 022; cat > ' + str(RULE_PATH)], input=RULE.encode())
            if result.returncode:
                return False
    elif action == 'remove':
        if not RULE_PATH.exists():
            return True
        print('将移除本工具创建的设备规则。', flush=True)
        if subprocess.call(['sudo', '/bin/rm', '--', str(RULE_PATH)]) != 0:
            return False
    else:
        raise ValueError(action)
    return subprocess.call(['sudo', 'udevadm', 'control', '--reload-rules']) == 0

def configure_rule(action):
    try:
        return manager(action)
    except OSError as exc:
        print('设备规则未完成：', exc)
        return False

def retire_handler():
    # Only remove our legacy external-scheme registration, never browser policy.
    old = APPS / HANDLER
    if ours(old):
        clear_handler()
        old.unlink()
        run(['update-desktop-database', APPS])

def clear_handler():
    # Remove only this desktop ID on this private scheme. Keep all other data.
    for base in (CONFIG, APPS):
        for prefs in base.glob('*mimeapps.list'):
            if prefs.is_symlink() or not prefs.is_file():
                continue
            data = prefs.read_bytes()
            output = []
            for line in data.splitlines(keepends=True):
                key, sep, value = line.partition(b'=')
                if not sep or key.strip() != MIME.encode() or HANDLER.encode() not in value:
                    output.append(line)
                    continue
                entries = [s for s in value.strip().split(b';') if s and s.strip() != HANDLER.encode()]
                if entries:
                    output.append(key + b'=' + b';'.join(entries) + b';\n')
            cleaned = b''.join(output)
            if cleaned != data:
                write_file(prefs, cleaned, stat.S_IMODE(prefs.stat().st_mode))

def install(add_rule=True):
    if not Path('/usr/bin/python3').is_file() or not (shutil.which('xdg-open') or shutil.which('gio')):
        raise RuntimeError('需要系统自带的 /usr/bin/python3 和 xdg-open 或 gio。')
    if ROOT.is_symlink() or (ROOT.exists() and
            (not META.is_file() or META.read_text(encoding='utf-8') != MARK)):
        raise RuntimeError('配置目录已存在且不属于本工具，未覆盖。')
    desktop = desktop_dir()
    paths = [desktop / APP_ID, APPS / APP_ID]
    for path in paths:
        if path.is_symlink() or (path.exists() and not ours(path)):
            raise RuntimeError('已保留同名文件：' + str(path))
    normal = desktop_file()
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_file(META, MARK, 0o600)
    write_file(PROGRAM, Path(__file__).read_bytes(), 0o700)
    write_file(ICON, ART, 0o644)
    write_file(paths[0], normal, 0o755)
    write_file(paths[1], normal, 0o644)
    run(['gio', 'set', paths[0], 'metadata::trusted', 'true'])
    print('已创建桌面快捷方式「八岐大蛇电量」。')
    retire_handler()
    run(['update-desktop-database', APPS])
    configure_refresh()
    ready = configure_rule('add') if add_rule else False
    if ready:
        print('设备权限规则已就绪，重新插拔接收器后生效。')
    elif add_rule:
        print('未完成长期授权。临时权限失效后，请联系管理员或重新运行安装命令。')
    else:
        print('按要求跳过设备权限配置。')
    print('卸载命令：python3 -I "$HOME/.local/share/mathjk-orochi/assistant.py" --uninstall')
    if launch():
        print('请用桌面图标重试，或检查系统默认浏览器设置。')
    return 0 if (ready or not add_rule) else 1

def update():
    """Update the user helper and activation method, keeping the icon and udev rule."""
    if (ROOT.is_symlink() or META.is_symlink() or not META.is_file()
            or META.read_text(encoding='utf-8') != MARK or PROGRAM.is_symlink()
            or not PROGRAM.is_file() or PROGRAM.stat().st_uid != os.geteuid()):
        print('没有找到当前账户的助手，未改动任何文件。首次使用请按网页提示安装。')
        return 1
    write_file(PROGRAM, Path(__file__).read_bytes(), 0o700)
    configure_refresh()
    retire_handler()
    print('统信助手已更新至 v%s，设备权限和桌面快捷方式已保留。' % VERSION)
    print('请从桌面打开一次「八岐大蛇电量」，在新页面点击「刷新电量」完成配对。')
    return 0

def uninstall():
    if ROOT.is_symlink() or not META.is_file() or META.read_text(encoding='utf-8') != MARK:
        print('未检测到本账户的安装记录。')
        return 0
    if not configure_rule('remove'):
        print('未能删除本工具的设备规则，已保留配置，方便稍后再试。')
        return 1
    remove_socket()
    retire_handler()
    for path in (desktop_dir() / APP_ID, APPS / APP_ID):
        if ours(path):
            path.unlink()
    run(['update-desktop-database', APPS])
    for path in [ICON, PROGRAM, CREDENTIAL, INVITATION, SESSION, ROOT / '.read-lock', META]:
        if path.is_file() and not path.is_symlink():
            path.unlink()
    try:
        ROOT.rmdir()
    except OSError:
        pass
    print('已卸载。请拔下再插入接收器，使权限变更生效。')
    return 0

def main(args):
    if os.geteuid() == 0:
        print('请用当前桌面普通用户运行整个脚本，不要在命令前加 sudo。')
        return 1
    if sys.platform != 'linux' or platform.machine() not in ('x86_64', 'amd64'):
        print(MESSAGES['unsupported'])
        return 1
    if args == ['--open']:
        return launch()
    if args == ['--serve']:
        return serve(inherited_socket())
    if len(args) == 2 and args[0] == '--session':
        if re.fullmatch('[0-9a-f]{32}', args[1]) and private_text(SESSION) == args[1]:
            return serve(session=args[1])
        return 2
    if args == ['--status']:
        print('v' + VERSION, check_service() or '本机服务未连接，可从桌面图标重试')
        return 0
    if args == ['--check']:
        value = read_battery()
        print(description(value))
        return 0 if isinstance(value, int) else 1
    if args == ['--update']:
        return update()
    if args == ['--uninstall']:
        return uninstall()
    if args in ([], ['--install'], ['--user-only']):
        return install(args != ['--user-only'])
    print('用法：--install / --update / --user-only / --open / --check / --status / --uninstall')
    return 2

# Local desktop icon, drawn from the same artwork as the web page.
ART = r'''<svg width="256" height="256" viewBox="-10 0 400 400" fill="none" xmlns="http://www.w3.org/2000/svg">
      <rect x="-6" y="4" width="392" height="392" rx="98" fill="#ffedf4" stroke="#ecd5e7" stroke-width="6"/><defs>
        <path id="kt-body" d="M172 28Q176 28 175 39H205Q204 28 208 28C228 37 249 40 261 53C276 70 290 123 295 174C302 246 284 319 244 349C229 361 211 366 190 366C168 366 148 361 132 346C93 312 80 244 84 178C87 127 103 73 117 56C127 44 153 39 172 28Z"/>
        <clipPath id="kt-clip"><use href="#kt-body"/></clipPath>
        <linearGradient id="kt-wall" x2="0" y2="1">
          <stop stop-color="#b93961"/><stop offset=".36" stop-color="#e67192"/><stop offset=".78" stop-color="#b56e97"/><stop offset="1" stop-color="#965579"/>
        </linearGradient>
        <linearGradient id="kt-shell" gradientUnits="userSpaceOnUse" x1="190" y1="28" x2="190" y2="366">
          <stop stop-color="#ffabbc"/><stop offset=".22" stop-color="#ffb3c8"/><stop offset=".36" stop-color="#fbb9ce"/><stop offset=".51" stop-color="#e8c6e0"/><stop offset=".67" stop-color="#c3d4f0"/><stop offset=".9" stop-color="#b7d6ed"/><stop offset="1" stop-color="#9db6d7"/>
        </linearGradient>
        <radialGradient id="kt-spec" cx=".44" cy=".42" r=".56" gradientTransform="translate(0 -.14) scale(1 1.32)">
          <stop stop-color="white" stop-opacity=".21"/><stop offset=".59" stop-color="white" stop-opacity=".02"/><stop offset=".83" stop-color="#7c426c" stop-opacity=".06"/><stop offset=".95" stop-color="#713855" stop-opacity=".17"/><stop offset="1" stop-color="#582a49" stop-opacity=".26"/>
        </radialGradient>
        <linearGradient id="kt-luster" gradientUnits="userSpaceOnUse" x1="83" y1="180" x2="297" y2="180">
          <stop stop-color="#fff" stop-opacity=".75"/><stop offset=".06" stop-color="#fff" stop-opacity=".27"/><stop offset=".3" stop-color="#fff" stop-opacity=".02"/><stop offset=".7" stop-color="#fff" stop-opacity="0"/><stop offset=".94" stop-color="#9f5698" stop-opacity=".06"/><stop offset="1" stop-color="#77407b" stop-opacity=".2"/>
        </linearGradient>
        <linearGradient id="kt-cat" x1=".15" y1="0" x2=".7" y2="1">
          <stop stop-color="#b39acb"/><stop offset=".42" stop-color="#c5a3d3"/><stop offset=".68" stop-color="#aa8abd"/><stop offset="1" stop-color="#9f90c8"/>
        </linearGradient>
        <linearGradient id="kt-badge" x1=".3" y1="0" x2=".7" y2="1">
          <stop stop-color="#b1639e"/><stop offset=".46" stop-color="#db83ac"/><stop offset=".85" stop-color="#9977b3"/><stop offset="1" stop-color="#8177a6"/>
        </linearGradient>
        <linearGradient id="kt-title" x2="1" y2="0">
          <stop stop-color="#f4c1dc"/><stop offset=".35" stop-color="#d8a7c5"/><stop offset="1" stop-color="#af83af"/>
        </linearGradient>
        <linearGradient id="kt-scroll" x2=".04" y2="1">
          <stop stop-color="#657280"/><stop offset=".15" stop-color="#98a0ab"/><stop offset=".46" stop-color="#758393"/><stop offset=".83" stop-color="#4e5666"/><stop offset="1" stop-color="#303141"/>
        </linearGradient>
        <linearGradient id="kt-wheel-edge" x2="1" y2="0">
          <stop stop-color="#202237" stop-opacity=".41"/><stop offset=".18" stop-color="#fff" stop-opacity=".1"/><stop offset=".7" stop-color="#e7ebf7" stop-opacity="0"/><stop offset="1" stop-color="#1b2036" stop-opacity=".51"/>
        </linearGradient>
        <linearGradient id="kt-panel" x2=".13" y2="1">
          <stop stop-color="#ffbacc"/><stop offset=".37" stop-color="#ff90ae"/><stop offset="1" stop-color="#f888a6"/>
        </linearGradient>
        <linearGradient id="kt-join" x2="1" y2="0">
          <stop stop-color="#c66a88"/><stop offset=".12" stop-color="#3f1426"/><stop offset=".5" stop-color="#2d1427"/><stop offset=".93" stop-color="#41182a"/><stop offset="1" stop-color="#a7556f"/>
        </linearGradient>
        <pattern id="kt-ridges" width="4" height="5" patternUnits="userSpaceOnUse">
          <path d="M0 1H4" stroke="#111728" stroke-opacity=".28" stroke-width="1.35"/>
          <path d="M0 2.4H4" stroke="#fcffff" stroke-opacity=".38" stroke-width="1.1"/>
          <path d="M2 3v1.5" stroke="#243144" stroke-opacity=".3"/>
        </pattern>
        <path id="kt-star" d="M0-5Q.6-.65 3.6 0Q.6.65 0 5Q-.55.65-3.6 0Q-.55-.65 0-5Z"/>
        <path id="kt-heart" d="M0 4C-9.6-2.2-3-6.9 0-3C3-6.9 9.6-2.2 0 4Z"/>
        <g id="kt-bow" stroke="#fff6ff" stroke-width="1.8">
          <path d="M-2-4Q-17-14-18-5Q-21 2-17 8Q-13 12-2 4M2-4Q17-14 18-5Q21 2 17 8Q13 12 2 4" fill="#b891cf"/>
          <path d="M-4-1C-12-5-11 5-4 2M4-1C12-5 11 5 4 2" stroke-width="1.45"/>
          <ellipse rx="5.5" ry="6.2" fill="#ca9edf"/>
        </g>
        <path id="kt-hello" d="M0 1v14M10 1v14M0 8h10M26 1H17v14h9M17 8h7M33 1v14h9M48 1v14h9M74 8a5.65 7.25 0 1 1-11.3 0A5.65 7.25 0 1 1 74 8Z"/>
        <path id="kt-kitty" d="M0 1v14M0 9l10-8M3.5 6.5 10 15M19 1v14M27 1h12M33 1v14M45 1h12M51 1v14M63 1l5.5 7.5L74 1M68.5 8.5V15"/>
        <g id="kt-title-letters">
          <use href="#kt-hello" y="0"/><use href="#kt-kitty" y="25"/>
        </g>
        <clipPath id="kt-facebox"><path d="M119 216C116 190 125 171 136 174C144 176 152 181 159 187Q191 182 221 188C232 181 244 173 250 176C259 180 262 193 261 215C274 235 274 264 260 282C247 301 221 311 191 311C156 311 134 301 120 284C104 267 105 237 119 216Z"/></clipPath>
      </defs>
      <g transform="rotate(14 190 198)" stroke-linecap="round" stroke-linejoin="round">
        <use href="#kt-body" transform="translate(0 3)" fill="url(#kt-wall)" stroke="#a35b72" stroke-width="1.5"/>
        <path d="M98 116 89 122Q85 132 82.5 165L91 166 105 123ZM83 170 91 171 91 215 83 215Q80 190 83 170Z" fill="#dc6a8b" stroke="#ac5475" stroke-width="1.4"/>
        <path d="M97 118 89 121Q85 130 82.5 162L91 163 105 122ZM83 169 91 170 91 212 83 212Q80 190 83 169Z" fill="#ffaac0" stroke="#ffd4df"/>
        <path d="M85 159q2-25 6-34M84 174v28" stroke="#ffe4ea" stroke-width="1.6"/>
        <use href="#kt-body" fill="url(#kt-shell)" stroke="#c882a6" stroke-width="1.3"/>
        <g clip-path="url(#kt-clip)">
          <path fill="#fff" opacity=".13" d="M95 161 84 52 174 21 169 160Q152 145 95 161"/>
          <g opacity=".91">
            <g transform="translate(125 358)">
              <path d="M40-60Q24-55 15-48C-8-52 10-20 24-24L24-5Q67 22 105-3L104-23C126-24 134-51 115-48Q107-55 91-60Z" fill="#9677ac" stroke="#fbf3ff" stroke-width="2.6"/>
              <path d="M22-22Q23-36 29-46M105-22Q104-36 99-46M65-2V8" stroke="#f5e1fb" stroke-width="2.5"/>
              <g fill="none" stroke="#ddbbeb" stroke-width="2" opacity=".8">
                <use href="#kt-bow" transform="translate(77 -35) rotate(9) scale(.72)"/>
                <use href="#kt-heart" transform="translate(57 -19) rotate(-16) scale(.65)"/>
                <use href="#kt-heart" transform="translate(109 -35) rotate(26) scale(.6)"/>
                <path d="M36-21q-2-6 2-6l6 1 4-1q4 2 2 8c-1 4-13 4-14-2Z"/>
              </g>
              <g fill="#ffcde8"><use href="#kt-star" x="38" y="-40"/><use href="#kt-star" x="86" y="-15"/><circle cx="43" cy="-36" r="1.3"/><circle cx="66" cy="-20" r="1.5"/></g>
            </g>
            <g clip-path="url(#kt-facebox)">
              <path d="M100 166h185v155H100Z" fill="url(#kt-cat)"/>
              <path d="M104 193Q143 167 177 202T265 218L275 243Q208 265 165 239T105 248Z" fill="#efe5ff" opacity=".29"/>
              <path d="M112 230Q125 184 151 199Q138 209 135 227Q132 249 114 251Z" fill="white" opacity=".25"/>
              <path d="M146 224C158 215 170 216 174 222Q178 233 156 235Q144 234 146 224Z" fill="#d5b3e4" opacity=".7"/>
              <use href="#kt-bow" transform="translate(156 216) rotate(-9) scale(.84)" opacity=".55"/>
              <use href="#kt-bow" transform="translate(184 233) rotate(20) scale(.65)" opacity=".72"/>
              <g fill="#f9ebfe">
                <use href="#kt-star" transform="translate(134 267) scale(.7)"/>
                <use href="#kt-star" transform="translate(224 252) scale(.6)"/>
                <use href="#kt-heart" transform="translate(158 251) rotate(25) scale(.81)" opacity=".66"/>
                <use href="#kt-heart" transform="translate(248 279) rotate(-12) scale(.7)" opacity=".5"/>
                <circle cx="193" cy="249" r="1.3"/><circle cx="213" cy="292" r="1"/><circle cx="166" cy="285" r="1.4"/><circle cx="131" cy="257" r="1.1"/>
              </g>
              <use href="#kt-heart" fill="#ce6c9c" transform="translate(161 286) rotate(29) scale(1.05)"/>
              <g stroke="#e1b9eb" stroke-width="2.05"><use href="#kt-heart" transform="translate(136 279) rotate(-16) scale(.64)"/><path d="m224 289 6-6-1 6 8-6-1 6"/><use href="#kt-heart" transform="translate(205 260) rotate(23) scale(.95)"/></g>
              <g fill="#fffbff"><ellipse cx="148" cy="265" rx="6.9" ry="10.3"/><ellipse cx="232" cy="265" rx="6.9" ry="10.3"/></g>
              <ellipse cx="190" cy="278" rx="6.5" ry="4.8" stroke="#fff5fc" stroke-width="2.6" fill="#ac8ab8"/>
              <path d="M114 204Q118 176 130 173" stroke="#ffeaff" stroke-width="4" opacity=".6"/>
            </g>
            <path d="M119 216C116 190 125 171 136 174C144 176 152 181 159 187Q191 182 221 188C232 181 244 173 250 176C259 180 262 193 261 215C274 235 274 264 260 282C247 301 221 311 191 311C156 311 134 301 120 284C104 267 105 237 119 216Z" stroke="#fff8ff" stroke-width="3"/>
            <path d="M121 250 101 246M125 264H103M131 278 110 283M257 250 279 246M254 264H276M249 278 269 283" stroke="#fffaff" stroke-width="3.25"/>
            <g fill="url(#kt-badge)" stroke="#fff9ff" stroke-width="3.2">
              <path d="M198 183Q202 174 210 177L227 185C235 189 231 199 224 199L211 195L209 200C233 208 219 234 198 231Q178 228 186 214C193 206 196 219 204 215Q211 211 196 207C188 205 194 192 198 183Z"/>
              <path d="M230 200Q239 191 250 198C267 187 277 203 268 220Q263 230 247 239Q228 231 225 214Q223 206 230 200Z"/>
              <path d="M240 211Q243 207 248 212C257 204 261 217 248 223Q237 218 240 211Z" fill="#ad96c7" stroke-width="2.6"/>
            </g>
            <path d="M197 196q3-9 7-11M212 183l9 4M192 219q1 5 8 5M231 208q3-10 12-7M257 202q8-2 7 8M255 227l4-4" stroke="#fff" stroke-width="1.8" opacity=".87"/>
          </g>
          <g opacity=".87">
            <g transform="translate(252 49) rotate(86) skewX(6) scale(.92 .97)" stroke-linecap="round" stroke-linejoin="round">
              <use href="#kt-title-letters" stroke="#fff3fb" stroke-width="8.3"/>
              <use href="#kt-title-letters" stroke="url(#kt-title)" stroke-width="4.5"/>
            </g>
            <use href="#kt-bow" transform="translate(269 151) rotate(45) scale(1.23)"/>
            <use href="#kt-bow" transform="translate(143 54) rotate(-17) scale(1.05)" opacity=".72"/>
            <g transform="translate(129 114) rotate(-19)" stroke="#fff8ff" stroke-width="2.2">
              <ellipse cy="8" rx="27" ry="9.2" fill="#b891c8"/>
              <path d="M-17 7V-8Q-16-15 0-15T17-8V7Q0 15-17 7Z" fill="#c8a2d3"/>
              <path d="M-18-8Q-17-16 0-16T18-8L17-2Q14 0 12-3Q9 2 5-2Q1 4-4-2Q-8 3-12-1Q-19 4-18-8Z" fill="#dfaee0"/>
              <path d="M0-10C-10-14-5-24 0-21C7-26 10-13 0-10Z" fill="#d985b1" stroke-width="1.4"/>
              <path d="m-1-20-3-5 5 3 4-3-1 5" stroke-width="1.6"/>
            </g>
            <g fill="#fff"><use href="#kt-star" x="157" y="151"/><use href="#kt-star" x="146" y="86"/><use href="#kt-star" x="283" y="224"/><use href="#kt-star" transform="translate(138 74) scale(.64)"/>
              <circle cx="152" cy="142" r="1.3"/><circle cx="162" cy="145" r="1.1"/><circle cx="112" cy="221" r="1.4"/><circle cx="106" cy="217" r="1.2"/>
            </g>
            <use href="#kt-heart" transform="translate(101 229) rotate(-15) scale(.9)" stroke="white" stroke-width="2.5"/>
          </g>
          <use href="#kt-body" fill="url(#kt-spec)"/>
          <use href="#kt-body" fill="url(#kt-luster)"/>
          <path d="M89 205Q90 131 114 75Q119 53 149 42M237 42Q265 50 271 83" stroke="#fff" stroke-width="2.6" opacity=".5"/>
          <path d="M95 286Q108 355 191 372T287 278Q263 355 189 359T95 286" fill="#553951" opacity=".08"/>
          <path d="M168 26 168 144Q167 170 186 171L190 202 193 171Q212 171 212 144V25Z" fill="#aa405c" opacity=".27"/>
          <path d="M190 157v46" stroke="#fff4ff" stroke-width="5" opacity=".53"/>
          <path d="M190 157v46" stroke="#2a162b" stroke-width="3.4"/>
          <path d="M192 167q8 1 13-2M174 164q3 3 11 3" stroke="#fff" stroke-width="2" opacity=".82"/>
        </g>
        <path d="M173 30 172 148Q172 163 184 163H196Q208 163 208 148L207 30 203 35H177Z" fill="url(#kt-join)"/>
        <rect x="177" y="34" width="26" height="85" rx="5" fill="url(#kt-panel)" stroke="#d16d90" stroke-width="1.3"/>
        <rect x="179" y="44" width="22" height="59" rx="6" fill="#382f3f"/>
        <rect x="180" y="45" width="20" height="57" rx="5" fill="url(#kt-scroll)"/>
        <rect x="180" y="46" width="20" height="54" rx="5" fill="url(#kt-ridges)"/>
        <rect x="180" y="45" width="20" height="57" rx="5" fill="url(#kt-wheel-edge)"/>
        <path d="M175 96H205L206 149Q206 161 195 161H185Q174 161 174 149Z" fill="url(#kt-panel)" stroke="#da6d8c" stroke-width="1.2"/>
        <path d="M177 98H203M176 101V149Q176 158 185 159" stroke="#ffdfeb" stroke-width="1.5" opacity=".7"/>
        <rect x="180.9" y="113" width="18.2" height="31" rx="5.6" fill="#6e273c"/>
        <rect x="181.4" y="111" width="16.7" height="30.5" rx="5" fill="#f47d9c" stroke="#b6486a"/>
        <rect x="181.6" y="110.8" width="16.1" height="28.8" rx="4.8" fill="#ffa9c1" stroke="#ffc3d2"/>
        <path d="M183 134V116Q183 112 187 112H192" stroke="#ffecf2" stroke-width="1.3" opacity=".7"/>
        <circle cx="190" cy="151" r="3.15" fill="#ffbbcc"/><circle cx="190" cy="150.5" r="2.7" fill="#342b36"/><circle cx="189.4" cy="149.6" r=".92" fill="white" opacity=".49"/>
      </g>
    </svg>'''

if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, RuntimeError) as exc:
        print('操作未完成：', exc, file=sys.stderr)
        sys.exit(1)
