#!/usr/bin/env python3
"""Standalone, opt-in TCP Brutal v2 IP rule manager."""

import argparse
import contextlib
import ctypes
import datetime
import fcntl
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import subprocess
import socket
import stat
import sys
import time


CONFIG = Path('/etc/brutal-watch/config.json')
STATE = Path('/var/lib/brutal-watch/state.json')
LOCK = Path('/run/brutal-watch.lock')
INSTALL_LOCK = Path('/run/brutal-watch-install.lock')
RULES = Path('/proc/net/tcp_brutal/rules')
PROC = Path('/proc')
TIMER = 'brutal-watch.timer'
# Deliberately different from brutalctl's 233. Ownership also requires saved state.
ROUTE_PROTOCOL = 234
ROUTE_METRIC = 42700
DEFAULT_CWND_GAIN = 20
# TCP Brutal v2 uses integer tenths and validates the same bounds in brutal_rules.c.
MIN_CWND_GAIN, MAX_CWND_GAIN = 5, 80
MAX_ACTIONS = 32


class WatchError(Exception):
    pass


class UnsafeListener(WatchError):
    pass


def short_error(error):
    return str(error).replace('\n', ' ')[:300]


def configure_output():
    # Chinese CLI messages must not fail under a non-UTF-8 host environment.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace')


def config_load(path):
    return validate_config(json.loads(path.read_text()))


