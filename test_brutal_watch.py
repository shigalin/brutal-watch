"""Host-network mutations are simulated; tests never call ip, docker or modprobe."""

import copy
import contextlib
import importlib.util
import json
from pathlib import Path
import socket
import tempfile
import unittest
import subprocess
import io
from unittest.mock import MagicMock, patch


spec = importlib.util.spec_from_file_location('watch', Path(__file__).with_name('brutal_watch.py'))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

A, B = '8.8.8.8', '9.9.9.9'
DEFAULT = {'dst': 'default', 'gateway': '192.0.2.1', 'dev': 'eth0', 'flags': ['onlink']}
CFG = {'container': 'xboard-node', 'ports': [2053], 'rate_mbps': 100,
       'cwnd_gain': 20, 'ttl_seconds': 1800, 'max_ips': 1024, 'exclude_cidrs': []}
CONTAINER_INFO = '765 true host {} 2026-01-01T00:00:00Z'.format('a' * 64)


class CLIEncodingTests(unittest.TestCase):
    def status(self, fail=False):
        host = FakeHost()
        host.remaining_connections = None
        if fail:
            def fail_boot_id():
                raise w.WatchError('中文错误')
            host.boot_id = fail_boot_id
        with tempfile.TemporaryDirectory() as folder:
            out, err = io.BytesIO(), io.BytesIO()
            with io.TextIOWrapper(out, encoding='latin-1') as stdout, \
                 io.TextIOWrapper(err, encoding='latin-1') as stderr, \
                 patch.object(w.sys, 'stdout', stdout), patch.object(w.sys, 'stderr', stderr), \
                 patch.object(w.sys, 'argv', ['brutal-watch', 'status']), \
                 patch.object(w.sys, 'platform', 'linux'), patch.object(w.os, 'geteuid', return_value=0), \
                 patch.object(w, 'Host', return_value=host), \
                 patch.object(w, 'STATE', Path(folder) / 'state.json'), \
                 patch.object(w, 'LOCK', Path(folder) / 'watch.lock'):
                result = w.main()
                stdout.flush(); stderr.flush()
                return result, out.getvalue().decode('utf-8'), err.getvalue().decode('utf-8')

    def test_status_prints_utf8_under_latin1_output(self):
        result, output, error = self.status()
        self.assertEqual(result, 0, error)
        self.assertIn('规则为空', json.loads(output)['connection_inspection'])

    def test_error_prints_utf8_under_latin1_output(self):
        result, output, error = self.status(fail=True)
        self.assertEqual(result, 1)
        self.assertEqual(output, '')
        self.assertIn('中文错误', error)


