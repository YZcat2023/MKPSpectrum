"""Klipper extra for interactive MKPSpectrum flat jobs on the Snapmaker U1."""
import json
import logging
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

PANEL = Path(__file__).with_name('mkp_flat_panel.py')
CLEARANCE = 133.0
# U1 PRINT_END lowers the platform to G-code Z=200 when the job finishes.
END_Z = 200.0
# U1 flat inkjet envelope, narrower than the mechanical travel limits.
LIMITS = ((10., 260.), (70., 250.), (62., 122.9))
GATES = ('clear', 'adjust', 'remove', 'fault', 'home', 'move')


def jog_target(xyz, bounds, key, amount):
    if key not in ('X-', 'X+', 'Y-', 'Y+', 'Z-', 'Z+') or amount not in (.1, .3, .5, 1., 10.):
        raise ValueError('Invalid jog')
    axis = 'XYZ'.index(key[0])
    target = round(xyz[axis] + (amount if key[1] == '+' else -amount), 3)
    lo, hi = bounds[axis]
    if not lo <= target <= hi:
        return None
    return target


def panel_ready():
    try:
        fb = Path('/sys/class/graphics/fb0')
        return (PANEL.is_file() and (fb/'virtual_size').read_text().strip() == '480,320'
                and (fb/'stride').read_text().strip() == '1920'
                and (fb/'bits_per_pixel').read_text().strip() == '32'
                and Path('/sys/class/input/event0/device/name').read_text().strip() == 'tlsc6x_touch'
                and os.access('/dev/input/event0', os.R_OK)
                and os.access('/dev/fb0', os.R_OK | os.W_OK)
                and os.access('/home/lava/resource/font/HarmonyOS_Sans_SC_Regular.ttf', os.R_OK))
    except OSError:
        return False