def validate_config(raw):
    expected = {'container', 'ports', 'rate_mbps', 'ttl_seconds', 'max_ips', 'exclude_cidrs'}
    if not isinstance(raw, dict) or raw.keys() - {'cwnd_gain'} != expected:
        raise WatchError('配置字段不完整或含未知字段，请参照 config.example.json')
    if 'cwnd_gain' not in raw:
        raw = dict(raw, cwnd_gain=DEFAULT_CWND_GAIN)
    if not isinstance(raw['container'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', raw['container']):
        raise WatchError('container 名称无效')
    if not isinstance(raw['ports'], list) or not raw['ports'] or any(type(p) is not int or not 1 <= p <= 65535 for p in raw['ports']):
        raise WatchError('ports 必须为有效 TCP 端口列表')
    for name, low, high in [('rate_mbps', 1, 100000), ('cwnd_gain', MIN_CWND_GAIN, MAX_CWND_GAIN),
                            ('ttl_seconds', 60, 86400), ('max_ips', 1, 10000)]:
        if type(raw[name]) is not int or not low <= raw[name] <= high:
            raise WatchError('{} 超出允许范围 {}..{}'.format(name, low, high))
    if not isinstance(raw['exclude_cidrs'], list):
        raise WatchError('exclude_cidrs 必须是列表')
    for value in raw['exclude_cidrs']:
        ipaddress.ip_network(value)
    return raw


def merge_config(current, args):
    cfg = current.copy()
    for key in cfg:
        value = getattr(args, key, None)
        if value is not None:
            cfg[key] = value
    if cfg['ports'] == 'auto':
        cfg = validate_config(dict(cfg, ports=current['ports']))
        cfg['ports'] = Host().discover_ports(cfg['container'])
    return validate_config(cfg)


def atomic_text(path, text, mode=0o600):
    temp = path.with_name(path.name + '.brutal-watch.tmp')
    fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def save_config(path, cfg):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        backup = path.with_name(path.name + '.bak.' + stamp)
        atomic_text(backup, path.read_text())
        print('原配置已备份：{}'.format(backup))
    atomic_text(path, json.dumps(cfg, ensure_ascii=False, indent=2) + '\n')


def add_rule_config_options(parser):
    parser.add_argument('--ports', type=lambda s: s if s == 'auto' else [int(x) for x in s.split(',')],
                        help='完整的 TCP 端口列表，例如 443,8443，或用 auto 识别当前监听')
    parser.add_argument('--rate-mbps', type=int, help='每个 IP 的目标速率（Mbps）')
    parser.add_argument('--cwnd-gain', type=int, help='拥塞窗口增益（5–80，20 表示 2.0 倍）')


def canonical_ip(value):
    addr = ipaddress.ip_address(value.strip('[]'))
    return str(getattr(addr, 'ipv4_mapped', None) or addr)


def prefix_for(address):
    addr = ipaddress.ip_address(address)
    return '{}/{}'.format(addr, addr.max_prefixlen)


def route_network(route, family):
    dst = route.get('dst', 'default')
    return ipaddress.ip_network(('0.0.0.0/0' if family == 4 else '::/0') if dst == 'default' else dst, strict=False)


def parse_rules(text):
    result = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            values = dict(part.split('=', 1) for part in line.split())
            prefix = str(ipaddress.ip_network(values['dst'], strict=True))
            result[prefix] = {key: int(values[key]) for key in ('rate', 'gain', 'lock', 'id', 'members', 'sent')}
        except (ValueError, KeyError) as exc:
            raise WatchError('无法识别 TCP Brutal v2 规则格式') from exc
    return result


def parse_peers(text, pid, ports, excludes):
    peers = set()
    owner = re.compile(r'\bpid={},'.format(pid))
    networks = [ipaddress.ip_network(x) for x in excludes]
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0] != 'ESTAB' or not owner.search(line):
            continue
        try:
            if int(fields[3].rsplit(':', 1)[1]) not in ports:
                continue
            addr = ipaddress.ip_address(canonical_ip(fields[4].rsplit(':', 1)[0]))
        except (IndexError, ValueError) as exc:
            raise WatchError('ss 连接格式无法识别，停止本轮清理') from exc
        if addr.is_global and not any(addr.version == net.version and addr in net for net in networks):
            peers.add(str(addr))
    return peers


def proc_peers(tables, inodes, ports, excludes):
    peers, listeners = set(), set()
    networks = [ipaddress.ip_network(value) for value in excludes]
    for text in tables:
        for line in text.splitlines()[1:]:
            fields = line.split()
            try:
                if fields[9] not in inodes:
                    continue
                port = int(fields[1].rsplit(':', 1)[1], 16)
                if fields[3] == '0A':
                    listeners.add(port)
                if fields[3] != '01' or port not in ports:
                    continue
                raw = fields[2].split(':')[0]
                packed = b''.join(int(raw[i:i + 8], 16).to_bytes(4, sys.byteorder)
                                  for i in range(0, len(raw), 8))
                addr = ipaddress.ip_address(canonical_ip(str(ipaddress.ip_address(packed))))
                if addr.is_global and not any(addr.version == net.version and addr in net for net in networks):
                    peers.add(str(addr))
            except (IndexError, ValueError) as exc:
                raise WatchError('/proc TCP 表格式异常，停止本轮清理') from exc
    if not set(ports).issubset(listeners):
        raise WatchError('配置端口未全部由容器主进程监听，拒绝采集')
    return peers


def simple_policy(rules):
    expected = {0: ('local', '255'), 32766: ('main', '254'), 32767: ('default', '253')}
    if not rules:
        return False
    for rule in rules:
        priority = rule.get('priority')
        if priority not in expected or str(rule.get('table')) not in expected[priority]:
            return False
        if rule.get('src', 'all') != 'all' or set(rule) - {'priority', 'src', 'table', 'protocol'}:
            return False
    return any(rule.get('priority') == 32766 for rule in rules)


def plan_route(address, routes):
    """Support ordinary single-next-hop main-table routing; reject lossy copies."""
    addr = ipaddress.ip_address(address)
    candidates = [r for r in routes if addr in route_network(r, addr.version)]
    if not candidates:
        raise WatchError('没有通往客户端的主路由')
    length = max(route_network(r, addr.version).prefixlen for r in candidates)
    candidates = [r for r in candidates if route_network(r, addr.version).prefixlen == length]
    if length == addr.max_prefixlen:
        raise WatchError('已有该 IP 的精确路由，拒绝覆盖')
    metric = min(int(r.get('metric', 0)) for r in candidates)
    candidates = [r for r in candidates if int(r.get('metric', 0)) == metric]
    if len(candidates) != 1:
        raise WatchError('存在等价多条路由，需人工处理')
    base = candidates[0]
    allowed = {'dst', 'gateway', 'dev', 'protocol', 'scope', 'prefsrc', 'metric', 'flags', 'pref', 'expires', 'table', 'type'}
    if set(base) - allowed or base.get('type', 'unicast') != 'unicast' or not base.get('dev'):
        raise WatchError('路由包含特殊属性，拒绝简化复制')
    if set(base.get('flags', [])) - {'onlink'}:
        raise WatchError('路由状态不支持')
    scope = str(base.get('scope', 'global'))
    scope = {'0': 'global', '253': 'link'}.get(scope, scope)
    if scope not in ('global', 'link'):
        raise WatchError('不支持的路由 scope')
    return {'dst': prefix_for(address), 'dev': base['dev'], 'gateway': base.get('gateway'),
            'onlink': 'onlink' in base.get('flags', []), 'prefsrc': base.get('prefsrc'),
            'scope': scope}


def route_matches(route, plan):
    metrics = route.get('metrics', [])
    if isinstance(metrics, dict):
        metrics = [metrics]
    cc = next((m.get('congestion') for m in metrics if 'congestion' in m), None)
    family = ipaddress.ip_network(plan['dst']).version
    return (str(route_network(route, family)) == plan['dst']
            and str(route.get('protocol')) == str(ROUTE_PROTOCOL)
            and route.get('metric') == ROUTE_METRIC and cc == 'brutal'
            and route.get('dev') == plan['dev'] and route.get('gateway') == plan['gateway']
            and route.get('prefsrc') == plan['prefsrc']
            and ('onlink' in route.get('flags', [])) == plan['onlink'])


def route_command(action, plan):
    family = ipaddress.ip_network(plan['dst']).version
    argv = ['ip', '-{}'.format(family), 'route', action, plan['dst'], 'table', 'main',
            'proto', str(ROUTE_PROTOCOL), 'metric', str(ROUTE_METRIC)]
    if plan['gateway']:
        argv += ['via', plan['gateway']]
    argv += ['dev', plan['dev']]
    if plan['onlink']:
        argv += ['onlink']
    if plan['prefsrc']:
        argv += ['src', plan['prefsrc']]
    if action == 'add':
        argv += ['scope', plan['scope'], 'congctl', 'lock', 'brutal']
    return argv


class Store:
    def __init__(self, path):
        self.path = path

    def load(self, boot):
        if not self.path.exists():
            return {'version': 1, 'boot_id': boot, 'enabled': False, 'entries': {}, 'last_scan': None, 'error': ''}
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict) or not {'version', 'boot_id', 'enabled', 'entries', 'last_scan', 'error'} <= data.keys():
                raise ValueError('missing state fields')
            if data['version'] != 1 or type(data['enabled']) is not bool or not isinstance(data['entries'], dict):
                raise ValueError('state schema')
            resume = data.get('resume_after_configure', False)
            if type(resume) is not bool or (resume and data['enabled']):
                raise ValueError('invalid configuration resume state')
            if not isinstance(data['boot_id'], str) or not isinstance(data['error'], str):
                raise ValueError('state metadata')
            if len(data['entries']) > 10000:
                raise ValueError('state exceeds hard cap')
            for address, entry in data['entries'].items():
                if canonical_ip(address) != address:
                    raise ValueError('noncanonical IP')
                for key in ('last_seen', 'expires_at', 'rate'):
                    if type(entry[key]) not in (int, float) or not math.isfinite(entry[key]) or entry[key] < 0:
                        raise ValueError('bad timestamp or rate')
                if entry['expires_at'] < entry['last_seen'] or type(entry['rate']) is not int or entry['rate'] <= 0:
                    raise ValueError('invalid deadline or rate')
                gain = entry.setdefault('cwnd_gain', DEFAULT_CWND_GAIN)
                if type(gain) is not int or not MIN_CWND_GAIN <= gain <= MAX_CWND_GAIN:
                    raise ValueError('invalid cwnd gain')
                if entry['phase'] not in ('new', 'rule_pending', 'route_pending', 'active', 'cleanup') or not isinstance(entry['error'], str):
                    raise ValueError('invalid phase or error')
                if entry.get('rule_id') is not None and (type(entry['rule_id']) is not int or entry['rule_id'] < 1):
                    raise ValueError('invalid rule ID')
                if type(entry.get('route_intent', False)) is not bool:
                    raise ValueError('invalid route intent')
                if entry.get('plan'):
                    plan = entry['plan']
                    if set(plan) != {'dst', 'dev', 'gateway', 'onlink', 'prefsrc', 'scope'} or plan['dst'] != prefix_for(address):
                        raise ValueError('invalid route plan')
                    if not isinstance(plan['dev'], str) or not re.fullmatch(r'[A-Za-z0-9_.:-]+', plan['dev']):
                        raise ValueError('invalid device')
                    if plan['scope'] not in ('global', 'link') or type(plan['onlink']) is not bool:
                        raise ValueError('invalid route attributes')
                    for key in ('gateway', 'prefsrc'):
                        if plan[key] is not None:
                            ipaddress.ip_address(plan[key])
            if data['boot_id'] != boot:
                # Kernel state is gone on reboot. Do not renew timestamps or adopt new rules.
                data['boot_id'] = boot
                for entry in data['entries'].values():
                    entry.update(rule_id=None, plan=None, phase='new', route_intent=False, error='')
            return data
        except (ValueError, KeyError, TypeError) as exc:
            raise WatchError('状态文件损坏，拒绝重建或清空；请保留文件人工核查') from exc

    def save(self, data):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # One fixed temporary file under the shared lock: crashes cannot accumulate files.
        name = str(self.path.parent / '.state.tmp')
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(data, stream, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            directory = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)