class FakeHost:
    def __init__(self):
        self.boot = 'boot-one'
        self.kernel_rules = {}
        self.route_list = [copy.deepcopy(DEFAULT)]
        self.peer_set = {A}
        self.scan_error = False
        self.fail_route_add = False
        self.fail_rule_del = False
        self.actions = []
        self.next_id = 1
        self.loaded = True
        self.remaining_connections = 0
        self.policy = [{'priority': 0, 'src': 'all', 'table': 255},
                       {'priority': 32766, 'src': 'all', 'table': 254},
                       {'priority': 32767, 'src': 'all', 'table': 253}]

    def boot_id(self):
        return self.boot

    def module(self, load=False):
        if not self.loaded:
            raise w.WatchError('module unavailable')

    def rules(self):
        return copy.deepcopy(self.kernel_rules)

    def routes(self, family):
        return copy.deepcopy(self.route_list if family == 4 else [])

    def policies(self, family):
        return copy.deepcopy(self.policy)

    def peers(self, cfg, *, expected_target=None):
        if self.scan_error:
            raise w.WatchError('ss failed')
        return set(self.peer_set)

    def timer(self, action, *, wait=False):
        self.actions.append(('timer', action))

    def timer_status(self):
        return {'is-enabled': 'enabled', 'is-active': 'active'}

    def brutal_connections(self):
        return self.remaining_connections

    def write_rule(self, command):
        self.actions.append(('rule', command))
        parts = command.split()
        if parts[0] == 'add':
            if parts[1] in self.kernel_rules:
                raise AssertionError('test guard: existing rule was overwritten')
            self.kernel_rules[parts[1]] = {'id': self.next_id, 'rate': int(parts[2].split('=')[1]),
                                         'gain': int(parts[3].split('=')[1]), 'lock': 1, 'members': 0, 'sent': 0}
            self.next_id += 1
        elif parts[0] == 'del':
            if self.fail_rule_del:
                raise w.WatchError('proc write failed')
            del self.kernel_rules[parts[1]]
        else:
            raise AssertionError('global flush must never be called')

    def run(self, argv, optional=False):
        self.actions.append(tuple(argv))
        if argv[0] == 'systemctl':
            return ''
        if argv[:1] != ['ip'] or argv[2] != 'route':
            raise AssertionError(argv)
        action, prefix = argv[3:5]
        if action == 'add':
            if self.fail_route_add:
                raise w.WatchError('route add failed')
            if any(r.get('dst') == prefix for r in self.route_list):
                raise AssertionError('test guard: route overwrite')
            self.route_list.append({'dst': prefix, 'gateway': argv[argv.index('via') + 1] if 'via' in argv else None,
                                    'dev': argv[argv.index('dev') + 1], 'flags': ['onlink'] if 'onlink' in argv else [],
                                    'protocol': w.ROUTE_PROTOCOL, 'metric': w.ROUTE_METRIC,
                                    'metrics': [{'congestion': 'brutal'}],
                                    'prefsrc': argv[argv.index('src') + 1] if 'src' in argv else None})
        elif action == 'del':
            self.route_list = [r for r in self.route_list if not (r.get('dst') == prefix and r.get('protocol') == w.ROUTE_PROTOCOL)]
        else:
            raise AssertionError('route replace/flush must never be called')
        return ''


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = w.Store(Path(self.tmp.name) / 'state.json')
        self.host = FakeHost()
        self.cfg = copy.deepcopy(CFG)

    def manager(self, now):
        return w.Manager(self.cfg, self.store, self.host, now)

    def enable(self, now=1000):
        m = self.manager(now)
        m.on()
        return m

    def test_first_seen_sets_100_mbps_and_preserves_onlink(self):
        m = self.enable()
        self.assertEqual(self.host.kernel_rules[A + '/32']['rate'], 12_500_000)
        self.assertEqual(m.data['entries'][A]['expires_at'], 2800)
        route = next(a for a in self.host.actions if a[:4] == ('ip', '-4', 'route', 'add'))
        self.assertIn('onlink', route)
        self.assertEqual(route[-3:], ('congctl', 'lock', 'brutal'))
        self.assertEqual(self.host.route_list[0], DEFAULT)

    def configure(self, *options):
        folder = Path(self.tmp.name)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(w.sys, 'argv', ['brutal-watch', 'configure', *options]), \
             patch.object(w.sys, 'platform', 'linux'), patch.object(w.os, 'geteuid', return_value=0), \
             patch.object(w, 'Host', return_value=self.host), patch.object(w, 'STATE', self.store.path), \
             patch.object(w, 'CONFIG', folder / 'config.json'), patch.object(w, 'LOCK', folder / 'runtime.lock'), \
             patch.object(w, 'INSTALL_LOCK', folder / 'install.lock'), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return w.main(), out.getvalue(), err.getvalue()

    def test_configure_applies_new_rule_settings_and_cleans_up_legacy_state(self):
        m = self.enable()
        del m.data['entries'][A]['cwnd_gain']
        m.save()
        folder = Path(self.tmp.name)
        path = folder / 'config.json'
        legacy = json.dumps({key: value for key, value in self.cfg.items() if key != 'cwnd_gain'})
        path.write_text(legacy)
        self.assertIn('cwnd_gain：20', self.configure()[1])
        code, output, error = self.configure('--cwnd-gain', '15', '--rate-mbps', '300', '--ports', '443,8443')
        self.assertEqual(code, 0, error)
        self.assertIn('加速已启用', output)
        self.assertEqual(w.config_load(path), dict(self.cfg, cwnd_gain=15, rate_mbps=300, ports=[443, 8443]))
        self.assertEqual([backup.read_text() for backup in folder.glob('config.json.bak.*')], [legacy])
        rule = self.host.kernel_rules[A + '/32']
        self.assertEqual((rule['id'], rule['gain'], rule['rate']), (2, 15, 37_500_000))
        m = self.manager(1100)
        self.assertEqual(m.status()['entries'][A]['cwnd_gain'], 15)
        m.off()
        self.assertEqual(self.host.kernel_rules, {})

    def test_configure_validates_before_pausing_and_keeps_config_on_failed_cleanup(self):
        self.enable()
        folder = Path(self.tmp.name)
        path = folder / 'config.json'
        original = json.dumps(self.cfg)
        path.write_text(original)
        self.host.actions.clear()
        for value in ('4', '81'):
            self.assertEqual(self.configure('--cwnd-gain', value)[0], 1)
        with patch.object(self.host, 'peers', side_effect=w.WatchError('端口未就绪')):
            self.assertIn('端口未就绪', self.configure('--ports', '8443')[2])
        self.assertEqual(self.host.actions, [])
        self.assertTrue(self.manager(1100).data['enabled'])

        self.host.kernel_rules[A + '/32']['gain'] = 25
        code, _, error = self.configure('--cwnd-gain', '15')
        self.assertEqual(code, 1)
        self.assertIn('规则清理没有进展', error)
        self.assertEqual(path.read_text(), original)
        self.assertEqual(list(folder.glob('config.json.bak.*')), [])
        self.assertEqual(self.host.kernel_rules[A + '/32']['gain'], 25)
        self.assertFalse(self.manager(1100).data['enabled'])

    def test_configure_respects_install_lock_and_preserves_disabled_state(self):
        folder = Path(self.tmp.name)
        path = folder / 'config.json'
        original = json.dumps(self.cfg)
        path.write_text(original)
        with w.exclusive_lock(folder / 'install.lock'):
            self.assertEqual(self.configure('--cwnd-gain', '5')[0], 1)
        self.assertEqual(path.read_text(), original)
        self.host.loaded = False
        with patch.object(self.host, 'peers', side_effect=w.WatchError('端口未就绪')):
            code, _, error = self.configure('--ports', '8443')
        self.assertEqual(code, 1)
        self.assertIn('端口未就绪', error)
        self.assertEqual(path.read_text(), original)
        self.assertEqual(list(folder.glob('config.json.bak.*')), [])
        code, output, error = self.configure('--cwnd-gain', '80', '--ports', '8443')
        self.assertEqual(code, 0, error)
        self.assertIn('加速已禁用', output)
        self.assertEqual(w.config_load(path), dict(self.cfg, cwnd_gain=80, ports=[8443]))
        self.assertEqual(self.host.actions, [])

    def test_configure_retries_restore_failure_with_same_saved_value(self):
        path = Path(self.tmp.name) / 'config.json'
        for failed_action in ('enable', 'start', 'save'):
            with self.subTest(failed_action=failed_action):
                self.enable()
                path.write_text(json.dumps(self.cfg))
                timer = self.host.timer
                save = w.Store.save

                def fail_timer(action, **kwargs):
                    if action == failed_action:
                        raise w.WatchError('模拟恢复失败')
                    return timer(action, **kwargs)

                def fail_save_after_timer_start(store, data):
                    if failed_action == 'save' and self.host.actions[-1:] == [('timer', 'start')]:
                        raise OSError('模拟恢复失败')
                    return save(store, data)

                with patch.object(self.host, 'timer', side_effect=fail_timer), \
                        patch.object(w.Store, 'save', fail_save_after_timer_start):
                    code, _, error = self.configure('--cwnd-gain', '15')
                self.assertEqual(code, 1)
                self.assertIn('模拟恢复失败', error)
                self.assertEqual(self.host.actions[-2:], [('timer', 'disable'), ('timer', 'stop')])
                self.assertEqual(w.config_load(path)['cwnd_gain'], 15)
                self.assertFalse(self.manager(1100).data['enabled'])
                self.assertEqual(self.host.kernel_rules, {})
                self.assertIn('加速待恢复', self.configure()[1])

                code, output, error = self.configure('--cwnd-gain', '15')
                self.assertEqual(code, 0, error)
                self.assertIn('加速已启用', output)
                self.assertEqual(self.host.kernel_rules[A + '/32']['gain'], 15)
                self.manager(1200).off()

    def test_configure_rejects_preview_from_previously_configured_container(self):
        path = Path(self.tmp.name) / 'config.json'
        current = json.dumps(dict(self.cfg, container='node-b', ports=[443, 8443]))
        path.write_text(current)
        expected = w.Host.port_target('node-a', CONTAINER_INFO.split())
        with patch.object(self.host, 'peers') as peers:
            code, _, error = self.configure('--ports', '443', '--expect-target', expected)
        self.assertEqual(code, 1)
        self.assertIn('请重新选择端口', error)
        self.assertEqual(path.read_text(), current)
        peers.assert_not_called()

    def test_configure_rechecks_preview_after_clearing_existing_rules(self):
        self.enable()
        path = Path(self.tmp.name) / 'config.json'
        current = json.dumps(self.cfg)
        path.write_text(current)
        target = w.Host.port_target(self.cfg['container'], CONTAINER_INFO.split())

        def changed_container(container, expected):
            self.assertEqual((container, expected), (self.cfg['container'], target))
            self.assertEqual(self.host.kernel_rules, {})
            raise w.WatchError('预览后的目标容器已变化，请重新选择端口')

        with patch.object(self.host, 'check_port_target', create=True, side_effect=changed_container):
            code, _, error = self.configure('--ports', '443,8443', '--expect-target', target)
        self.assertEqual(code, 1)
        self.assertIn('请重新选择端口', error)
        self.assertEqual(path.read_text(), current)
        self.assertFalse(self.manager(1100).data['enabled'])
        self.assertTrue(self.manager(1100).data['resume_after_configure'])

    def test_seen_again_extends_ttl_without_reinstall(self):
        self.enable()
        self.host.actions.clear()
        m = self.manager(1600)
        m.tick()
        self.assertEqual(m.data['entries'][A]['expires_at'], 3400)
        self.assertEqual(m.data['entries'][A]['last_seen'], 1600)
        self.assertEqual(self.host.actions, [])

    def test_absent_kept_until_expiry_then_removed_route_first(self):
        self.enable()
        self.host.peer_set.clear()
        self.manager(2799).tick()
        self.assertIn(A + '/32', self.host.kernel_rules)
        self.host.actions.clear()
        m = self.manager(2800)
        m.tick()
        self.assertEqual(m.data['entries'], {})
        self.assertEqual(self.host.kernel_rules, {})
        self.assertEqual(self.host.route_list, [DEFAULT])
        self.assertEqual(self.host.actions[0][:4], ('ip', '-4', 'route', 'del'))
        self.assertEqual(self.host.actions[1], ('rule', 'del ' + A + '/32'))

    def test_failed_scan_does_not_expire_anyone_or_renew(self):
        self.enable()
        self.host.scan_error = True
        self.host.actions.clear()
        m = self.manager(9999)
        m.tick()
        self.assertEqual(self.host.actions, [])
        self.assertEqual(m.data['entries'][A]['expires_at'], 2800)
        self.assertEqual(m.data['last_scan'], 1000)
        self.assertIn('ss failed', m.data['error'])

    def test_unsafe_listener_withdraws_rules_and_disables(self):
        self.enable()
        def unsafe(cfg): raise w.UnsafeListener('MPTCP listener detected')
        self.host.peers = unsafe
        m = self.manager(1060)
        m.tick()
        self.assertFalse(m.data['enabled'])
        self.assertIn('MPTCP', m.data['blocked_reason'])
        self.assertEqual(self.host.kernel_rules, {})
        self.assertEqual(self.host.route_list, [DEFAULT])
        self.assertIn(('timer', 'disable'), self.host.actions)

    def test_reboot_restores_only_unexpired_without_renewing_absent_ip(self):
        self.enable()
        self.host.boot = 'boot-two'
        self.host.kernel_rules.clear()
        self.host.route_list = [copy.deepcopy(DEFAULT)]
        self.host.peer_set.clear()
        m = self.manager(2000)
        m.tick()
        self.assertIn(A + '/32', self.host.kernel_rules)
        self.assertEqual(m.data['entries'][A]['expires_at'], 2800)
        self.host.boot = 'boot-three'
        self.host.kernel_rules.clear()
        self.host.route_list = [copy.deepcopy(DEFAULT)]
        m = self.manager(2900)
        m.tick()
        self.assertEqual(m.data['entries'], {})
        self.assertEqual(self.host.kernel_rules, {})

    def test_off_removes_only_ours_and_reports_draining(self):
        self.enable()
        foreign = {'id': 99, 'rate': 10, 'gain': 20, 'lock': 1, 'members': 1, 'sent': 0}
        self.host.kernel_rules[B + '/32'] = foreign.copy()
        self.host.remaining_connections = 3
        m = self.manager(1200)
        m.off()
        self.assertFalse(m.data['enabled'])
        self.assertEqual(m.data['entries'], {})
        self.assertEqual(self.host.kernel_rules, {B + '/32': foreign})
        self.assertTrue(m.status()['shutdown_pending'])
        self.assertIn(('timer', 'disable'), self.host.actions)

    def test_off_cleanup_failure_retains_record_and_retries_without_adding(self):
        self.enable()
        self.host.fail_rule_del = True
        m = self.manager(1200)
        m.off()
        self.assertFalse(m.data['enabled'])
        self.assertEqual(m.data['entries'][A]['phase'], 'cleanup')
        self.assertTrue(m.data['entries'][A]['error'])
        self.assertEqual(self.host.actions[-1], ('timer', 'start'))
        self.host.fail_rule_del = False
        self.host.peer_set.add(B)
        m = self.manager(1260)
        m.tick()
        self.assertEqual(m.data['entries'], {})
        self.assertEqual(self.host.kernel_rules, {})

    def test_foreign_rule_conflict_expires_without_deleting_foreign_rule(self):
        foreign = {'id': 90, 'rate': 100, 'gain': 20, 'lock': 1, 'members': 0, 'sent': 0}
        self.host.kernel_rules[A + '/32'] = foreign.copy()
        m = self.enable()
        self.assertTrue(m.data['entries'][A]['error'])
        self.host.peer_set.clear()
        m = self.manager(2800)
        m.tick()
        self.assertEqual(m.data['entries'], {})
        self.assertEqual(self.host.kernel_rules[A + '/32'], foreign)

    def test_existing_exact_route_never_overwritten(self):
        foreign = {'dst': A + '/32', 'dev': 'eth1', 'protocol': 4}
        self.host.route_list.append(foreign.copy())
        m = self.enable()
        self.assertTrue(m.data['entries'][A]['error'])
        self.assertEqual(self.host.kernel_rules, {})
        self.assertIn(foreign, self.host.route_list)

    def test_route_failure_keeps_rule_identity_for_recovery_and_off(self):
        self.host.fail_route_add = True
        m = self.enable()
        self.assertEqual(m.data['entries'][A]['phase'], 'route_pending')
        self.assertIsNotNone(m.data['entries'][A]['rule_id'])
        self.host.fail_route_add = False
        m = self.manager(1060)
        m.tick()
        self.assertEqual(m.data['entries'][A]['phase'], 'active')
        m.off()
        self.assertEqual(self.host.kernel_rules, {})

    def test_unconfirmed_rule_after_crash_is_not_adopted(self):
        m = self.enable()
        m.data['entries'][A].update(rule_id=None, phase='rule_pending')
        m.save()
        self.host.actions.clear()
        m = self.manager(1060)
        m.tick()
        self.assertTrue(m.data['entries'][A]['error'])
        self.assertEqual(self.host.actions, [])

    def test_foreign_modification_is_not_deleted(self):
        self.enable()
        self.host.kernel_rules[A + '/32']['rate'] = 1
        m = self.manager(1100)
        m.off()
        self.assertEqual(self.host.kernel_rules[A + '/32']['rate'], 1)
        self.assertIn(A, m.data['entries'])
        self.assertTrue(m.data['entries'][A]['error'])

    def test_record_cap_and_atomic_single_state_file(self):
        self.cfg['max_ips'] = 1
        self.host.peer_set.add(B)
        m = self.enable()
        self.assertEqual(len(m.data['entries']), 1)
        self.assertTrue(m.data['error'])
        for tick in range(10):
            self.manager(1060 + tick).tick()
        self.assertEqual([p.name for p in Path(self.tmp.name).iterdir()], ['state.json'])
        self.assertEqual(len(json.loads(self.store.path.read_text())['entries']), 1)

    def test_changed_gateway_rebuilds_only_owned_route(self):
        self.enable()
        self.host.route_list[0]['gateway'] = '192.0.2.2'
        m = self.manager(1060)
        m.tick()
        self.assertEqual(m.data['entries'][A]['plan']['gateway'], '192.0.2.2')
        self.assertEqual(len(self.host.kernel_rules), 1)

    def test_missing_rule_removes_selection_route_before_reinstall(self):
        self.enable()
        self.host.kernel_rules.clear()
        self.host.actions.clear()
        self.manager(1060).tick()
        self.assertEqual(self.host.actions[0][:4], ('ip', '-4', 'route', 'del'))
        self.assertEqual(len(self.host.kernel_rules), 1)

    def test_empty_rule_list_does_not_claim_existing_sockets_recovered(self):
        m = self.manager(1000)
        self.host.remaining_connections = 7
        status = m.status()
        self.assertEqual(status['entries'], {})
        self.assertTrue(status['shutdown_pending'])

    def test_policy_routing_is_rejected_without_mutation(self):
        self.host.policy.append({'priority': 100, 'src': 'all', 'table': 100})
        m = self.enable()
        self.assertTrue(m.data['entries'][A]['error'])
        self.assertEqual(self.host.kernel_rules, {})
        self.assertEqual(self.host.route_list, [DEFAULT])

    def test_corrupt_state_is_never_silently_replaced(self):
        self.store.path.write_text('{broken')
        with self.assertRaises(w.WatchError):
            self.manager(1000)
        self.assertEqual(self.store.path.read_text(), '{broken')

    def test_incident_block_prevents_reenable_before_any_host_mutation(self):
        m = self.manager(1000)
        m.data['blocked_reason'] = 'kernel MPTCP fault requires investigation'
        m.save()
        with self.assertRaises(w.WatchError):
            m.on()
        self.assertFalse(m.data['enabled'])
        self.assertEqual(self.host.actions, [])

    def test_failed_removals_do_not_starve_later_expired_records(self):
        self.host.peer_set = {'8.8.8.{}'.format(i) for i in range(1, w.MAX_ACTIONS + 2)}
        self.enable()
        last = '8.8.8.{}'.format(w.MAX_ACTIONS + 1)
        self.host.peer_set.clear()
        self.host.fail_rule_del = True
        m = self.manager(2800)
        m.tick()
        self.assertIn(last, m.data['entries'])
        m = self.manager(2860)
        m.tick()
        self.assertNotIn(last, m.data['entries'])
        self.assertEqual(len(m.data['entries']), w.MAX_ACTIONS)


