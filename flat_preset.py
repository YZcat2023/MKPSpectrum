"""Preflight the Orca snapshot before flat printing writes files or contacts a printer."""

import math
import re


def without_extrusion(text):
    # Check the command, not comments such as "; E1". Planar jobs have no extruder.
    return '\n'.join(
        line for line in text.splitlines()
        if not re.match(r'^\s*G0?[01](?=\s|[XYZEF]).*?E\s*[+-]?(?:\d|\.\d)',
                        line.partition(';')[0], re.I)
    )


def _dock_action(text, label, z, omit_fan=False):
    from GCodeGenerator import _expand_macro

    if not isinstance(text, str) or not text.strip():
        raise ValueError(f'Orca 打印机预设缺少喷墨头{label}宏，请先配置。')
    expanded = without_extrusion(_expand_macro(text, z))
    if omit_fan:
        expanded = '\n'.join(line for line in expanded.splitlines()
                             if not re.match(r'^\s*M106\s+P2(?:\s|$)', line, re.I))
    commands = [re.split(r'[;#]', line, 1)[0].strip() for line in expanded.splitlines()]
    commands = [cmd for cmd in commands if cmd and not cmd.startswith('(')]
    if not commands or any(cmd.split()[0].upper() in ('GRAB_INKJET_HEAD', 'RELEASE_INKJET_HEAD')
                           for cmd in commands):
        raise ValueError(f'喷墨头{label}宏为空或仍是占位命令，请在 Orca 打印机预设中填写实际动作。')
    return expanded


def prepare_planar_macros(inkjet, z=0.0, plastic=False):
    """Require both halves of a live preset. Legitimate zero offsets are allowed."""
    if not isinstance(inkjet, dict):
        raise ValueError('未收到 Orca 喷墨预设，请重新打开平面喷墨页。')
    if not isinstance(z, (int, float)) or not math.isfinite(z):
        raise ValueError('无效的平面喷墨高度。')
    z = z if z > 0.001 else 0.0
    grab = _dock_action(inkjet.get('grab_macro'), '取头', z)
    release = _dock_action(inkjet.get('release_macro'), '放回', z, omit_fan=plastic)
    for key in ('machine_name', 'process_name'):
        if not isinstance(inkjet.get(key), str) or not inkjet[key].strip():
            raise ValueError('未确认 Orca 当前打印机和工艺预设，请重新打开平面喷墨页。')
    for values, fields in (
        (inkjet, ('density', 'speed', 'repeat_count', 'dry_time', 'contrast', 'shear_mm')),
        (inkjet.get('offset'), ('x', 'y')),
        (inkjet.get('cmy'), ('c', 'm', 'y', 'saturation', 'brightness')),
    ):
        for key in fields:
            value = values.get(key) if isinstance(values, dict) else None
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f'Orca 喷墨预设缺少有效参数：{key}')
    if (inkjet['density'] <= 0 or inkjet['speed'] <= 0 or
            inkjet['repeat_count'] < 1 or int(inkjet['repeat_count']) != inkjet['repeat_count'] or
            inkjet['dry_time'] < 0):
        raise ValueError('Orca 喷墨浓度、速度、重复次数或干燥时间无效。')
    return grab, release