class Host:
    def run(self, argv, optional=False, timeout=8, cwd=None):
        # subprocess.run waits without a bound after kill on timeout. A D-state
        # kernel-blocked child may never exit; do not hold our state lock forever.
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   universal_newlines=True, cwd=cwd)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            for stream in (process.stdout, process.stderr):
                if stream:
                    stream.close()
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise WatchError('{} 超时；已请求结束子进程 PID {}，未无限等待内核释放'.format(argv[0], process.pid)) from exc
        if process.returncode and not optional:
            raise WatchError('{}: {}'.format(argv[0], short_error(stderr or stdout)))
        return stdout.strip()

    def boot_id(self):
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()

    def rules(self):
        return parse_rules(RULES.read_text()) if RULES.exists() else {}

    def module(self, load=False):
        if not RULES.exists() and load:
            self.run(['modprobe', 'brutal'])
        if not RULES.exists():
            raise WatchError('未加载 TCP Brutal v2；请先单独安装模块，本工具不会下载安装')
        self.rules()

    def write_rule(self, command):
        # proc handler expects one complete command per write. Never invokes global flush.
        with RULES.open('w') as stream:
            stream.write(command + '\n')

    def routes(self, family):
        return json.loads(self.run(['ip', '-j', '-N', '-{}'.format(family), 'route', 'show', 'table', 'main']))

    def policies(self, family):
        return json.loads(self.run(['ip', '-j', '-N', '-{}'.format(family), 'rule', 'show']))

    def container_info(self, container):
        fmt = '{{.State.Pid}} {{.State.Running}} {{.HostConfig.NetworkMode}} {{.Id}} {{.State.StartedAt}}'
        info = self.run(['docker', 'inspect', '--format', fmt, container]).split()
        if len(info) != 5 or info[1:3] != ['true', 'host'] or not info[0].isdigit() or int(info[0]) < 1:
            raise WatchError('目标容器未运行或不是 host 网络；本轮不作离线清理')
        return info

    def peers(self, cfg, *, expected_target=None):
        info = self.container_info(cfg['container'])
        if expected_target is not None:
            self.check_port_target(cfg['container'], expected_target, info=info)
        pid = int(info[0])
        self.validate_plain_tcp(pid, cfg['ports'])
        root = PROC / str(pid)
        inodes = set()
        for fd in (root / 'fd').iterdir():
            try:
                target = os.readlink(str(fd))
            except FileNotFoundError:
                continue  # Socket closed during enumeration.
            match = re.fullmatch(r'socket:\[(\d+)\]', target)
            if match:
                inodes.add(match.group(1))
        tables = [(root / 'net/tcp').read_text()]
        if (root / 'net/tcp6').exists():
            tables.append((root / 'net/tcp6').read_text())
        peers = proc_peers(tables, inodes, cfg['ports'], cfg['exclude_cidrs'])
        # A restart during collection must not become an empty snapshot.
        if self.container_info(cfg['container']) != info:
            raise WatchError('采集时容器发生变化，跳过本轮')
        return peers

    @staticmethod
    def port_target(container, info):
        return '{}:{}:{}'.format(container, info[3], info[4])

    def check_port_target(self, container, expected, *, info=None):
        if info is None:
            info = self.container_info(container)
        if self.port_target(container, info) != expected:
            raise WatchError('预览后的目标容器已变化，请重新选择端口')
        self.xboard_health_port(info)  # Reject a config reload since the preview.

    def discover_ports(self, container, *, info=None):
        if info is None:
            info = self.container_info(container)
        listeners = self.listener_protocols(int(info[0]))
        health_port = self.xboard_health_port(info)
        if self.container_info(container) != info:
            raise WatchError('识别端口时容器发生变化，请重试')
        # Include MPTCP candidates so --configure-node can convert them before enabling.
        ports = sorted(port for port, protocols in listeners.items()
                       if port != health_port and protocols & {socket.IPPROTO_TCP, 262})
        if not ports:
            raise WatchError('容器主进程没有可选的非回环业务 TCP 监听；请等待节点就绪或手动指定端口')
        return ports

    def xboard_health_port(self, info):
        process = PROC / info[0]
        executable = os.readlink(str(process / 'exe'))
        if Path(executable).name not in ('xboard-node', 'xboard-node (deleted)'):
            return None
        try:
            import yaml
        except ImportError:
            raise WatchError('识别 xboard-node 端口需要 PyYAML，也可手动填写端口列表') from None

        try:
            # Match the node's Go flag, default path, and first-instance health listener.
            args = iter(os.fsdecode((process / 'cmdline').read_bytes()).rstrip('\0').split('\0')[1:])
            config_path = 'config.yml'
            for arg in args:
                key, sep, value = arg.partition('=')
                if key in ('-c', '--c'):
                    config_path = value if sep else next(args)
                elif arg in ('-', '--') or not arg.startswith('-'):
                    break
            path = Path(config_path)
            base = process / ('root' if path.is_absolute() else 'cwd')
            parts = path.parts[1:] if path.is_absolute() else path.parts
            if not parts or '..' in parts:
                raise ValueError('unsupported node config path')
            started = datetime.datetime.fromisoformat(info[4].rstrip('Z')[:26]).replace(tzinfo=datetime.timezone.utc)
            with contextlib.ExitStack() as files:
                directory = os.open(str(base), os.O_RDONLY | os.O_DIRECTORY)
                files.callback(os.close, directory)
                # Open each component relative to the container directory. An absolute
                # symlink below /proc/PID/root would otherwise resolve on the host.
                for component in parts[:-1]:
                    directory = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                    files.callback(os.close, directory)
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
                stream = files.enter_context(os.fdopen(fd, encoding='utf-8'))
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_ctime > started.timestamp():
                    raise ValueError('node config newer than running container')
                node = yaml.safe_load(stream)
                after = base.joinpath(*parts).lstat()
            if (before.st_dev, before.st_ino, before.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_ctime_ns):
                raise ValueError('node config changed during discovery')
            if node is None:
                return None
            if not isinstance(node, dict):
                raise ValueError('node config schema')
            instances = node.get('instances')
            if instances is not None and not isinstance(instances, list):
                raise ValueError('node instances schema')
            health_owner = instances[0] if instances else node
            if not isinstance(health_owner, dict):
                raise ValueError('node instance schema')
            port = health_owner.get('health_port')
            if port is not None and (type(port) is not int or not 0 <= port <= 65535):
                raise ValueError('node health port')
            return port
        except (OSError, ValueError, StopIteration, yaml.YAMLError):
            # The YAML may contain credentials; omit captured parser/file errors.
            raise WatchError('无法从启动配置确认 xboard-node 健康检查端口，请手动填写端口列表') from None

    def validate_plain_tcp(self, pid, ports):
        """Read SO_PROTOCOL from the real listener, without SOCK_DIAG or config guesses."""
        found = self.listener_protocols(pid, ports)
        for port, protocols in found.items():
            unsupported = protocols - {socket.IPPROTO_TCP}
            if unsupported:
                raise UnsafeListener('端口 {} 的协议为 {}，必须先设置 GODEBUG=multipathtcp=0 并重建节点'.format(
                    port, min(unsupported)))
        if found.keys() != set(ports):
            raise WatchError('目标监听端口尚未全部就绪')

    def listener_protocols(self, pid, ports=None):
        tainted = PROC / 'sys/kernel/tainted'
        if tainted.exists() and int(tainted.read_text().strip()) & (1 << 7):
            raise UnsafeListener('当前内核发生过 Oops；需要先维护恢复主机，不能仅靠修改配置重新开启')
        lib = ctypes.CDLL(None, use_errno=True)
        pidfd = lib.syscall(434, pid, 0)  # pidfd_open: x86_64 / aarch64 Linux >= 5.10
        if pidfd < 0:
            if ctypes.get_errno() == 3:
                raise WatchError('节点在检查时退出，跳过本轮')
            raise UnsafeListener('无法打开节点 pidfd，不能安全确认 TCP 协议')
        found = {}
        try:
            for entry in (PROC / str(pid) / 'fd').iterdir():
                try:
                    if not os.readlink(str(entry)).startswith('socket:'):
                        continue
                except FileNotFoundError:
                    continue
                fd = lib.syscall(438, pidfd, int(entry.name), 0)  # pidfd_getfd
                if fd < 0:
                    error = ctypes.get_errno()
                    if error in (1, 13):
                        raise UnsafeListener('缺少检查节点 socket 的权限（pidfd_getfd）；拒绝猜测协议')
                    continue
                try:
                    with socket.socket(fileno=fd) as conn:
                        if conn.family not in (socket.AF_INET, socket.AF_INET6):
                            continue
                        if not conn.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
                            continue
                        address, port = conn.getsockname()[:2]
                        if ports is None:
                            if ipaddress.ip_address(canonical_ip(address.split('%', 1)[0])).is_loopback:
                                continue
                        elif port not in ports:
                            continue
                        protocol = conn.getsockopt(socket.SOL_SOCKET, 38)  # SO_PROTOCOL
                        found.setdefault(port, set()).add(protocol)
                except OSError as exc:
                    raise UnsafeListener('无法读取节点监听 socket 的协议') from exc
        finally:
            os.close(pidfd)
        return found

    def timer(self, action, *, wait=False):
        if action in ('start', 'stop') and not wait:
            self.run(['systemctl', '--no-block', action, TIMER])
        else:
            self.run(['systemctl', action, TIMER])

    def timer_status(self):
        return {key: self.run(['systemctl', key, TIMER], optional=True)
                for key in ('is-enabled', 'is-active')}

    def brutal_connections(self):
        # /proc TCP does not expose congestion algorithms. Never use SOCK_DIAG
        # here: one damaged socket can block all ss calls in the namespace.
        return None if RULES.exists() else 0


