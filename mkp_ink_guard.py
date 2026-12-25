# Klipper extra: [mkp_ink_guard] with an absolute state_file on persistent storage.
import json
import os
import tempfile


class InkGuard:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.pending = None
        self.path = config.get('state_file')
        if not os.path.isabs(self.path):
            raise config.error('state_file must be absolute')
        self.active = False
        self.gcode = self.printer.lookup_object('gcode')
        for name in ('CHECK', 'BEGIN', 'END', 'CONFIRM_DOCKED'):
            self.gcode.register_command('MKP_INK_' + name, getattr(self, name))
        self.printer.register_event_handler('klippy:ready', self.install)

    def install(self):
        # Reject SD start and resume before dispatch to the original handler.
        for name in ('SDCARD_PRINT_FILE', 'M24', 'RESUME', 'G28',
                     'SENSORLESS_HOME_X', 'SENSORLESS_HOME_Y', 'SENSORLESS_HOME_Z',
                     '_HOMING_PRECISE_COREXY_ADVANCED', 'HOMING_PRECISE_COREXY_ADVANCED',
                     'HOMING_PRECISE_COREXY'):
            original = self.gcode.register_command(name, None)
            if original is not None:
                def guarded(cmd, run=original):
                    self.CHECK(cmd)
                    return run(cmd)
                self.gcode.register_command(name, guarded)
        for name in ('CANCEL_PRINT', 'SDCARD_RESET_FILE'):
            original = self.gcode.register_command(name, None)
            if original is not None:
                def cancel(cmd, run=original):
                    self.active = False
                    return run(cmd)
                self.gcode.register_command(name, cancel)

    def require(self, cmd, state):
        try:
            with open(self.path, 'rb') as stream:
                if stream.read(128) == self.encode(state):
                    return
        except OSError:
            pass
        stats = self.printer.lookup_object('print_stats')
        status = stats.get_status(self.printer.get_reactor().monotonic())
        idle = status['state'] in ('standby', 'cancelled', 'complete', 'error')
        self.pending = None
        message = '已阻止操作：请检查滑车，确认喷墨头已放回停靠位。'
        if idle:
            try:
                self.gcode.run_script_from_command('M84')
            except Exception as exc:
                raise cmd.error(message + ' 电机关闭失败：' + str(exc))
            self.pending = os.urandom(12).hex()
            message += '已执行 M84。确认停靠后点击“好的”复位安全记录，随后请重新归零。'
        else:
            message += '请先停止任务，再重新检查。'
        self.gcode.respond_raw("// action:prompt_begin MKPSpectrum 喷墨头安全警告")
        self.gcode.respond_raw("// action:prompt_text " + message)
        if self.pending:
            self.gcode.respond_raw("// action:prompt_button 好的|MKP_INK_CONFIRM_DOCKED INSPECTED=YES CHECK_ID=" + self.pending + "|warning")
        self.gcode.respond_raw("// action:prompt_show")
        # U1 GUI: exception_zh-CN.json maps 0522-0000-0098 to the ink dock warning.
        raise cmd.error(message, id=522, index=0, code=98)

    @staticmethod
    def encode(state):
        return json.dumps({'version': 1, 'state': state}, sort_keys=True).encode()

    def save(self, cmd, state):
        folder = os.path.dirname(self.path)
        try:
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
                stream.write(self.encode(state))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stream.name, self.path)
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
        self.pending = None
        self.save(cmd, 'possibly_mounted')
        self.active = True

    def END(self, cmd):
        self.printer.lookup_object('toolhead').wait_moves()
        if not self.active:
            raise cmd.error('No uninterrupted inkjet sequence')
        self.require(cmd, 'possibly_mounted')
        self.active = False
        self.save(cmd, 'docked')

    def CONFIRM_DOCKED(self, cmd):
        if not self.pending or cmd.get('CHECK_ID', '') != self.pending:
            raise cmd.error('Expired inspection prompt')
        stats = self.printer.lookup_object('print_stats')
        status = stats.get_status(self.printer.get_reactor().monotonic())
        if status['state'] not in ('standby', 'cancelled', 'complete', 'error') or cmd.get('INSPECTED', '') != 'YES':
            raise cmd.error('Stop print and physically verify inkjet dock first')
        self.active = False
        self.save(cmd, 'docked')
        self.pending = None
        self.gcode.respond_raw("// action:prompt_end")


def load_config(config):
    return InkGuard(config)
