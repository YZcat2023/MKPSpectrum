"""Offline checks for U1 height selection. No real printer, inputs or framebuffer."""
import ast
import base64
import contextlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import requests

from flat_preset import height_plan, height_ready
from mkp_flat_height import FlatHeight, LIMITS, jog_target
from mkp_flat_panel import Gesture, KEYS, DIRECTIONS, STEPS, TOP, FAULT_FOOTER, hit, ensure_visible
import mkp_panel_helper
from gcode_shell_command import ShellCommand, _MbrushUnavailable

GRAB = 'G1 Y135 F20000\nG1 X250 F20000\nG1 Y50 F2000\nG1 Y8 F2000\nZUPADJUST\nG1 Y90 F2000'
RETURN = 'G1 X250 F20000\nG1 Y135 F20000\nG1 Y50 F2000\nG1 Y8 F2000\nG1 Z20\nG1 Y50 F2000\nZRESTOREADJUST'


def finger(key):
    x, y, x1, y1 = KEYS[key]
    return (3, (x+x1)//2, (y+y1)//2)


class InputTests(unittest.TestCase):
    def test_wake_discards_blind_press(self):
        g = Gesture('adjust')
        g.sample([], 0)
        g.sample([finger('Z-')], .2)
        power = Mock()
        power.read_text.side_effect = ['4\n', '0\n', '0\n']
        drm_status = Mock()
        drm_status.exists.return_value = True
        drm_status.read_text.side_effect = ['disconnected\n', 'disconnected\n', 'disconnected\n', 'connected\n']
        fb = object()
        ioctl = Mock()
        with patch.dict('sys.modules', {'fcntl': Mock(ioctl=ioctl)}):
            self.assertFalse(ensure_visible(fb, g, power, drm_status))
            self.assertFalse(ensure_visible(fb, g, power, drm_status))
            self.assertTrue(ensure_visible(fb, g, power, drm_status))
        self.assertEqual(ioctl.call_count, 2)
        ioctl.assert_called_with(fb, 0x4611, 0)
        self.assertIsNone(g.sample([finger('Z-')], 1))
        self.assertIsNone(g.sample([], 1.2))
        g.sample([finger('Z-')], 1.5)
        self.assertEqual(g.sample([], 1.6), ('Z-', 1))

    def test_fullscreen_overlay_and_direction_hitboxes(self):
        self.assertEqual(TOP, 0)  # cover native ticker/status, do not yield space
        self.assertEqual(hit('fault', 300, 290), 'ok')
        self.assertIsNone(hit('fault', 70, 290))  # fault dialog has one action
        for phase in ('move', 'adjust'):
            for key, rect in KEYS.items():
                self.assertGreaterEqual(rect[1], TOP)
                self.assertEqual(hit(phase, *finger(key)[1:]), key)
            self.assertIsNone(hit(phase, 125, TOP-1))

    def test_arrow_positions_follow_platform(self):
        self.assertLess(KEYS['Y+'][1], KEYS['Y-'][1])
        self.assertLess(KEYS['X-'][0], KEYS['X+'][0])
        self.assertLess(KEYS['Z-'][1], KEYS['Z+'][1])
        self.assertEqual(jog_target((100, 100, 90), LIMITS, 'Z-', 1), 89)
        self.assertEqual(jog_target((100, 100, 90), LIMITS, 'Z+', 1), 91)

    def test_tap_each_axis_and_step(self):
        for key in DIRECTIONS:
            for step in STEPS:
                g = Gesture('adjust')
                g.sample([], 0)
                g.sample([finger(step)], .1)
                self.assertIsNone(g.sample([], .2))
                self.assertIsNone(g.sample([finger(key)], .3))
                self.assertEqual(g.sample([], .45), (key, float(step)))
                self.assertIsNone(g.sample([], .6))

    def test_hold_no_queue_release(self):
        for key in DIRECTIONS:
            g = Gesture('adjust')
            g.step = '10'
            f = [finger(key)]
            g.sample([], 0)
            g.sample(f, .1)
            self.assertIsNone(g.sample(f, .42))
            for n in range(10):
                action, amount = g.sample(f, .5+n*.25)
                self.assertEqual(action, key)
                self.assertLessEqual(amount, .3 if key == 'Z-' else 1)
                self.assertIsNone(g.sample(f, .6+n*.25, busy=True))
            self.assertIsNone(g.sample([], 3, busy=True))
            self.assertIsNone(g.sample([], 4))

    def test_no_drag_multitouch_or_inherited_contact(self):
        for invalid in [[finger('ok')], [finger('X+'), finger('Y-')], [(4,250,115)], [(3,0,0)]]:
            g = Gesture('adjust')
            g.sample([finger('ok')], .01)
            self.assertIsNone(g.sample([], .1))
            g.sample([finger('X+')], .2)
            self.assertIsNone(g.sample(invalid, .8))
            self.assertIsNone(g.sample([finger('X+')], .9))
            self.assertIsNone(g.sample([], 1))

    def test_limits_and_dock_validation(self):
        self.assertIsNone(jog_target((10,90,62), LIMITS, 'Z-', .1))
        self.assertIsNone(jog_target((10,90,90), LIMITS, 'X-', 10))
        self.assertIsNone(jog_target((260,250,90), LIMITS, 'Y+', 1))
        self.assertEqual(jog_target((20,90,72), LIMITS, 'Z-', 10), 62)
        with self.assertRaises(ValueError):
            height_plan('G91\nG1 X1 Y2 Z62', 'G1 X1 Y2 Z3')
        with self.assertRaises(ValueError):
            height_plan('G1 X2', 'G1 X1 Y2 Z3')
        self.assertEqual(height_plan('MKP_INK_BEGIN\nG1 X1 Y2 Z62', 'G1 X1 Y2 Z3\nMKP_INK_END'),
                         ('G1 X1 Y2 Z62', 'G1 X1 Y2 Z3'))

    def test_no_send_without_capability(self):
        with patch.object(requests, 'get', side_effect=requests.Timeout):
            self.assertFalse(height_ready(requests, 'offline.invalid'))
        with patch.object(requests, 'get') as get:
            get.return_value.json.return_value = {'result': {'status': {}}}
            self.assertFalse(height_ready(requests, 'offline.invalid'))

    def test_panel_helper_releases_gui_on_disconnect(self):
        mgr = mkp_panel_helper.PanelSessionManager()
        conn = Mock()
        conn.recv.side_effect = [b'acquire\n', b'']
        with patch.object(mkp_panel_helper, 'wake_display') as wake, \
                patch.object(mkp_panel_helper, 'find_native_gui_pids', return_value=[1340]), \
                patch.object(mkp_panel_helper, 'signal_pids', side_effect=[[1340], [1340]]) as sig, \
                patch.object(mkp_panel_helper.signal, 'SIGSTOP', 19, create=True), \
                patch.object(mkp_panel_helper.signal, 'SIGCONT', 18, create=True):
            mkp_panel_helper.handle_client(conn, mgr)
        wake.assert_called_once()
        self.assertEqual(sig.call_count, 2)
        self.assertEqual(sig.call_args_list[0][0], ([1340], 19))
        self.assertEqual(sig.call_args_list[1][0], ([1340], 18))


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.h = h = FlatHeight.__new__(FlatHeight)
        self.pos = [250., 90., 62.]
        self.moves = []
        h.printer = Mock()
        h.printer.get_state_message.return_value = ('ready', 'ready')
        h.printer.command_error = ValueError
        h.printer.lookup_object.side_effect = lambda name: getattr(self, name)
        self.cmd = Mock()
        self.cmd.get_float.side_effect = dict(X=85., Y=160., XMIN=10., YMIN=70., XMAX=260., YMAX=250.).get
        self.cmd.error.side_effect = lambda message, **kwargs: ValueError(message)
        self.pause_resume = Mock(is_paused=True, sd_paused=True)
        self.print_stats = Mock()
        self.print_stats.get_status.return_value = {'state': 'paused'}
        self.virtual_sdcard = Mock(current_file=object(), file_position=10)
        self.virtual_sdcard.is_active.return_value = False
        self.virtual_sdcard.is_cmd_from_sd.return_value = True
        self.toolhead = Mock()
        self.toolhead.get_status.side_effect = lambda t: dict(
            position=list(self.pos), axis_minimum=(0,0,-6), axis_maximum=(271,335,275), homed_axes='xyz')
        self.gcode_move = Mock()
        self.gcode_move.get_status.side_effect = lambda t: dict(
            absolute_coordinates=True, gcode_position=self.pos[:])
        self.mounted = False
        self.mkp_ink_guard = Mock(_mkp_active=False)
        self.mkp_ink_guard._matches.side_effect = lambda state: state == (
            'possibly_mounted' if self.mounted else 'docked')
        h.gcode, h.reactor, h.timer = Mock(), Mock(), Mock()
        h.fault_timer = Mock()
        h.fault_ack = h.fault_previous = h.fault_reason = h.fault_file = None
        h.gcode.get_mutex.side_effect = contextlib.nullcontext
        h.reactor.monotonic.side_effect = time.monotonic
        self.commands = {}
        def register(name, fn):
            if fn is None:
                return Mock()
            self.commands[name] = fn
        def run(script):
            self.moves.append(script)
            if script.startswith('G1 '):
                for part in script.split()[1:]:
                    if part[0] in 'XYZ':
                        self.pos['XYZ'.index(part[0])] = float(part[1:])
        h.gcode.register_command.side_effect = register
        h.gcode.run_script_from_command.side_effect = run
        h.channel = h.worker = h.height = h.job = None
        h.phase = 'idle'
        h._ready()
        h.available = True
        h.clear(self.cmd)

    def send(self, key, amount=0., age=0.):
        h = self.h
        h.channel = Mock()
        h.last_xyz = tuple(self.pos)
        h.position = self.virtual_sdcard.file_position
        h.channel.recv.return_value = json.dumps((time.monotonic()-age, key, amount)).encode()
        h._poll(time.monotonic())

    def start(self):
        self.assertEqual(self.h.phase, 'clear')
        self.assertEqual(self.moves, ['PAUSE_BASE'])
        self.send('ok')
        self.mounted = self.mkp_ink_guard._mkp_active = True
        self.h.adjust(self.cmd)
        self.assertEqual(self.pos, [85., 160., 122.9])

    def test_repeat_and_return(self):
        self.start()
        self.send('Z-', 10)
        self.send('X+', 1)
        self.send('ok')
        self.assertEqual(self.pos, [85., 160., 112.9])
        self.assertEqual(self.h.height, 112.9)
        self.assertEqual(self.h.phase, 'printing')
        self.h.lift(self.cmd)
        self.pos[:2] = [251, 150]
        self.h.restore(self.cmd)
        self.assertEqual(self.pos, [85., 160., 112.9])
        self.h.remove(self.cmd)
        self.assertEqual(self.pos[2], 200)  # match U1 PRINT_END platform drop
        self.assertEqual(self.h.phase, 'remove')
        before_confirm = list(self.moves)
        self.send('ok')
        self.assertEqual(self.pos[2], 200)  # do not approach dock before user clears
        self.assertEqual(self.h.phase, 'returning')
        self.assertEqual(self.moves[:len(before_confirm)], before_confirm)
        self.mounted = False
        self.h.done(self.cmd)
        self.assertEqual(self.h.phase, 'idle')
        self.assertIsNone(self.h.height)
        self.assertEqual(self.pause_resume.cmd_RESUME_BASE.call_count, 3)

    def test_fault_dialog_retries_without_motion(self):
        self.start()
        self.send('ok')
        self.assertEqual(self.h.phase, 'printing')
        moves = list(self.moves)
        self.assertTrue(self.h.raise_fault('connection'))
        self.assertEqual(self.h.phase, 'fault')
        self.assertEqual(self.moves, moves)
        self.h.channel = Mock()
        self.h.position = self.virtual_sdcard.file_position
        self.h.channel.recv.return_value = json.dumps((time.monotonic(), 'ok', 0)).encode()
        self.h._fault_poll(time.monotonic())
        self.assertEqual(self.h.phase, 'printing')
        self.assertEqual(self.h.take_fault_ack(), 'retry')
        self.assertEqual(self.moves, moves)

    def test_fault_dialog_also_works_without_thick_mode(self):
        self.h._reset()
        self.h.available = True
        self.virtual_sdcard.current_file = object()
        self.assertTrue(self.h.raise_fault('connection'))
        self.assertEqual(self.h.phase, 'fault')
        self.h.channel = Mock()
        self.h.channel.recv.return_value = json.dumps((time.monotonic(), 'ok', 0)).encode()
        self.h._fault_poll(time.monotonic())
        self.assertEqual(self.h.phase, 'idle')
        self.assertEqual(self.h.take_fault_ack(), 'retry')

    def test_shell_outage_waits_for_touch_retry(self):
        c = ShellCommand.__new__(ShellCommand)
        c.name = 'mbrush_upload'
        c._respond = Mock()
        c.gcode = Mock()
        c.gcode.error = Mock(side_effect=ValueError)
        flat = Mock(phase='fault', job=object(), fault_file=object())
        flat.raise_fault.return_value = True
        flat.take_fault_ack.return_value = 'retry'
        c.printer = Mock()
        c.printer.lookup_object.return_value = flat
        c._builtin_upload = Mock(side_effect=[_MbrushUnavailable('offline'), None])
        c._cmd_builtin({})
        self.assertEqual(c._builtin_upload.call_count, 2)
        flat.raise_fault.assert_called_once_with('connection')
        c.gcode.error.assert_not_called()
        raw_calls = [call.args[0] for call in c.gcode.respond_raw.call_args_list]
        self.assertTrue(any(msg.startswith('// action:prompt_begin ') for msg in raw_calls))
        self.assertTrue(any(msg == '// action:prompt_show' for msg in raw_calls))
        self.assertTrue(any(msg == '// action:prompt_end' for msg in raw_calls))

    def test_shell_outage_lowers_z_to_63_and_restores_on_upload_retry(self):
        c = ShellCommand.__new__(ShellCommand)
        c.name = 'mbrush_upload'
        c._respond = Mock()
        c.gcode = Mock()
        toolhead = Mock()
        toolhead.get_status.return_value = {'homed_axes': 'xyz'}
        gcode_move = Mock()
        gcode_move.get_status.return_value = {'gcode_position': [100., 150., 10.]}
        flat = Mock(phase='fault', job=object(), fault_file=object())
        flat.raise_fault.return_value = True
        flat.take_fault_ack.return_value = 'retry'
        c.printer = Mock()
        c.printer.lookup_object.side_effect = lambda name, default=None: {
            'toolhead': toolhead,
            'gcode_move': gcode_move,
            'mkp_flat_height': flat,
        }.get(name, default)
        c._builtin_upload = Mock(side_effect=[_MbrushUnavailable('offline'), None])
        c._cmd_builtin({})
        scripts = [call.args[0] for call in c.gcode.run_script_from_command.call_args_list]
        self.assertEqual(scripts, ['G90\nG1 Z63.000 F2000', 'G90\nG1 Z10.000 F2000'])

    def test_find_non_white_blocks_keeps_pale_tint_and_skips_pure_white(self):
        import numpy as np
        from strip_processor import find_non_white_blocks
        arr = np.full((10, 40, 4), 255, dtype=np.uint8)
        # Pure transparent pixels must still be skipped
        arr[:, 2:5, 3] = 0
        # Pale yellow tint (255, 255, 248) previously skipped by >245 must be kept
        arr[2:5, 10:15] = [255, 255, 248, 255]
        # Semi-transparent subtle tint (alpha=8, black) previously skipped by alpha>10 must be kept
        arr[2:5, 25:30] = [0, 0, 0, 8]
        self.assertEqual(find_non_white_blocks(arr), [(10, 15), (25, 30)])

    def test_manual_uses_same_jog_without_sd_or_resume(self):
        self.h._reset()
        self.virtual_sdcard.current_file = None
        self.virtual_sdcard.pl_env_valid = False
        self.virtual_sdcard.is_cmd_from_sd.return_value = False
        self.pause_resume.is_paused = False
        self.mkp_ink_guard._mkp_machine.get_status.return_value = dict(
            main_state='IDLE', action_code='IDLE')
        self.mkp_ink_guard._state.return_value = 'standby'
        self.h.jog(self.cmd)
        self.assertEqual(self.h.phase, 'home')
        self.assertFalse(any('G28' in line for line in self.moves))
        self.send('ok')
        self.assertEqual(self.h.phase, 'move')
        self.assertEqual(self.pos, [135., 155., 100.])
        self.send('X-', 1.)
        self.send('Z-', .1)
        self.assertEqual(self.pos, [134., 155., 99.9])
        self.send('ok')
        self.assertEqual(self.h.phase, 'idle')
        self.pause_resume.cmd_RESUME_BASE.assert_not_called()
        self.assertNotIn('CANCEL_PRINT', self.moves)

    def test_no_skip_or_reuse_after_cancel(self):
        self.start()
        for name in ('RESUME', 'RESUME_BASE', 'M24', 'G28', 'SDCARD_PRINT_PL_RESTORE'):
            with self.assertRaises(ValueError):
                self.commands[name](self.cmd)
        self.send('Z-', 1, age=2)
        self.assertEqual(self.pos[2], 122.9)
        self.send('cancel')
        self.assertEqual(self.h.phase, 'idle')
        self.assertIsNone(self.h.height)
        self.assertTrue(self.mounted)
        with self.assertRaises(ValueError):
            self.h.restore(self.cmd)

    def test_loss_of_home_stays_paused(self):
        self.start()
        self.toolhead.get_status.side_effect = lambda t: dict(homed_axes='')
        with self.assertLogs(level='ERROR'):
            self.send('ok')
        self.assertEqual(self.h.phase, 'fault')
        self.assertEqual(self.pause_resume.cmd_RESUME_BASE.call_count, 1)

    def test_disconnect(self):
        self.start()
        self.h.channel = Mock()
        self.h.channel.recv.return_value = b''
        self.h.position = self.virtual_sdcard.file_position
        with self.assertLogs(level='ERROR'):
            self.h._poll(time.monotonic())
        self.assertEqual(self.h.phase, 'fault')
        self.assertIsNone(self.h.height)


class SliceTests(unittest.TestCase):
    def test_production_slice_offline(self):
        # Exercise the actual slicer and native MBD writer without loading the desktop GUI.
        from PIL import Image, ImageDraw
        path = Path(__file__).with_name('MKPSpectrum.py')
        tree = ast.parse(path.read_bytes())
        fn = next(node for node in ast.walk(tree) if getattr(node, 'name', '') == 'planar_strip_slice')
        ns = {'MBRUSH_USB_ADDRESS': 'offline.invalid'}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), 'exec'), ns)
        api = Mock()
        api._planar_orca_host.return_value = 'offline.invalid'
        api.load_printer_settings.return_value = {'success': True, 'settings': {}}
        preset = dict(density=.5, speed=50, contrast=1, repeat_count=2, dry_time=2, shear_mm=0,
                      cmy=dict(c=1, m=1, y=1, saturation=0, brightness=0), offset=dict(x=0, y=0),
                      machine_name='U1', process_name='test', grab_macro=GRAB, release_macro=RETURN)
        api._read_inkjet_config.return_value = ('test', {'inkjet': preset})
        buf = io.BytesIO()
        img = Image.new('RGB', (270, 270), 'white')
        ImageDraw.Draw(img).rectangle((130,110,155,140), fill='blue')
        img.save(buf, 'PNG')
        png = base64.b64encode(buf.getvalue()).decode()
        def run(mode):
            return ns['planar_strip_slice'](api, png, 0, 'paper', 'test', preset, mode)
        with tempfile.TemporaryDirectory() as output, patch('os.path.expanduser', return_value=output), \
                patch.object(requests, 'get') as get, patch.object(requests, 'post') as post, \
                contextlib.redirect_stdout(io.StringIO()):
            get.return_value.json.return_value = {}
            self.assertEqual(run(True)['height_error'], 'mkpweb.thick_unavailable')
            post.assert_not_called()
            self.assertFalse(list(Path(output).iterdir()))
            get.return_value.json.return_value = {'result': {'status': {
                'mkp_flat_height': dict(version=1, available=True, phase='idle'),
                'webhooks': dict(state='ready'), 'print_stats': dict(state='standby'),
                'virtual_sdcard': dict(is_active=False)}}}
            post.return_value.status_code = 201
            result = run(True)
            self.assertTrue(result['success'], result)
            self.assertEqual(post.call_count, 3)
            code = next(Path(output).glob('*.gcode')).read_text(encoding='utf-8')
            markers = ('MKP_FLAT_CLEAR', 'CHECK_MOTORS_AND_HOME', 'MKP_INK_BEGIN', 'G1 Z62.000',
                       'MKP_FLAT_ADJUST', 'MBRUSH_UPLOAD', 'MKP_FLAT_LIFT', 'MKP_FLAT_RESTORE',
                       'MKP_FLAT_REMOVE', 'G1 Z20', 'MKP_INK_END', 'MKP_FLAT_DONE')
            self.assertEqual([code.index(i) for i in markers], sorted(code.index(i) for i in markers))
            self.assertEqual(code.count('MKP_FLAT_ADJUST'), 1)
            self.assertEqual(code.count('MBRUSH_UPLOAD'), result['blocks'] * 2)
            self.assertNotIn('G1 Z', code.split('MKP_FLAT_ADJUST')[1].split('MKP_FLAT_REMOVE')[0])
            tail = code.split('MKP_FLAT_REMOVE', 1)[1].split('MKP_INK_END', 1)[0]
            self.assertIn('G1 Z20', tail)       # release macro's dock posture
            self.assertIn('G1 Z3.000', tail)    # release macro's ZRESTOREADJUST
            self.assertNotIn('G1 Z62.000', tail)  # never a second grab macro
            self.assertNotIn('G1 Y90', tail)
            end_park = code.split(';=== RELEASE INKJET HEAD ===', 1)[1]
            self.assertLess(end_park.index('G1 Y135 F3000'), end_park.index('G1 X2 F3000'))
            self.assertLess(end_park.index('G1 X2 F3000'), end_park.index('G1 Y2 F3000'))
            get.reset_mock()
            paper = run(False)
            self.assertTrue(paper['success'], paper)
            get.assert_not_called()
            ordinary = next(p.read_text(encoding='utf8') for p in Path(output).glob('*.gcode')
                            if 'MKP_FLAT' not in p.read_text(encoding='utf8'))
            self.assertTrue(ordinary.startswith('CHECK_MOTORS_AND_HOME'))
            self.assertNotIn('MKP_INK_', ordinary)


if __name__ == '__main__':
    unittest.main()