class Manager:
    def __init__(self, cfg, store, host, now=None):
        self.cfg, self.store, self.host = cfg, store, host
        self.now = time.time() if now is None else now
        self.data = store.load(host.boot_id())

    def save(self):
        self.store.save(self.data)

    def exact_routes(self, address):
        addr = ipaddress.ip_address(address)
        return [r for r in self.host.routes(addr.version) if str(route_network(r, addr.version)) == prefix_for(address)]

    def own_rule(self, entry, rule):
        return (entry.get('rule_id') is not None and entry['rule_id'] == rule['id']
                and rule['rate'] == entry['rate'] and rule['gain'] == entry['cwnd_gain'] and rule['lock'] == 1)

    def remove(self, address, entry):
        if entry['phase'] == 'new' and entry.get('rule_id') is None and entry.get('plan') is None:
            # A rejected foreign configuration was only observed, never owned.
            del self.data['entries'][address]
            self.save()
            return
        # Remove selection route first so new sockets do not run brutal without a group.
        entry['phase'] = 'cleanup'
        self.save()
        routes = self.exact_routes(address)
        if entry.get('plan') and entry.get('route_intent'):
            owned = [r for r in routes if route_matches(r, entry['plan'])]
            tagged = [r for r in routes if str(r.get('protocol')) == str(ROUTE_PROTOCOL)]
            if tagged and len(owned) != len(tagged):
                raise WatchError('本工具路由属性被外部修改，拒绝删除')
            if owned:
                self.host.run(route_command('del', entry['plan']))
            if any(route_matches(r, entry['plan']) for r in self.exact_routes(address)):
                raise WatchError('路由删除未生效')
        rule = self.host.rules().get(prefix_for(address))
        if rule:
            if not self.own_rule(entry, rule):
                raise WatchError('规则身份或参数不匹配，保留记录供人工核查')
            self.host.write_rule('del ' + prefix_for(address))
            if prefix_for(address) in self.host.rules():
                raise WatchError('规则删除未生效')
        del self.data['entries'][address]
        self.save()

    def install(self, address, entry):
        family = ipaddress.ip_address(address).version
        if not simple_policy(self.host.policies(family)):
            raise WatchError('存在策略路由，拒绝自动添加')
        prefix = prefix_for(address)
        rules = self.host.rules()
        for other, rule in rules.items():
            network = ipaddress.ip_network(other)
            if network.version == family and network.overlaps(ipaddress.ip_network(prefix)):
                if other != prefix or not self.own_rule(entry, rule):
                    raise WatchError('与已有 Brutal 规则冲突，拒绝接管')
        routes = self.exact_routes(address)
        if routes:
            if not entry.get('plan') or not entry.get('route_intent') or len(routes) != 1 or not route_matches(routes[0], entry['plan']):
                raise WatchError('已有精确路由或路由被修改，拒绝覆盖')
            if prefix not in rules:
                # Missing group while a selection route remains: remove our route first.
                self.host.run(route_command('del', entry['plan']))
                routes = []
        base_routes = [r for r in self.host.routes(family) if str(route_network(r, family)) != prefix]
        plan = plan_route(address, base_routes)
        if routes and plan != entry['plan']:
            self.host.run(route_command('del', entry['plan']))
            routes = []
        if not routes:
            entry['plan'] = plan
        if prefix not in rules:
            entry.update(phase='rule_pending', rule_id=None)
            self.save()  # Write-ahead intent. Unknown rule IDs after a crash are not adopted.
            self.host.write_rule('add {} rate={} gain={} lock'.format(prefix, entry['rate'], entry['cwnd_gain']))
            rule = self.host.rules().get(prefix)
            if not rule or (rule['rate'], rule['gain'], rule['lock']) != (entry['rate'], entry['cwnd_gain'], 1):
                raise WatchError('规则写入后校验失败')
            entry['rule_id'] = rule['id']
            entry['phase'] = 'route_pending'
            self.save()
        if not routes:
            entry['phase'] = 'route_pending'
            entry['route_intent'] = True
            self.save()
            # add, never replace. A concurrent foreign route makes this fail safely.
            self.host.run(route_command('add', entry['plan']))
        routes = self.exact_routes(address)
        if len(routes) != 1 or not route_matches(routes[0], entry['plan']):
            raise WatchError('路由写入后校验失败')
        entry.update(phase='active', error='')
        self.save()

    def cleanup(self, addresses):
        # Failed removals must not starve other expired records or fill the cap forever.
        pending = sorted(addresses, key=lambda a: self.data['entries'][a].get('cleanup_at', 0))
        for address in pending[:MAX_ACTIONS]:
            try:
                self.remove(address, self.data['entries'][address])
            except (WatchError, OSError, subprocess.SubprocessError) as exc:
                self.data['entries'][address]['error'] = short_error(exc)
                self.data['entries'][address]['cleanup_at'] = self.now
                self.save()

    def tick(self):
        if not self.data['enabled']:
            self.cleanup(list(self.data['entries']))
            if not self.data['entries']:
                self.host.timer('stop')
            self.save()
            return
        self.host.module(load=True)
        try:
            peers = self.host.peers(self.cfg)
        except UnsafeListener as exc:
            self.data['blocked_reason'] = short_error(exc)
            self.off()  # Withdraw our routes/rules, never leave active selection on an unsafe listener.
            self.data['error'] = short_error(exc)
            self.save()
            return
        except (WatchError, OSError, subprocess.SubprocessError) as exc:
            self.data['error'] = short_error(exc)
            self.save()
            return  # Failed observation never means everyone went offline.
        self.data.update(last_scan=self.now, error='')
        entries = self.data['entries']
        for address in peers & entries.keys():
            entries[address].update(last_seen=self.now, expires_at=self.now + self.cfg['ttl_seconds'])
        self.save()
        expired = [address for address, e in entries.items() if e['expires_at'] <= self.now]
        self.cleanup(expired)
        rate = self.cfg['rate_mbps'] * 1000000 // 8
        gain = self.cfg['cwnd_gain']
        for address in sorted(peers - entries.keys(), key=lambda a: (ipaddress.ip_address(a).version, int(ipaddress.ip_address(a)))):
            if len(entries) >= self.cfg['max_ips']:
                self.data['error'] = '达到最大 IP 条目数；保留已有记录，暂不添加新 IP'
                break
            entries[address] = {'last_seen': self.now, 'expires_at': self.now + self.cfg['ttl_seconds'],
                                'rate': rate, 'cwnd_gain': gain, 'rule_id': None,
                                'plan': None, 'phase': 'new', 'route_intent': False, 'error': ''}
        self.save()
        # Rotate work by oldest successful reconciliation so large sets cannot starve.
        live = sorted((a for a, e in entries.items() if e['expires_at'] > self.now),
                      key=lambda a: entries[a].get('checked_at', 0))
        for address in live[:MAX_ACTIONS]:
            entry = entries[address]
            try:
                if entry['phase'] == 'cleanup':
                    self.remove(address, entry)
                    continue
                if (entry['rate'], entry['cwnd_gain']) != (rate, gain):
                    raise WatchError('速率或拥塞窗口增益已改变，请先 off 清理，再 on 应用新配置')
                self.install(address, entry)
            except (WatchError, OSError, subprocess.SubprocessError) as exc:
                entry['error'] = short_error(exc)
            entry['checked_at'] = self.now
            self.save()

    def on(self, *, expected_target=None):
        if self.data.get('blocked_reason'):
            raise WatchError('禁止重新开启：' + self.data['blocked_reason'])
        self.host.peers(self.cfg, expected_target=expected_target)
        self.host.module(load=True)
        self.host.run(['systemctl', 'cat', TIMER])
        was_enabled = self.data['enabled']
        resume = self.data.get('resume_after_configure', False)
        try:
            self.host.timer('enable')
            # Wait for the timer unit itself. Any tick it starts waits for the runtime lock.
            self.host.timer('start', wait=True)
            if expected_target is not None:
                self.host.check_port_target(self.cfg['container'], expected_target)
            self.data['enabled'] = True
            self.data.pop('resume_after_configure', None)
            self.save()
        except (WatchError, OSError, subprocess.SubprocessError, KeyboardInterrupt):
            if not was_enabled:
                self.off(resume_after_configure=resume)
            raise
        self.tick()

    def off(self, *, resume_after_configure=False):
        self.data['enabled'] = False
        if resume_after_configure:
            self.data['resume_after_configure'] = True
        else:
            self.data.pop('resume_after_configure', None)
        errors = []
        try:
            self.save()  # Record disabled before a waiting tick can acquire the lock.
        finally:
            # Also try to stop scheduling if persisting state failed during rollback.
            for action in ('disable', 'stop'):
                try:
                    self.host.timer(action)
                except (WatchError, OSError, subprocess.SubprocessError) as exc:
                    errors.append(short_error(exc))
        self.cleanup(list(self.data['entries']))
        if self.data['entries']:
            # No additions; keep retrying removals this boot, without enabling at boot.
            try:
                self.host.timer('start')
            except (WatchError, OSError, subprocess.SubprocessError) as exc:
                errors.append(short_error(exc))
        self.data['error'] = '; '.join(errors)
        self.save()

    def configure(self, args, *, update):
        current = config_load(CONFIG)
        expected_target = args.expect_target
        if expected_target is not None and current['container'] != expected_target.partition(':')[0]:
            raise WatchError('预览后的目标容器已变化，请重新选择端口')
        cfg = merge_config(current, args)
        pending = self.data.get('resume_after_configure', False)
        changed = update and (cfg != current or pending)
        resume = self.data['enabled'] or pending
        if changed and resume and self.data.get('blocked_reason'):
            raise WatchError('禁止重新开启：' + self.data['blocked_reason'])
        if expected_target is not None:
            self.host.peers(cfg, expected_target=expected_target)
        if changed:
            if expected_target is None and (resume or cfg['ports'] != current['ports']):
                self.host.peers(cfg)  # Reject invalid listeners before pausing working rules.
            if self.data['enabled']:
                self.host.module()
            while self.data['enabled'] or self.data['entries']:
                previous = len(self.data['entries'])
                self.off(resume_after_configure=resume)
                if self.data['error']:
                    raise WatchError('暂停加速失败，原配置已保留：' + self.data['error'])
                if self.data['entries'] and len(self.data['entries']) >= previous:
                    raise WatchError('规则清理没有进展，原配置已保留。请用 brutal-watch status 查看。')
            if expected_target is not None:
                self.host.check_port_target(cfg['container'], expected_target)
            if cfg != current:
                save_config(CONFIG, cfg)
                print('配置已保存。')
            if resume:
                self.cfg = cfg
                self.on(expected_target=expected_target)
                error = self.data['error'] or next((e['error'] for e in self.data['entries'].values() if e['error']), '')
                if error:
                    raise WatchError('应用新配置时出现错误：' + error)
        ports = ','.join(str(port) for port in cfg['ports'])
        state = '已启用' if self.data['enabled'] else '已禁用'
        if self.data.get('resume_after_configure'):
            state = '待恢复'
        print('加速{} | TCP 端口：{} | 每 IP：{} Mbps | cwnd_gain：{}'.format(
            state, ports, cfg['rate_mbps'], cfg['cwnd_gain']))

    def status(self):
        result = {'enabled': self.data['enabled'], 'timer': self.host.timer_status(),
                  'resume_after_configure': self.data.get('resume_after_configure', False),
                  'module_loaded': RULES.exists(), 'last_scan': self.data['last_scan'],
                  'error': self.data['error'], 'blocked_reason': self.data.get('blocked_reason', ''), 'entries': {}}
        rules = self.host.rules()
        families = {ipaddress.ip_address(a).version for a in self.data['entries']}
        all_routes = {family: self.host.routes(family) for family in families}
        for address, entry in self.data['entries'].items():
            rule = rules.get(prefix_for(address))
            family = ipaddress.ip_address(address).version
            routes = [r for r in all_routes[family] if str(route_network(r, family)) == prefix_for(address)]
            result['entries'][address] = {
                'remaining_seconds': max(0, int(entry['expires_at'] - self.now)),
                'last_seen': entry['last_seen'], 'expires_at': entry['expires_at'],
                'rate_mbps': entry['rate'] * 8 / 1000000, 'cwnd_gain': entry['cwnd_gain'], 'phase': entry['phase'],
                'rule_verified': bool(rule and self.own_rule(entry, rule)),
                'route_verified': bool(entry.get('plan') and len(routes) == 1 and route_matches(routes[0], entry['plan'])),
                'members': rule['members'] if rule and self.own_rule(entry, rule) else None,
                'error': entry['error']}
        result['host_brutal_connections'] = self.host.brutal_connections()
        result['connection_inspection'] = ('unknown: 不调用 ss 诊断；规则为空也不能证明存量连接已退出'
                                           if result['host_brutal_connections'] is None else 'module not loaded')
        result['shutdown_pending'] = not self.data['enabled'] and bool(self.data['entries'] or result['host_brutal_connections'] is None or result['host_brutal_connections'])
        return result