class ParsingTests(unittest.TestCase):
    def test_discover_xboard_excludes_health_port_even_when_it_is_the_only_listener(self):
        config_path = '/etc/xboard-node/config.yml'
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            process = proc / '765'
            config = process / 'root' / config_path.lstrip('/')
            config.parent.mkdir(parents=True)
            (process / 'exe').symlink_to('/usr/local/bin/xboard-node')
            (process / 'cmdline').write_bytes(('xboard-node\0-c\0' + config_path + '\0').encode())
            host = w.Host()
            after_config = CONTAINER_INFO.replace('2026-01-01T00:00:00Z', '2099-01-01T00:00:00Z')
            with patch.object(w, 'PROC', proc), patch.object(host, 'run', return_value=after_config) as inspect, \
                    patch.object(host, 'listener_protocols') as listeners:
                for yaml_config in ('health_port: 9000\n',
                                    'health_port: 443\ninstances:\n  - health_port: 9000\n  - health_port: 8443\n'):
                    with self.subTest(yaml_config=yaml_config):
                        config.write_text(yaml_config)
                        listeners.return_value = {9000: {6}}
                        with self.assertRaisesRegex(w.WatchError, '没有可选'):
                            host.discover_ports('custom-node')
                        listeners.return_value = {443: {6}, 9000: {6}, 8443: {262}}
                        self.assertEqual(host.discover_ports('custom-node'), [443, 8443])
                inspect.return_value = CONTAINER_INFO.replace('2026', '2000')
                with self.assertRaisesRegex(w.WatchError, '请手动填写'):
                    host.discover_ports('custom-node')
                inspect.return_value = after_config
                config.rename(config.with_name('previous.yml'))
                config.symlink_to(config.with_name('previous.yml'))
                with self.assertRaisesRegex(w.WatchError, '请手动填写'):
                    host.discover_ports('custom-node')

    def test_preview_rejects_recreated_container_with_same_name_before_probing_ports(self):
        host = w.Host()
        replaced = CONTAINER_INFO.replace('a' * 64, 'b' * 64)
        target = host.port_target(CFG['container'], CONTAINER_INFO.split())
        with patch.object(host, 'run', return_value=replaced), patch.object(host, 'validate_plain_tcp') as probe:
            with self.assertRaisesRegex(w.WatchError, '请重新选择端口'):
                host.peers(CFG, expected_target=target)
        probe.assert_not_called()

    def test_discover_ports_uses_container_listeners_and_filters_loopback_and_udp(self):
        listeners = {
            11: (socket.AF_INET, '0.0.0.0', 443, True, 6),
            12: (socket.AF_INET6, '::', 443, True, 6),
            13: (socket.AF_INET6, '::', 8443, True, 262),
            14: (socket.AF_INET, '127.0.0.1', 9000, True, 6),
            15: (socket.AF_INET6, '::ffff:127.0.0.1', 9001, True, 6),
            16: (socket.AF_INET, '0.0.0.0', 9443, False, 17),
        }

        def syscall(number, *args):
            if number == 434:
                self.assertEqual(args[0], 765)
                return 1000
            self.assertEqual(number, 438)
            return args[1]

        def listener(fileno):
            family, address, port, listening, protocol = listeners[fileno]
            sock = MagicMock()
            sock.__enter__.return_value = sock
            sock.family = family
            sock.getsockname.return_value = (address, port)
            sock.getsockopt.side_effect = lambda level, option: listening if option == socket.SO_ACCEPTCONN else protocol
            return sock

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / '765/fd'
            root.mkdir(parents=True)
            (root.parent / 'exe').symlink_to('/usr/bin/test-server')
            for fd in listeners:
                (root / str(fd)).symlink_to('socket:[{}]'.format(fd))
            host = w.Host()
            with patch.object(w, 'PROC', Path(directory)), patch.object(w.ctypes, 'CDLL') as lib, \
                 patch.object(w.socket, 'socket', side_effect=listener), patch.object(w.os, 'close'), \
                 patch.object(host, 'run', return_value=CONTAINER_INFO) as inspect:
                lib.return_value.syscall.side_effect = syscall
                self.assertEqual(host.discover_ports('xboard-node'), [443, 8443])
                self.assertEqual(inspect.call_count, 2)
                self.assertTrue(all(call.args[0][-1] == 'xboard-node' for call in inspect.call_args_list))
                host.validate_plain_tcp(765, [443])
                with self.assertRaisesRegex(w.UnsafeListener, '8443'):
                    host.validate_plain_tcp(765, [8443])
                inspect.side_effect = [CONTAINER_INFO, CONTAINER_INFO.replace('765 ', '766 ')]
                with self.assertRaisesRegex(w.WatchError, '容器发生变化'):
                    host.discover_ports('xboard-node')

    def test_kernel_oops_requires_recovery_before_socket_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'sys/kernel').mkdir(parents=True)
            (root / 'sys/kernel/tainted').write_text(str(4096 | 128))
            with patch.object(w, 'PROC', root), patch.object(w.ctypes, 'CDLL', side_effect=AssertionError('must reject first')):
                with self.assertRaises(w.UnsafeListener):
                    w.Host().validate_plain_tcp(765, [2053])

    def test_actual_listener_protocol_guard(self):
        class Lib:
            def syscall(self, number, *args): return 1000 if number == 434 else 1001
        class Conn:
            family = socket.AF_INET
            def __init__(self, protocol): self.protocol = protocol
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def getsockname(self): return ('0.0.0.0', 2053)
            def getsockopt(self, level, option):
                return 1 if option == socket.SO_ACCEPTCONN else self.protocol
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / '765/fd').mkdir(parents=True)
            (root / '765/fd/12').symlink_to('socket:[123]')
            for protocol in (6, 262):
                with patch.object(w, 'PROC', root), patch.object(w.ctypes, 'CDLL', return_value=Lib()), \
                     patch.object(w.socket, 'socket', return_value=Conn(protocol)), patch.object(w.os, 'close'):
                    if protocol == 6:
                        w.Host().validate_plain_tcp(765, [2053])
                    else:
                        with self.assertRaises(w.UnsafeListener):
                            w.Host().validate_plain_tcp(765, [2053])
    def test_proc_collector_uses_process_socket_ownership_without_ss(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / '765'
            (root / 'fd').mkdir(parents=True)
            (root / 'net').mkdir()
            (root / 'fd/1').symlink_to('socket:[101]')
            (root / 'fd/2').symlink_to('socket:[102]')
            rows = ['header',
                    '0: 00000000:0805 00000000:0000 0A 0:0 0:0 0 0 0 101',
                    '1: 00000000:0805 04030201:1234 01 0:0 0:0 0 0 0 102',
                    '2: 00000000:0805 08080808:1234 01 0:0 0:0 0 0 0 999']
            (root / 'net/tcp').write_text('\n'.join(rows))
            host = w.Host()
            host.validate_plain_tcp = lambda pid, ports: None
            def run(argv):
                self.assertEqual(argv[:2], ['docker', 'inspect'])
                return CONTAINER_INFO
            host.run = run
            with patch.object(w, 'PROC', Path(directory)):
                self.assertEqual(host.peers(CFG), {'1.2.3.4'})

    def test_uninterruptible_child_timeout_never_calls_unbounded_wait(self):
        class UnkillableProcess:
            pid = 99
            returncode = None
            stdout = io.StringIO()
            stderr = io.StringIO()
            def __enter__(self): return self
            def __exit__(self, *args): self.wait()
            def communicate(self, *args, **kwargs):
                raise subprocess.TimeoutExpired('ss', 8)
            def kill(self): pass
            def wait(self, timeout=None):
                if timeout is None:
                    raise AssertionError('unbounded wait on an uninterruptible child')
                raise subprocess.TimeoutExpired('ss', timeout)
        with patch.object(w.subprocess, 'Popen', return_value=UnkillableProcess()):
            with self.assertRaises(w.WatchError):
                w.Host().run(['ss', '-Htin'])

    def test_status_never_invokes_sock_diag_and_reports_unknown(self):
        host = w.Host()
        host.run = lambda *args, **kwargs: self.fail('status must not invoke ss / SOCK_DIAG')
        with tempfile.TemporaryDirectory() as directory:
            rules = Path(directory) / 'rules'
            rules.write_text('')
            with patch.object(w, 'RULES', rules):
                self.assertIsNone(host.brutal_connections())

    def test_load_uses_upstream_kernel_module_name(self):
        with tempfile.TemporaryDirectory() as directory:
            rules = Path(directory) / 'rules'
            host = w.Host()
            calls = []
            def run(argv):
                calls.append(argv)
                rules.write_text('')
                return ''
            host.run = run
            with patch.object(w, 'RULES', rules):
                host.module(load=True)
            self.assertEqual(calls, [['modprobe', 'brutal']])

    def test_iproute_5_9_numeric_strings_are_normal_default_policy(self):
        rows = [{'priority': 0, 'src': 'all', 'table': '255'},
                {'priority': 32766, 'src': 'all', 'table': '254'},
                {'priority': 32767, 'src': 'all', 'table': '253'}]
        self.assertTrue(w.simple_policy(rows))
        self.assertFalse(w.simple_policy(rows + [{'priority': 100, 'src': 'all', 'table': '100'}]))
        plan = w.plan_route(A, [{'dst': '0.0.0.0/1', 'dev': 'eth0', 'scope': '253', 'protocol': '2'}])
        self.assertEqual(plan['scope'], 'link')

    def test_pid_port_established_filter_and_ip_dedup(self):
        text = '\n'.join([
            'ESTAB 0 0 [::ffff:198.51.100.1]:2053 [::ffff:8.8.8.8]:123 users:(("xboard-node",pid=765,fd=12))',
            'ESTAB 0 0 198.51.100.1:2053 8.8.8.8:456 users:(("xboard-node",pid=765,fd=13))',
            'ESTAB 0 0 198.51.100.1:22 9.9.9.9:123 users:(("sshd",pid=592,fd=3))',
            'SYN-RECV 0 0 198.51.100.1:2053 9.9.9.9:456 users:(("xboard-node",pid=765,fd=14))',
            'ESTAB 0 0 198.51.100.1:2053 1.1.1.1:123 users:(("other",pid=1765,fd=3))',
            'ESTAB 0 0 198.51.100.1:2053 127.0.0.1:123 users:(("xboard-node",pid=765,fd=15))'])
        self.assertEqual(w.parse_peers(text, 765, [2053], []), {A})
        self.assertEqual(w.parse_peers(text, 765, [2053], [A + '/32']), set())

    def test_ipv6_host_prefix_and_route(self):
        address = '2606:4700:4700::1111'
        plan = w.plan_route(address, [{'dst': 'default', 'gateway': 'fe80::1', 'dev': 'eth0', 'pref': 'medium', 'expires': 60}])
        self.assertEqual(plan['dst'], address + '/128')
        self.assertEqual(w.route_command('add', plan)[:2], ['ip', '-6'])

    def test_special_route_metrics_rejected_not_silently_lost(self):
        route = dict(DEFAULT, metrics=[{'mtu': 1400}])
        with self.assertRaises(w.WatchError):
            w.plan_route(A, [route])

    def test_rule_parser_requires_v2_fields(self):
        rules = w.parse_rules('dst=8.8.8.8/32 rate=12500000 gain=20 lock=1 id=4 members=3 sent=10\n')
        self.assertEqual(rules[A + '/32']['members'], 3)
        with self.assertRaises(w.WatchError):
            w.parse_rules('dst=8.8.8.8/32 rate=12500000')


if __name__ == '__main__':
    unittest.main()
