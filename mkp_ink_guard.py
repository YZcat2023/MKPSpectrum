# Klipper extra: [mkp_ink_guard] with an absolute state_file on persistent storage.
import json
import os
import tempfile


class InkGuard:
    def __init__(self, config):
        self.printer = config.get_printer()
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
        for name in ('SDCARD_PRINT_FILE', 'M24', 'RESUME', 'G28'):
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
        message = '已阻止操作：无法确认喷墨头已归还。请检查滑车和停靠位，确认喷墨头已停靠后再解除锁定。'
        self.gcode.respond_raw("// action:prompt_begin 喷墨头安全检查")
        self.gcode.respond_raw("// action:prompt_text " + message)
        self.gcode.respond_raw("// action:prompt_show")
        raise cmd.error(message)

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
        stats = self.printer.lookup_object('print_stats')
        status = stats.get_status(self.printer.get_reactor().monotonic())
        if status['state'] not in ('standby', 'cancelled', 'complete', 'error') or cmd.get('INSPECTED', '') != 'YES':
            raise cmd.error('Stop print and physically verify inkjet dock first')
        self.active = False
        self.save(cmd, 'docked')


def load_config(config):
    return InkGuard(config)