@contextlib.contextmanager
def exclusive_lock(path, blocking=True):
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WatchError('已有安装、卸载或配置修改正在运行，请稍后重试') from exc
        yield
    finally:
        os.close(fd)


def main():
    configure_output()
    parser = argparse.ArgumentParser(description='独立 TCP Brutal v2 IP 规则管理；不修改节点部署')
    parser.add_argument('command', choices=('check', 'on', 'off', 'status', 'tick', 'configure', 'ports'))
    parser.add_argument('--with-target', action='store_true', help='列出端口时附带目标容器标识')
    parser.add_argument('--expect-target', help='只在目标容器与端口预览一致时修改配置')
    add_rule_config_options(parser)
    args = parser.parse_args()
    update = any(value is not None for value in (args.ports, args.rate_mbps, args.cwnd_gain))
    if update and args.command != 'configure':
        parser.error('配置参数只用于 configure')
    if args.with_target and args.command != 'ports':
        parser.error('--with-target 只用于 ports')
    if args.expect_target is not None and (args.command != 'configure' or not isinstance(args.ports, list)):
        parser.error('--expect-target 需要 configure 和数字端口列表')
    if sys.platform != 'linux' or os.geteuid() != 0:
        parser.exit(1, '请在 Linux 宿主机上以 root 执行。\n')
    try:
        host = Host()
        if args.command == 'ports':
            container = config_load(CONFIG)['container']
            info = host.container_info(container)
            ports = ','.join(map(str, host.discover_ports(container, info=info)))
            if args.with_target:
                print(host.port_target(container, info), ports)
            else:
                print(ports)
            return 0
        if args.command == 'check':
            cfg = config_load(CONFIG)
            data = Store(STATE).load(host.boot_id())
            if data.get('blocked_reason'):
                raise WatchError('兼容性阻止开启：' + data['blocked_reason'])
            # Strictly read-only, including no lock/state file creation and no modprobe.
            host.module()
            peers = host.peers(cfg)
            for family in {ipaddress.ip_address(a).version for a in peers}:
                if not simple_policy(host.policies(family)):
                    raise WatchError('检测到策略路由，不支持自动配置')
            data = Store(STATE).load(host.boot_id())
            print(json.dumps({'module': 'TCP Brutal v2 rules interface available', 'peer_count': len(peers),
                              'state_entries': len(data['entries']), 'timer': host.timer_status(),
                              'note': '只读检查通过；安装规则前还会逐 IP 检查冲突。'}, ensure_ascii=False))
            return 0
        config_lock = exclusive_lock(INSTALL_LOCK, blocking=False) if update else contextlib.nullcontext()
        with config_lock, exclusive_lock(LOCK):
            manager = Manager({}, Store(STATE), host)
            if args.command == 'configure':
                manager.configure(args, update=update)
                return 0
            # A broken/deleted config must not prevent off or pending cleanup.
            if args.command == 'on' or (args.command == 'tick' and manager.data['enabled']):
                manager.cfg = config_load(CONFIG)
            if args.command != 'status':
                getattr(manager, args.command)()
            status = manager.status()
            if args.command == 'tick':
                # Full IP tables belong in explicit status output, not minute-by-minute logs.
                log = {key: status[key] for key in ('enabled', 'last_scan', 'error', 'shutdown_pending')}
                log['ip_count'] = len(status['entries'])
                log['verified_rules'] = sum(e['rule_verified'] and e['route_verified'] for e in status['entries'].values())
                log['error_count'] = sum(bool(e['error']) for e in status['entries'].values())
                print(json.dumps(log, ensure_ascii=False))
            else:
                print(json.dumps(status, ensure_ascii=False, indent=2))
            return int(bool(status['error'] or any(e['error'] for e in status['entries'].values())))
    except (WatchError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print('brutal-watch: ' + short_error(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('操作已取消；请通过 brutal-watch status 查看已完成的步骤。', file=sys.stderr)
        return 130


if __name__ == '__main__':
    sys.exit(main())