class FlatHeight:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.channel = self.worker = self.job = self.height = None
        self.phase = 'idle'
        self.available = False
        self.timer = self.reactor.register_timer(self._poll)
        self.fault_timer = self.reactor.register_timer(self._fault_poll)
        self.fault_ack = self.fault_previous = self.fault_reason = self.fault_file = None
        for action in ('clear', 'adjust', 'lift', 'restore', 'remove', 'done', 'jog'):
            self.gcode.register_command('MKP_FLAT_' + action.upper(), getattr(self, action))
        self.printer.register_event_handler('klippy:ready', self._ready)
        for event in ('virtual_sdcard:reset_file', 'pause_resume:cancel',
                      'klippy:shutdown', 'klippy:disconnect'):
            self.printer.register_event_handler(event, self._reset)

    def _ready(self):
        self.sd = self.printer.lookup_object('virtual_sdcard')
        self.pause = self.printer.lookup_object('pause_resume')
        self.tool = self.printer.lookup_object('toolhead')
        self.move = self.printer.lookup_object('gcode_move')
        self.guard = self.printer.lookup_object('mkp_ink_guard')
        self.print_stats = self.printer.lookup_object('print_stats')
        self.available = panel_ready()
        # Installed after the ink guard. Only the touchscreen can release these pauses.
        for name in ('RESUME', 'RESUME_BASE', 'M24', 'SDCARD_PRINT_PL_RESTORE',
                     'G28', 'CANCEL_PRINT', 'CANCEL_PRINT_BASE', 'SDCARD_RESET_FILE',
                     'SDCARD_PRINT_FILE', 'SDCARD_PRINT_FILE_WITH_PARAMETERS'):
            original = self.gcode.register_command(name, None)
            if original is not None:
                def gate(cmd, run=original, entry=name):
                    if self.phase != 'idle':
                        if entry in ('CANCEL_PRINT', 'CANCEL_PRINT_BASE', 'SDCARD_RESET_FILE'):
                            self._reset()
                        elif (self.phase in GATES or entry == 'SDCARD_PRINT_PL_RESTORE'
                              or entry.startswith('SDCARD_PRINT_FILE')):
                            raise cmd.error('Use the printer touchscreen or cancel the flat job.',
                                            action='pause', level=2, proactive_report=0)
                    return run(cmd)
                self.gcode.register_command(name, gate)

    def get_status(self, eventtime):
        return {'version': 1, 'available': self.available, 'phase': self.phase,
                'height': self.height}

    def _close(self):
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        if self.worker is not None:
            self.worker.poll()
            self.worker = None

    def _reset(self, *args):
        self._close()
        self.reactor.update_timer(self.timer, self.reactor.NEVER)
        self.reactor.update_timer(self.fault_timer, self.reactor.NEVER)
        self.job = self.height = self.last_xyz = self.origin = self.base = None
        self.fault_ack = self.fault_previous = self.fault_reason = self.fault_file = None
        self.phase = 'idle'

    def _expect(self, cmd, phase):
        if (self.phase != phase or not self.sd.is_cmd_from_sd() or
                self.sd.current_file is None or self.sd.current_file is not self.job):
            raise cmd.error('Flat job sequence changed; cancel and restart.')

    def _xyz(self):
        now = self.reactor.monotonic()
        tool = self.tool.get_status(now)
        state = self.move.get_status(now)
        xyz = tuple(state['gcode_position'][:3])
        manual = self.phase in ('move', 'homing')
        guarded = (self.guard._matches('docked') if manual else
                   self.guard._mkp_active and self.guard._matches('possibly_mounted'))
        if (not set('xyz').issubset(tool['homed_axes']) or not state['absolute_coordinates']
                or not all(map(math.isfinite, xyz)) or not guarded):
            raise self.printer.command_error('Flat printing requires homed axes and attached inkjet')
        return xyz

    def _move(self, **axes):
        xyz = self._xyz()
        status = self.tool.get_status(self.reactor.monotonic())
        for key, value in axes.items():
            i = 'XYZ'.index(key)
            machine = status['position'][i] + value - xyz[i]
            if not status['axis_minimum'][i] <= machine <= status['axis_maximum'][i]:
                raise self.printer.command_error('Flat job outside machine travel')
        params = ' '.join('%s%.3f' % pair for pair in axes.items())
        speed = 300 if 'Z' in axes and axes['Z'] < xyz[2] else (900 if 'Z' in axes else 1800)
        self.gcode.run_script_from_command('G1 %s F%d' % (params, speed))
        self.tool.wait_moves()
        actual = self._xyz()
        if any(abs(actual['XYZ'.index(key)]-value) > .002 for key, value in axes.items()):
            raise self.printer.command_error('Flat move was not completed')
        return actual

    def _wait(self, phase):
        self.tool.wait_moves()
        self.phase = phase
        self.gcode.run_script_from_command('PAUSE_BASE')
        self.reactor.update_timer(self.timer, self.reactor.monotonic()+.10)

    def clear(self, cmd):
        if (self.phase != 'idle' or not self.sd.is_cmd_from_sd() or not self.available
                or not self.sd.current_file or not self.guard._matches('docked')):
            raise cmd.error('Flat touchscreen unavailable or inkjet not docked')
        self.job = self.sd.current_file
        self._wait('clear')

    def adjust(self, cmd):
        self._expect(cmd, 'pickup')
        self.tool.wait_moves()
        self.bounds = tuple((max(cmd.get_float(k+'MIN'), low), min(cmd.get_float(k+'MAX'), high))
                            for k, (low, high) in zip('XY', LIMITS)) + LIMITS[2:]
        self.origin = (cmd.get_float('X'), cmd.get_float('Y'))
        self.base = self._xyz()[2]
        if (not all(lo <= pos <= hi for pos, (lo, hi) in zip(self.origin, self.bounds))
                or not LIMITS[2][0] <= self.base <= LIMITS[2][1]):
            raise cmd.error('Invalid inkjet pickup or print position')
        self._move(Z=CLEARANCE)
        self._move(X=self.origin[0], Y=self.origin[1])
        self._move(Z=LIMITS[2][1])
        self._wait('adjust')

    def lift(self, cmd):
        self._expect(cmd, 'printing')
        self._move(Z=CLEARANCE)
        self.phase = 'drying'

    def _position(self):
        if self._xyz()[2] < CLEARANCE:
            self._move(Z=CLEARANCE)
        self._move(X=self.origin[0], Y=self.origin[1])
        self._move(Z=self.height)
        self.phase = 'printing'

    def restore(self, cmd):
        self._expect(cmd, 'drying')
        self._position()

    def remove(self, cmd):
        self._expect(cmd, 'printing')
        # Park the bed where PRINT_END normally leaves it, so the object is
        # accessible. The return macro runs only after the user confirms.
        self._move(Z=END_Z)
        self._wait('remove')

    def done(self, cmd):
        self._expect(cmd, 'returning')
        if not self.guard._matches('docked'):
            raise cmd.error('Inkjet not docked')
        self._reset()

    def _manual_idle(self):
        state = self.guard._mkp_machine.get_status()
        return (self.sd.current_file is None and not self.sd.is_active()
                and not self.sd.pl_env_valid and not self.pause.is_paused
                and self.printer.get_state_message()[1] == 'ready'
                and str(state['main_state']) == str(state['action_code']) == 'IDLE'
                and self.guard._state() in ('standby', 'cancelled', 'complete')
                and self.guard._matches('docked'))

    def jog(self, cmd):
        """Local, empty-bed positioning only. No SD job or print-resume path."""
        if (self.phase != 'idle' or not self.available or self.sd.is_cmd_from_sd()
                or not self._manual_idle()):
            raise cmd.error('Manual positioning requires an idle printer and docked head')
        self.phase = 'home'
        self.bounds = LIMITS
        self.deadline = self.reactor.monotonic() + 180
        self.reactor.update_timer(self.timer, self.reactor.NOW)

    def _home(self):
        self._close()
        if not self._manual_idle():
            raise ValueError('Printer is no longer idle')
        self.phase = 'homing'
        self.gcode.run_script_from_command('G90\nG28\nM400\nG90')
        if not self._manual_idle():
            raise ValueError('Homing did not complete')
        if self._xyz()[2] < 100:
            self._move(Z=100)
        self._move(X=135, Y=155)
        if abs(self._xyz()[2]-100) > .002:
            self._move(Z=100)
        self.phase = 'move'
        self.deadline = self.reactor.monotonic() + 180

    def _open(self):
        xyz = self._xyz() if self.phase not in ('clear', 'home', 'fault') else (0, 0, 0)
        self.channel, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
        with child:
            self.worker = subprocess.Popen(
                [sys.executable, '-B', str(PANEL), str(child.fileno())],
                pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL)
        self.channel.setblocking(False)
        self.channel.send(json.dumps((self.phase, xyz)).encode())
        self.last_xyz = xyz
        self.position = self.sd.file_position

    def _accept(self):
        self._close()
        if self.phase == 'clear':
            if not self.guard._matches('docked'):
                raise ValueError('Inkjet status changed')
            self.phase = 'pickup'
        elif self.phase == 'adjust':
            self.height = self._xyz()[2]
            if not LIMITS[2][0] <= self.height <= LIMITS[2][1]:
                raise ValueError('Invalid height')
            if self._xyz()[:2] == self.origin:
                self.phase = 'printing'
            else:
                self._position()
        elif self.phase == 'remove':
            # Do not raise the bed again here. The G-code return macro itself
            # owns the dock approach; it must run only after the bed is clear.
            self.phase = 'returning'
        else:
            raise ValueError('Invalid flat job state')
        # PAUSE_BASE did not park. MOVE=0 avoids replaying the pre-adjustment Z.
        cmd = self.gcode.create_gcode_command('RESUME_BASE', 'RESUME_BASE MOVE=0', {'MOVE': '0'})
        self.pause.cmd_RESUME_BASE(cmd)

    def raise_fault(self, reason='connection'):
        """Keep the SD job and its position frozen while the user checks hardware.

        Called from a synchronous mbrush shell command. The separate fault timer
        avoids taking the G-code mutex that the calling command already holds.
        """
        if self.phase == 'fault':
            return self.fault_file is not None
        active_file = self.job or getattr(getattr(self, 'sd', None), 'current_file', None)
        if not self.available or active_file is None:
            return False
        self._close()
        self.fault_previous = self.phase
        self.fault_reason = reason
        self.fault_file = active_file
        self.fault_ack = None
        self.phase = 'fault'
        self.reactor.update_timer(self.fault_timer, self.reactor.NOW)
        return True

    def take_fault_ack(self):
        ack = self.fault_ack
        self.fault_ack = None
        return ack

    def _fault_poll(self, eventtime):
        try:
            if (self.phase != 'fault' or self.fault_file is None
                    or self.sd.current_file is not self.fault_file):
                self._close()
                self.fault_file = None
                return self.reactor.NEVER
            if self.channel is None:
                self._open()
            try:
                packet = self.channel.recv(256)
            except BlockingIOError:
                return self.reactor.monotonic() + .025
            sent, key, amount = json.loads(packet)
            if key == 'ok':
                self.fault_ack = 'retry'
                self._close()
                self.reactor.update_timer(self.fault_timer, self.reactor.NEVER)
                self.phase = self.fault_previous or 'idle'
                self.fault_previous = None
                self.fault_file = None
                return self.reactor.NEVER
            return self.reactor.monotonic() + .025
        except Exception:
            logging.exception('MKP inkjet fault dialog interrupted')
            self._close()
            self.reactor.update_timer(self.fault_timer, self.reactor.NEVER)
            self.fault_file = None
            self.fault_ack = 'abort'
            return self.reactor.NEVER

    def _poll(self, eventtime):
        manual = self.phase in ('home', 'move')
        try:
            if not manual and self.phase not in ('clear', 'adjust', 'remove'):
                return self.reactor.NEVER
            with self.gcode.get_mutex():
                if manual:
                    if (self.phase not in ('home', 'move') or not self._manual_idle()
                            or self.reactor.monotonic() >= self.deadline):
                        self._reset()
                        return self.reactor.NEVER
                elif self.job is None or self.sd.current_file is not self.job:
                    self._reset()
                    return self.reactor.NEVER
                elif not (self.pause.sd_paused and self.pause.is_paused and not self.sd.is_active()
                        and self.print_stats.get_status(eventtime)['state'] == 'paused'
                        and self.printer.get_state_message()[1] == 'ready'):
                    raise ValueError('Flat pause lost')
                if self.channel is None:
                    self._open()
                if self.sd.file_position != self.position:
                    raise ValueError('Flat job position changed')
                try:
                    packet = self.channel.recv(256)
                except BlockingIOError:
                    return self.reactor.monotonic()+.025
                # Timestamp at receipt, before any work. No Moonraker round trips
                # between checking a touch and issuing its one bounded move.
                received = time.monotonic()
                sent, key, amount = json.loads(packet)
                if key == 'cancel' or (self.phase == 'move' and key == 'ok'):
                    self._reset()
                    if not manual:
                        self.gcode.run_script_from_command('CANCEL_PRINT')
                    return self.reactor.NEVER
                if self.phase not in ('clear', 'home') and self.last_xyz != self._xyz():
                    raise ValueError('External motion during flat adjustment')
                limit = False
                if 0 <= received - sent < .18 and time.monotonic() - sent < .20:
                    if manual:
                        self.deadline = self.reactor.monotonic() + 180
                    if key == 'ok':
                        if self.phase == 'home':
                            self._home()
                            return self.reactor.monotonic()+.05
                        self._accept()
                        return self.reactor.NEVER
                    if self.phase not in ('adjust', 'move'):
                        raise ValueError('Unexpected input')
                    target = jog_target(self.last_xyz, self.bounds, key, amount)
                    if target is None:
                        limit = True
                    else:
                        self.last_xyz = self._move(**{key[0]: target})
                        logging.info('MKP flat jog %s %.3f: XYZ %s', key, amount, self.last_xyz)
                else:
                    limit = 'retry'
                    logging.warning('MKP flat: expired input discarded (%.0f ms)', (received-sent)*1000)
                self.channel.send(json.dumps((self.last_xyz, limit)).encode())
            return self.reactor.monotonic()+.025
        except Exception:
            if manual:
                logging.exception('MKP manual positioning stopped')
                self._reset()
                return self.reactor.NEVER
            logging.exception('MKP flat screen interrupted, keeping file paused')
            self._close()
            self.phase = 'fault'
            self.height = None
            self.gcode.respond_info('Flat adjustment stopped. Cancel this job and inspect the bed.')
            return self.reactor.NEVER


def load_config(config):
    return FlatHeight(config)
