import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location('app', Path(__file__).with_name('pve-report-appliance.py'))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)


def ok(data):
    return {'ok': True, 'data': data}


class Checks(unittest.TestCase):
    def test_report_and_partial_backups(self):
        now = 1796095000
        data = dict(node='pve-a', time=now - 3600, inventory=ok([
            dict(type='lxc', vmid=100, name='nextcloud', status='running'),
            dict(type='qemu', vmid=102, name='haos', status='running'),
            dict(type='qemu', vmid=103, name='template', template=1),
        ]), version=ok('8.4.18'), jobs=ok([dict(time=now-20, status='job errors')]),
            apt=ok([dict(time=now-10, status='OK')]), packages=ok(185),
            storage_discovery=True, backups={'bk': ok([dict(id=100, time=now-8*86400)]),
                                               'nas': {'ok': False}})
        report = app.render(data, 'pve-a', now=now)
        for t in ('pve-a | Proxmox Report', 'Pending package updates: 185',
                  'OUTDATED', 'NO BACKUP FOUND ON CHECKED STORAGE',
                  'Storage(s) NOT VERIFIED: nas', 'job errors', 'out of support'):
            self.assertIn(t, report)
        self.assertNotIn('template', report)
        self.assertNotIn('NO BACKUP FOUND', app.render(data, 'pve-a', now=now+4*3600))
        data['packages'] = ok(0)
        self.assertIn('Pending package updates: 0', app.render(data, 'pve-a', now=now))

    def test_calendars(self):
        for f, d in [('daily', None), ('weekly', 'Mon'), ('monthly', 28)]:
            out = app.calendar_for(f, 'Europe/Rome', '10:00', d)
            subprocess.run(['systemd-analyze', 'calendar', out], check=True, capture_output=True)
        for hour in ('25:00', '\nOnCalendar=hourly'):
            with self.assertRaises(ValueError):
                app.calendar_for('weekly', 'Europe/Rome', hour, 'Mon')

    def test_gather_count_and_archive_metadata(self):
        def fake(path, *args):
            if path == '/nodes/pve-a/storage': return [{'storage':'bk'}]
            if path.endswith('/content'):
                return [{'volid':'bk:backup/vzdump-lxc-100-2026_12_01-04_00_04.tar.zst', 'ctime':1,
                         'notes':'do not forward this'}]
            if path.endswith('/version'): return {'version':'9.2.0'}
            if path.endswith('/tasks'): return []
            if path == '/cluster/resources':
                return [{'node':'pve-a','type':'lxc','vmid':100}, {'node':'pve-b','type':'lxc','vmid':110}]
            raise AssertionError(path)
        with patch.object(app, 'pve', side_effect=fake), patch.object(app, 'cmd', return_value=(
                'Listing...\nbash/stable 1.2 amd64\npve-manager/stable 9.2 amd64\nnot a package')):
            d=app.gather('pve-a', [])
        self.assertEqual(d['packages']['data'], 2)
        self.assertEqual(d['backups']['bk']['data'][0]['id'], 100)
        self.assertNotIn('notes', json.dumps(d))
        self.assertEqual(len(d['inventory']['data']), 1)

    def test_smtp(self):
        for mode, port, auth in [('starttls', 587, 'password'), ('tls', 465, 'password'), ('relay', 25, 'none')]:
            smtp, tls = MagicMock(), MagicMock()
            client = tls.return_value if mode == 'tls' else smtp.return_value
            client.send_message.return_value={}
            cfg=dict(mode=mode, port=port, auth=auth, host='smtp.example.net',
                     user='a@example.net', password='fixture', sender='a@example.net',
                     recipients=['x@example.org','y@example.org'])
            app.send_email(cfg, '[pve] Proxmox Report', 'body', smtp, tls)
            self.assertEqual(client.starttls.called, mode == 'starttls')
            self.assertEqual(client.login.called, auth == 'password')
            self.assertEqual(client.send_message.call_args.kwargs['to_addrs'], cfg['recipients'])
            self.assertEqual(client.send_message.call_args.args[0]['Subject'], '[pve] Proxmox Report')
            client.send_message.return_value={'y@example.org':(550,b'fixture')}
            with self.assertRaises(RuntimeError):
                app.send_email(cfg, 'test', 'body', smtp, tls)
        with self.assertRaises(ValueError):
            app.send_email(dict(mode='relay',auth='password'), 'test', 'body')

    def test_protected_files_and_preview(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'state'
            app.write_json(path, {'password':'fixture'})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(app.read(path), {'password':'fixture'})
            with patch.object(app, 'STATE', Path(d)):
                self.assertIn('could not be verified', app.do_preview('pve-a'))
                with self.assertRaises(ValueError):
                    app.do_send('pve-a')

    def test_create_command(self):
        with patch.object(app, 'info', side_effect=['local:vztmpl/debian-13-standard_13.1-1_amd64.tar.zst',
             'local-lvm','8','vmbr0','192.0.2.100/24','192.0.2.1','20']), patch.object(app, 'yes', return_value=True),              patch.object(app, 'cmd') as command:
            self.assertTrue(app.new_ct(500,'pve-a'))
        args=command.call_args_list[0].args
        self.assertIn('name=eth0,bridge=vmbr0,ip=192.0.2.100/24,gw=192.0.2.1,tag=20',args)
        self.assertEqual(command.call_args_list[-1].args, ('pct','start','500'))


if __name__ == '__main__':
    unittest.main()
