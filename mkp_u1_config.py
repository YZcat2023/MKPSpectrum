"""Apply to a freshly backed-up U1 printer.cfg, preserving calibration bytes."""


def restore_factory_homing(config):
    body, marker, tail = config.partition(b"#*# <---------------------- SAVE_CONFIG")
    lines = body.splitlines(keepends=True)
    header = b"[gcode_macro _HOMING_PRECISE_COREXY_ADVANCED]"
    starts = [i for i, line in enumerate(lines) if line.strip() == header]
    if len(starts) != 1:
        raise ValueError("Expected exactly one precise homing macro")
    start = starts[0] + 1
    end = next((i for i in range(start, len(lines))
                if lines[i].lstrip().startswith(b"[")), len(lines))
    x, y = b"SENSORLESS_HOME_X", b"SENSORLESS_HOME_Y"
    axes = [i for i in range(start, end) if lines[i].strip() in (x, y)]
    if len(axes) != 2 or axes[1] != axes[0] + 1 or axes[1] + 1 >= end:
        raise ValueError("Unexpected axis sequence")
    a, b = axes
    if lines[b + 1].strip() != b"HOMING_PRECISE_COREXY FORCE_CALIBRATION={force_calibration}":
        raise ValueError("Unexpected precision calibration step")
    if lines[a].strip() == lines[b].strip():
        raise ValueError("Duplicate axis")
    if lines[a].strip() == x:
        lines[a], lines[b] = lines[b], lines[a]
    return b"".join(lines) + marker + tail
