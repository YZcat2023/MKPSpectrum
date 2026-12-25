# Snapmaker U1 Klipper extra. Keep the SD job selected pending inspection.
import json
import logging
import os
import re
import stat
import tempfile


STOP_FIRST = '已拦截操作。请先停止任务，确认电机已释放后再检查喷墨头。请勿强行移动打印头。'
AFTER_RELEASE = '已拦截操作。请确保打印头位于左下角，喷墨头已归位。确认后点击“好的”。'
START_RELEASE = '打印已暂停。请确保打印头位于左下角，喷墨头已归位。双手离开运动区域后，点击“好的”继续打印。'
SCREEN_TEXT = {
    'zh-CN': {
        97: ('请检查打印头和喷墨头是否归位', START_RELEASE),
        98: ('请先停止任务，请勿移动打印头', STOP_FIRST),
        99: ('请检查打印头和喷墨头是否归位', AFTER_RELEASE),
    },
    'en-GB': {
        97: ('Check the print head and inkjet head',
             'Print paused. Make sure the print head is in the lower-left corner '
             'and the inkjet head is docked. Keep your hands clear and tap OK to resume printing.'),
        98: ('Stop the job before moving the print head',
             'Wait until the motors are released before checking the inkjet head. '
             'Do not force the print head.'),
        99: ('Check the print head and inkjet head',
             'Make sure the print head is in the lower-left corner and the inkjet head is docked. '
             'Then tap OK.'),
    },
}
GUI_LOG = '/home/lava/printer_data/logs/gui.log'
# The factory GUI logs the button callback separately from window destruction.
# Only consume new callbacks for the inspection dialog, never UI Ready: 0.
CLICK = re.compile(
    rb'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \(:\s*\d+\) '
    rb'<Controller Exception> \{on_exception_dialog_ok_cancel\} '
    rb'exception dialog clicked:(\d+), exception id:522, index:0, code:(97|99)\r?')
SHOWN = re.compile(
    rb'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} \(:\s*\d+\) '
    rb'<Controller Exception> \{show_exception_dialog\} success: 1 (.*)')
START_DIALOGS = tuple(('title：%s detail：%s' % texts[97]).encode()
                      for texts in SCREEN_TEXT.values())
IDLE = ('standby', 'cancelled', 'complete', 'error')
START = ('SDCARD_PRINT_FILE', 'SDCARD_PRINT_FILE_WITH_PARAMETERS')
RESUME = ('RESUME', 'RESUME_BASE', 'M24')


class InkGuard:
    def __init__(self, config):
        self._mkp_printer = config.get_printer()
        self._mkp_reactor = self._mkp_printer.get_reactor()
        self._mkp_path = config.get('state_file')
        if not os.path.isabs(self._mkp_path):
            raise config.error('state_file must be absolute')
        self._mkp_active = False
        self._mkp_pending = self._mkp_cursor = self._mkp_held_file = None
        self._mkp_resume_shown = False
        self._mkp_waiting_pause = False
        self._mkp_need_home = False
        self._mkp_gcode = self._mkp_printer.lookup_object('gcode')
        self._mkp_timer = self._mkp_reactor.register_timer(self._poll)
        for name in ('CHECK', 'BEGIN', 'END', 'CONFIRM_DOCKED'):
            self._mkp_gcode.register_command('MKP_INK_' + name, getattr(self, name))
        self._mkp_printer.register_event_handler('klippy:ready', self.install)
        self._mkp_printer.register_event_handler('virtual_sdcard:reset_file', self._reset)

    def install(self):
        self._mkp_sd = self._mkp_printer.lookup_object('virtual_sdcard')
        self._mkp_pause = self._mkp_printer.lookup_object('pause_resume')
        # Klipper treats every attribute named stats as a periodic callback.
        self._mkp_print_stats = self._mkp_printer.lookup_object('print_stats')
        self._mkp_machine = self._mkp_printer.lookup_object('machine_state_manager')
        self._mkp_tool = self._mkp_printer.lookup_object('toolhead')
        self._mkp_motors = self._mkp_printer.lookup_object('stepper_enable')
        self._mkp_exceptions = self._mkp_printer.lookup_object('exception_manager')
        for name in START + RESUME + (
                'SDCARD_PRINT_PL_RESTORE', 'G28', 'SENSORLESS_HOME_X',
                'SENSORLESS_HOME_Y', 'SENSORLESS_HOME_Z',
                '_HOMING_PRECISE_COREXY_ADVANCED', 'HOMING_PRECISE_COREXY_ADVANCED',
                'HOMING_PRECISE_COREXY', 'CANCEL_PRINT', 'SDCARD_RESET_FILE'):
            original = self._mkp_gcode.register_command(name, None)
            if original is not None:
                def guarded(cmd, run=original, entry=name):
                    return self._dispatch(entry, run, cmd)
                self._mkp_gcode.register_command(name, guarded)

    def _reset(self, *args):
        self._mkp_pending = self._mkp_cursor = self._mkp_held_file = None
        self._mkp_resume_shown = False
        self._mkp_active = self._mkp_waiting_pause = self._mkp_need_home = False
        self._mkp_reactor.update_timer(self._mkp_timer, self._mkp_reactor.NEVER)

    def _state(self):
        return self._mkp_print_stats.get_status(self._mkp_reactor.monotonic())['state']

    def _matches(self, state):
        try:
            with open(self._mkp_path, 'rb') as stream:
                return stream.read(128) == self.encode(state)
        except OSError:
            return False

    def _dispatch(self, entry, run, cmd):
        if entry in ('CANCEL_PRINT', 'SDCARD_RESET_FILE'):
            self._reset()
            return run(cmd)
        if entry in START:
            if self._state() == 'paused' or self._mkp_sd.is_active():
                # A second Start must not let _reset_file discard a paused job.
                raise cmd.error('请继续当前任务或先取消它。', action='pause',
                                level=2, proactive_report=0)
            if not self._matches('docked'):
                return self._hold_start(run, cmd)
        if (entry == 'M24' and self._state() in IDLE
                and self._mkp_sd.current_file is not None and self._mkp_sd.file_position == 0
                and not self._mkp_sd.is_active() and not self._matches('docked')):
            return self._hold_start(run, cmd)
        self.CHECK(cmd)
        if entry in RESUME:
            if self._mkp_held_file is not None:
                return self._resume_start(cmd)
            if self._mkp_need_home:
                axes = self._mkp_tool.get_status(self._mkp_reactor.monotonic())['homed_axes']
                if not set('xyz').issubset(axes):
                    raise cmd.error('电机已释放。请先安全归零，再继续任务。',
                                    action='pause', level=2, proactive_report=0)
                self._mkp_need_home = False
        return run(cmd)

    def _check_start(self, cmd):
        machine = self._mkp_machine.get_status()
        if (self._mkp_held_file is None
                or self._mkp_sd.current_file is not self._mkp_held_file
                or self._mkp_sd.file_position != 0 or self._mkp_sd.is_active()
                or self._state() != 'paused' or not self._mkp_pause.sd_paused
                or not self._mkp_pause.is_paused or self._mkp_need_home
                or self._mkp_printer.get_state_message()[1] != 'ready'
                or str(machine['main_state']) != 'PRINTING'
                or str(machine['action_code']) != 'IDLE'):
            raise cmd.error('暂停任务或设备状态已改变，请重新检查。', action='pause',
                            level=2, proactive_report=0)

    def _resume_start(self, cmd):
        # Nothing has printed yet. Do not run INNER_RESUME's home, pickup or purge.
        self._check_start(cmd)
        self.CHECK(cmd)
        base = self._mkp_gcode.create_gcode_command(
            'RESUME_BASE', 'RESUME_BASE MOVE=0', {'MOVE': '0'})
        self._mkp_pause.cmd_RESUME_BASE(base)
        self._mkp_held_file = None

    def _hold_start(self, run, cmd):
        # U1 starts by queuing virtual_sdcard.work_handler on the same reactor.
        # Set the stop flag synchronously BEFORE yielding to that worker. It
        # publishes printing -> paused without reading a single G-code line.
        if self._mkp_pause.is_paused or self._mkp_pause.pause_command_sent or self._mkp_sd.is_cmd_from_sd():
            self.CHECK(cmd)
            return
        run(cmd)
        self._mkp_sd.must_pause_work = True
        self._mkp_held_file = self._mkp_sd.current_file
        self._mkp_gcode.run_script_from_command('PAUSE_BASE')
        if (self._mkp_held_file is None or self._mkp_sd.is_active() or self._mkp_sd.file_position
                or not self._mkp_pause.sd_paused or self._state() != 'paused'):
            raise cmd.error('任务已被拦截，未能确认暂停位置。', action='pause',
                            id=522, index=0, code=98, level=2)
        self._alert()

    def require(self, cmd, state):
        if self._matches(state):
            return
        if self._mkp_sd.is_active() or self._state() == 'printing':
            # U1's SD worker catches action=pause, executes PAUSE ON_ERROR=1
            # and retains the current line. Never let this enter CANCEL_PRINT.
            self._mkp_waiting_pause = True
            self._mkp_reactor.update_timer(self._mkp_timer, self._mkp_reactor.NOW)
            if not self._mkp_sd.is_cmd_from_sd():
                self._mkp_gcode.run_script_from_command('PAUSE ON_ERROR=1')
        else:
            self._alert()
        raise cmd.error(AFTER_RELEASE if self._mkp_pending else STOP_FIRST, action='pause',
                        id=522, index=0, code=99 if self._mkp_pending else 98,
                        level=2, proactive_report=0)

    def _stopped(self):
        return (not self._mkp_sd.is_active() and self._state() in IDLE + ('paused',))

    def _released(self):
        motors = self._mkp_motors.get_status(self._mkp_reactor.monotonic())['steppers']
        return (all(motors.get(axis) is False for axis in ('stepper_x', 'stepper_y', 'stepper_z'))
                and all(enabled is False for enabled in motors.values()))

    @staticmethod
    def _log_position():
        info = os.stat(GUI_LOG, follow_symlinks=False)
        # The U1 creates the log as root and assigns it to lava at boot.
        import pwd
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
                or info.st_uid not in (0, pwd.getpwnam('lava').pw_uid)):
            raise OSError('Unexpected U1 GUI log ownership or mode')
        return info.st_dev, info.st_ino, info.st_size

    def _screen_clicked(self):
        dev, ino, pos = self._mkp_cursor
        newdev, newino, end = self._log_position()
        if (newdev, newino) != (dev, ino) or end < pos:
            # Do not replay old lines after rotation/truncation.
            self._mkp_resume_shown = False
            self._mkp_cursor = newdev, newino, end
            return False
        if end == pos:
            return False
        with open(GUI_LOG, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino) != (dev, ino):
                return False
            stream.seek(pos)
            chunk = stream.read(min(end - pos, 65536))
        size = chunk.rfind(b'\n') + 1
        if not size and len(chunk) == 65536:
            self._mkp_cursor = dev, ino, pos + len(chunk)
            return False
        self._mkp_cursor = dev, ino, pos + size
        for line in chunk[:size].split(b'\n'):
            shown = SHOWN.fullmatch(line)
            if shown:
                self._mkp_resume_shown = shown[1].rstrip(b'\r') in START_DIALOGS
                continue
            click = CLICK.fullmatch(line)
            if not click:
                continue
            if self._mkp_held_file is None:
                if click[2] == b'99':
                    return True
            elif self._mkp_resume_shown and click.groups() == (b'0', b'97'):
                return True
        return False

    def _poll(self, eventtime):
        if not self._mkp_waiting_pause and not self._mkp_pending:
            return self._mkp_reactor.NEVER
        if self._mkp_gcode.get_mutex().test():
            return eventtime + 0.2
        try:
            with self._mkp_gcode.get_mutex():
                if self._mkp_waiting_pause and self._stopped():
                    self._mkp_waiting_pause = False
                    self._alert()
                if self._mkp_pending and self._mkp_cursor and self._screen_clicked():
                    self._confirm(self._mkp_gcode, touchscreen=True)
                    logging.info('MKP ink guard: inspection confirmed on U1 touchscreen')
        except Exception:
            logging.exception('MKP inspection not confirmed; keeping interlock')
            self._mkp_cursor = None
        if self._mkp_waiting_pause or (self._mkp_pending and self._mkp_cursor):
            return self._mkp_reactor.monotonic() + 0.25
        return self._mkp_reactor.NEVER

    def _alert(self):
        message = STOP_FIRST
        if self._stopped():
            try:
                self._mkp_tool.wait_moves()
                if self._state() == 'paused' and self._mkp_held_file is None:
                    self._mkp_need_home = True
                self._mkp_gcode.run_script_from_command('M84')
                self._mkp_tool.wait_moves()
                if self._stopped() and self._released():
                    if self._mkp_pending is None:
                        self._mkp_pending = os.urandom(12).hex()
                        self._mkp_resume_shown = False
                    message = AFTER_RELEASE
                    if self._mkp_cursor is None:
                        try:
                            self._mkp_cursor = self._log_position()
                            self._mkp_reactor.update_timer(self._mkp_timer, self._mkp_reactor.NOW)
                        except OSError:
                            logging.exception('U1 inspection button log not available')
            except Exception:
                logging.exception('Unable to release motors for ink inspection')
        if message != AFTER_RELEASE:
            self._mkp_pending = self._mkp_cursor = None
        self._mkp_gcode.respond_raw('// action:prompt_begin MKPSpectrum 喷墨头安全警告')
        self._mkp_gcode.respond_raw('// action:prompt_text ' + message)
        if self._mkp_pending:
            self._mkp_gcode.respond_raw('// action:prompt_button 好的|MKP_INK_CONFIRM_DOCKED INSPECTED=YES CHECK_ID=' + self._mkp_pending + '|warning')
        self._mkp_gcode.respond_raw('// action:prompt_show')
        # A UI notification is independent of the SD worker's error action.
        code = 99 if self._mkp_pending else 98
        if self._mkp_pending and self._mkp_held_file is not None:
            code, message = 97, START_RELEASE
        self._mkp_exceptions.raise_exception_async(
            522, 0, code, message, oneshot=1, level=3, action='none')

    @staticmethod
    def encode(state):
        return json.dumps({'version': 1, 'state': state}, sort_keys=True).encode()

    def save(self, cmd, state):
        folder = os.path.dirname(self._mkp_path)
        try:
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
                stream.write(self.encode(state))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stream.name, self._mkp_path)
            if os.name == 'posix':
                fd = os.open(folder, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except OSError as exc:
            raise cmd.error('Inkjet state write failed: %s' % exc)
        self.require(cmd, state)

    def CHECK(self, cmd):
        self.require(cmd, 'docked')

    def BEGIN(self, cmd):
        self.CHECK(cmd)
        self._mkp_pending = self._mkp_cursor = None
        self.save(cmd, 'possibly_mounted')
        self._mkp_active = True

    def END(self, cmd):
        self._mkp_printer.lookup_object('toolhead').wait_moves()
        if not self._mkp_active:
            raise cmd.error('No uninterrupted inkjet sequence')
        self.require(cmd, 'possibly_mounted')
        self._mkp_active = False
        self.save(cmd, 'docked')

    def CONFIRM_DOCKED(self, cmd):
        if (not self._mkp_pending or cmd.get('CHECK_ID', '') != self._mkp_pending
                or cmd.get('INSPECTED', '') != 'YES'):
            raise cmd.error('Expired inspection prompt', action='pause',
                            level=2, proactive_report=0)
        self._confirm(cmd)

    def _confirm(self, cmd, touchscreen=False):
        if not self._mkp_pending or not self._stopped() or not self._released():
            raise cmd.error('请等待暂停并释放电机。', action='pause',
                            level=2, proactive_report=0)
        resume = touchscreen and self._mkp_held_file is not None
        if resume:
            self._check_start(cmd)
        self._mkp_active = False
        self.save(cmd, 'docked')
        self._mkp_pending = self._mkp_cursor = None
        self._mkp_resume_shown = False
        self._mkp_gcode.respond_raw('// action:prompt_end')
        if resume:
            self._resume_start(cmd)
            logging.info('MKP ink guard: resuming inspected job at byte zero')


def load_config(config):
    return InkGuard(config)
