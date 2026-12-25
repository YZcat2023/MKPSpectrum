import os
import sys
import math

# 模块级 Path：CLI 子进程（--mode slice-and-postprocess）在 __main__ 早期就会用到，
# 之前只在函数内部局部 import，导致 _Path 未定义、配置读取被 except 静默吞掉。
from pathlib import Path as _Path


# mBrush is connected to the U1 through USB Ethernet, not the local Wi-Fi.
MBRUSH_USB_ADDRESS = '192.168.88.1'

# U1 出厂 SSH：root / snapmaker，无预置公钥；指纹取设备当前 ED25519 主机密钥。
U1_DEFAULT_SSH_USER = 'root'
U1_DEFAULT_SSH_PASSWORD = 'snapmaker'
U1_DEFAULT_SSH_HOSTKEY = 'SHA256:0jrZQX58KXdyohgiK/VAmBM43YYd4jAqsAucgXA7UsY'

# 隐藏 pyinstaller console=True 模式下的控制台窗口
if sys.platform == 'win32' and getattr(sys, 'frozen', False):
    try:
        import ctypes as _ctypes
        _ctypes.windll.user32.ShowWindow(_ctypes.windll.kernel32.GetConsoleWindow(), 0)
    except Exception:
        pass

# PyInstaller frozen 环境：必须在主进程中调用 freeze_support，
# 否则后续任何库导入 multiprocessing 时可能出现不完整初始化。
# WebView2 COM 冲突已通过延迟 import webview 到 __main__ 中规避。
if getattr(sys, 'frozen', False):
    import multiprocessing
    multiprocessing.freeze_support()


# ── CLI 模式：OrcaSlicer 后处理调用（无 GUI，进度写文件回传主程序）────
def _run_headless_postprocess():
    """由 OrcaSlicer 调用的后台后处理：
    MKPSpectrum.exe --Config 'xxx.json' --Gcode 'xxx.gcode'
    1. 读取 pending_slice.json 获取 OBJ 路径
    2. 纹理切片 + 条带切割
    3. GCode 后处理（插入喷墨命令）
    4. 进度写入 progress.json，主 GUI 轮询
    """
    import argparse, json as _json, sys as _sys, traceback as _tb, tempfile as _tempfile, datetime as _dt, shutil as _shutil
    import logging as _logging
    from pathlib import Path as _Path
    # sys.stderr 在无控制台的 PyInstaller EXE 中可能是 None，用日志文件代替
    _log_dir = _Path.home() / 'Documents' / 'MKPSpectrum' / 'logs'
    _log_dir.mkdir(parents=True, exist_ok=True)
    _log_path = _log_dir / f'headless_{_dt.datetime.now().strftime("%Y%m%d_%H%M%S")}.log'
    _logger = _logging.getLogger('headless')
    _logger.setLevel(_logging.DEBUG)
    _fh = _logging.FileHandler(_log_path, encoding='utf-8')
    _fh.setFormatter(_logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
    _logger.addHandler(_fh)
    # 无控制台（PyInstaller windowed / pythonw / 被 Orca 拉起）时 stdout/stderr 为 None，
    # 下游 GCodeGenerator 里的 print()/traceback.print_exc() 会直接抛 OSError [Errno 22]，
    # 把真正的错误盖掉。这里统一重定向到本次的日志文件。
    # 注意：windowed 进程里 sys.stderr 可能不是 None，而是一个写入就抛 OSError(22) 的无效句柄，
    # 所以这里无条件重定向，而不是只在 None 时才换。
    try:
        _log_stream = open(str(_log_path), 'a', encoding='utf-8', buffering=1)
        _sys.stdout = _log_stream
        _sys.stderr = _log_stream
    except Exception:
        pass
    _logger.info('Headless mode started, args: %s', _sys.argv)
    _log = lambda msg: (_logger.info(msg), None)[1]  # 安全日志函数

    _parser = argparse.ArgumentParser()
    _parser.add_argument('--Config', type=str, nargs='?', default='MKP standard')
    _parser.add_argument('--Gcode', type=str, default=None)
    _parser.add_argument('--debug', action='store_true', default=False)
    _args, _unknown = _parser.parse_known_args()
    # OrcaSlicer 在 --Gcode 之后追加 GCode 路径，_unknown 第一个就是
    _gcode_path = _args.Gcode
    if not _gcode_path and _unknown:
        for _u in _unknown:
            if not _u.startswith('-') and not _u.startswith('--'):
                _gcode_path = _u
                break
    if not _gcode_path:
        _logger.error('[FATAL] 未收到 GCode 路径')
        _sys.exit(1)
    _debug_mode = bool(_args.debug)
    _logger.info('Debug mode: %s, GCode: %s', _debug_mode, _gcode_path)

    # 新切片器已经原生生成擦嘴塔、喷墨路径和 MBD。旧项目仍可能保存了
    # --Gcode 后处理命令；再次执行会用过期 pending_slice 重建塔并覆盖本次 ZIP。
    # 在读取 pending_slice 或写入任何切片结果之前直接保留原生文件。
    with open(_gcode_path, 'r', encoding='utf-8-sig', errors='replace') as _native_gcode:
        for _line in _native_gcode:
            if (_line.startswith(';MKP_SURFACE_START ')
                    or _line.startswith('; mkp_surface_enabled =')):
                _logger.info('原生切片已完成，跳过旧版 MKPSpectrum 后处理，保留 GCode 和 MBD。')
                _sys.exit(0)

    # ── 读取主 GUI 写入的待处理信息（OBJ路径等）──
    _pending_path = _Path.home() / 'Documents' / 'MKPSpectrum' / 'pending_slice.json'
    _obj_path = None
    # 输出到持久化预览目录，而非 Orca 临时目录（主 GUI 从该目录加载预览图）
    _output_dir = str(_Path.home() / 'Documents' / 'MKPSpectrum' / 'Temp' / 'Texture' / 'Preview')
    _layer_height = 0.2
    _resolution = 4000
    _wipe_tower_position = None
    _has_pending = False
    if _pending_path.exists():
        try:
            with open(_pending_path, 'r', encoding='utf-8') as _f:
                _pending = _json.load(_f)
            _obj_path = _pending.get('obj')
            _layer_height = _pending.get('layer_height', _layer_height)
            _resolution = _pending.get('resolution', _resolution)
            _wipe_tower = _pending['wipe_tower']
            _wipe_tower_position = (float(_wipe_tower['x']), float(_wipe_tower['y']))
            if not all(math.isfinite(v) for v in _wipe_tower_position):
                raise ValueError('擦嘴塔坐标必须是有限数值')
            _has_pending = True
            _logger.info('[后处理] 读取 pending_slice: obj=%s, layer_height=%s, resolution=%s',
                         _obj_path, _layer_height, _resolution)
        except Exception as _ex:
            _logger.warning('[后处理] 读取 pending_slice.json 失败: %s', _ex)

    # ── 确定输出 GCode 名称：MKPS_<OBJ名>.gcode ──
    _gcode_out_dir = _Path.home() / 'Documents' / 'MKPSpectrum' / 'Temp' / 'Gcode'
    _gcode_out_dir.mkdir(parents=True, exist_ok=True)
    if _obj_path:
        _obj_basename = os.path.splitext(os.path.basename(_obj_path))[0]
    else:
        _obj_basename = os.path.splitext(os.path.basename(_gcode_path))[0]
    _gcode_out_name = f'MKPS_{_obj_basename}.gcode'
    _gcode_out_path = str(_gcode_out_dir / _gcode_out_name)

    # ── 将收到的 GCode 复制到输出路径（Orca 传来的可能是 .gcode.pp 等临时扩展名）──
    try:
        _shutil.copy2(_gcode_path, _gcode_out_path)
        _logger.info('[后处理] GCode 已重命名为: %s → %s', os.path.basename(_gcode_path), _gcode_out_path)
    except Exception as _copy_ex:
        _logger.warning('[后处理] GCode 重命名失败: %s', _copy_ex)
        _gcode_out_path = _gcode_path  # 回退

    # ── 进度输出到文件 + 优雅取消检测 ──
    import threading as _th
    import time as _time
    _progress_path = _Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_progress.json'
    _cancel_flag = _Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_cancel.flag'
    _progress_lock = _th.Lock()

    def _write_progress(data):
        with _progress_lock:
            try:
                with open(_progress_path, 'w', encoding='utf-8') as _f:
                    _json.dump(data, _f, ensure_ascii=False)
            except Exception:
                pass

    def _is_cancelled():
        try:
            return _cancel_flag.exists()
        except Exception:
            return False

    # 启动时若残留上次取消标志，先清理，避免一启动就判定为已取消
    # 但若是用户点取消后立即重触发 Orca，后一次启动不应清掉标志；所以只在非 running 状态下清理
    try:
        # 若当前没有进行中的取消流程，清理旧 flag
        pass
    except Exception:
        pass

    _write_progress({'state': 'starting', 'progress': 0, 'total': 0, 'stage': 'init'})

    # 从 GCode 注释中提取真实的层高（优先于 pending_slice.json / 前端传值）
    _gcode_layer_height = None
    try:
        from GCodeGenerator import extract_gcode_params
        _gcode_params_pre = extract_gcode_params(_gcode_out_path)
        _gcode_layer_height = _gcode_params_pre.get('layer_height')
        if _gcode_layer_height:
            _logger.info('[后处理] 从 GCode 读取层高: %.3f', _gcode_layer_height)
    except Exception:
        pass
    if _gcode_layer_height:
        _layer_height = _gcode_layer_height
    else:
        _logger.warning('[后处理] 无法从 GCode 读取层高，使用 pending/默认值: %.3f', _layer_height)

    try:
        gcode_lines_all = []

        if _obj_path and os.path.exists(_obj_path):
            _logger.info('[后处理] 开始纹理切片: obj=%s', _obj_path)
            # ── Stage 1: 纹理切片 + 条带切割 ──
            _write_progress({'state': 'slicing', 'progress': 0, 'total': 0, 'stage': 'texture'})

            from slice_standalone import run_slice

            def _on_progress(msg_type, data):
                if msg_type == 'progress':
                    data['state'] = 'slicing'
                    data['stage'] = 'texture'
                    _write_progress(data)
                elif msg_type == 'stage':
                    _write_progress({'state': 'slicing', 'current': 0, 'total': 0,
                                     'stage': data.get('stage', '')})

            # 读取打印机设置中的喷墨头 IP
            _motion_params = {}
            try:
                with open(_Path.home() / 'Documents' / 'MKPSpectrum' / 'printer_settings.json', 'r', encoding='utf-8') as _f:
                    _ps = _json.load(_f)
                _motion_params['head_ip'] = MBRUSH_USB_ADDRESS
                _range = _ps.get('inkjetRange') or {'xMin': 10, 'xMax': 260, 'yMin': 70, 'yMax': 250}
                _motion_params['inkjet_range'] = _range
            except Exception:
                _motion_params['head_ip'] = MBRUSH_USB_ADDRESS
            # 喷墨配置（与 CLI 模式一致）：偏移/浓度/速度/剪切/CMY 必须进纹理切片，
            # 否则 3D 纹理打印会用默认值 —— 参数“看着读了其实没生效”。
            try:
                _cfg_dir3 = _Path.home() / 'Documents' / 'MKPSpectrum' / 'Printsetting'
                _cfg_raw3 = str(getattr(_args, 'Config', '') or 'MKP standard')
                _cfg_p3 = _Path(_cfg_raw3) if os.path.isfile(_cfg_raw3) else _cfg_dir3 / (_cfg_raw3 + '.json')
                _logger.info('[纹理切片] 喷墨配置: %s', _cfg_p3.name)
                if _cfg_p3.exists():
                    with open(_cfg_p3, 'r', encoding='utf-8') as _cf3:
                        _cfg3 = _json.load(_cf3)
                    _ij3 = (_cfg3.get('inkjet') or {})
                    _off3 = (_ij3.get('offset') or {})
                    _motion_params['offset_x'] = float(_off3.get('x', 0) or 0)
                    _motion_params['offset_y'] = float(_off3.get('y', 0) or 0)
                    _motion_params['print_speed'] = float(_ij3.get('speed', 20) or 20)
                    _motion_params['inkjet_density'] = int(float(_ij3.get('density', 0.5) or 0.5) * 100)
                    _motion_params['shear_mm'] = float(_ij3.get('shear_mm', 0) or 0)
                    _cmy3 = (_ij3.get('cmy') or {})
                    _motion_params['cmy_c'] = float(_cmy3.get('c', 1.0))
                    _motion_params['cmy_m'] = float(_cmy3.get('m', 1.0))
                    _motion_params['cmy_y'] = float(_cmy3.get('y', 1.0))
                    _motion_params['cmy_saturation'] = float(_cmy3.get('saturation', 0.0))
                    _motion_params['cmy_brightness'] = float(_cmy3.get('brightness', 0.0))
                    _motion_params['contrast'] = float(_ij3.get('contrast', 1.0))
                    _logger.info('[纹理切片] 参数: density=%s%% speed=%s shear=%smm cmy=%s',
                                 _motion_params['inkjet_density'], _motion_params['print_speed'],
                                 _motion_params['shear_mm'], _cmy3)
                else:
                    _logger.warning('[纹理切片] 喷墨配置不存在: %s', _cfg_p3)
            except Exception as _cfgex:
                _logger.warning('[纹理切片] 读取喷墨配置失败: %s', _cfgex)

            # 优雅取消：run_slice 内部会轮询 slice_cancel.flag，若用户在纹理切片中点终止，
            # 这里会抛 SliceCancelledError，让 headless 进程自行写 cancelled 并 exit 0（而非被 taskkill 强杀）
            try:
                result = run_slice(
                    obj_path=_obj_path,
                    output_dir=_output_dir,
                    layer_height=_layer_height,
                    resolution=_resolution,
                    do_strip=True,
                    bed_size=270.0,
                    progress_callback=_on_progress,
                    log_callback=lambda msg: None,
                    zip_dir=str(_gcode_out_dir),
                    motion_params=_motion_params,
                    cancel_flag_path=str(_cancel_flag),
                    should_cancel=_is_cancelled,
                )
            except Exception as _cancel_ex:
                # 统一识别取消异常（slice_standalone.SliceCancelledError）
                _is_cancel = _cancel_ex.__class__.__name__ == 'SliceCancelledError' or '已取消' in str(_cancel_ex)
                if _is_cancel or _is_cancelled():
                    _logger.info('[后处理] 收到取消，优雅退出')
                    _write_progress({'state': 'cancelled', 'progress': 0, 'total': 0, 'stage': ''})
                    try:
                        from strip_processor import shutdown_mbd_procs as _sd
                        _sd()
                    except Exception:
                        pass
                    # 清理取消标志，避免下次启动被误判
                    try:
                        _cancel_flag.unlink(missing_ok=True)
                    except Exception:
                        pass
                    _sys.exit(0)
                raise

            gcode_lines_all = result.get('strip_done', {}).get('gcode_lines_all', []) if result.get('strip_done') else []
            if not gcode_lines_all:
                # 若此时已被取消，不报 error，直接优雅退出
                if _is_cancelled():
                    _write_progress({'state': 'cancelled', 'progress': 0, 'total': 0, 'stage': ''})
                    try:
                        _cancel_flag.unlink(missing_ok=True)
                    except Exception:
                        pass
                    _sys.exit(0)
                _logger.error('[后处理] 条带切割未生成喷墨 GCode')
                _write_progress({'state': 'error', 'error': '条带切割未生成喷墨 GCode'})
                _sys.exit(1)
            # 纹理切片完成后、进入 GCode 后处理前再检查一次取消
            if _is_cancelled():
                _logger.info('[后处理] 纹理完成但已取消，跳过 GCode 后处理并优雅退出')
                _write_progress({'state': 'cancelled', 'progress': 0, 'total': 0, 'stage': ''})
                try:
                    _cancel_flag.unlink(missing_ok=True)
                except Exception:
                    pass
                _sys.exit(0)
        else:
            _logger.warning('[后处理] 跳过纹理切片: obj_path=%s 不存在或 pending_slice.json 缺失', _obj_path)

        # 取消检查：跳过纹理后、后处理前也需检查
        if _is_cancelled():
            _write_progress({'state': 'cancelled', 'progress': 0, 'total': 0, 'stage': ''})
            try:
                _cancel_flag.unlink(missing_ok=True)
            except Exception:
                pass
            _sys.exit(0)

        # ── Stage 2: GCode 后处理（无论有无纹理切片都执行）──
        _write_progress({'state': 'postprocessing', 'progress': 100, 'total': 100, 'stage': 'postprocess'})

        # 将层列表转为 dict {layer_num: [gcode_lines]}（0-indexed，与 layer_0000 对齐）
        _inkjet_dict = {}
        for _li, _lines in enumerate(gcode_lines_all, 0):
            if _lines:
                _inkjet_dict[_li] = _lines

        from GCodeGenerator import process_gcode, extract_gcode_params, estimate_print_time
        _params = extract_gcode_params(_gcode_out_path)
        _est = estimate_print_time(_params)
        # 输出：对重命名后的 MKPS_xxx.gcode 做后处理（原地修改）
        # debug 模式额外保存 _debug，否则直接覆盖 MKPS_xxx.gcode
        if _debug_mode:
            _base, _ext = os.path.splitext(_gcode_out_path)
            _final_output = _base + '_debug' + _ext
        else:
            _final_output = _gcode_out_path

        # 从喷墨配置读取取得/放回宏
        _grab_macro = 'GRAB_INKJET_HEAD'
        _release_macro = 'RELEASE_INKJET_HEAD'
        _inkjet_speed = 50
        _repeat_count = 1
        _dry_time = 3
        _drying = {'enabled': True, 'speed': 20, 'distance': 1, 'tool': 0, 'temperature': 300}
        _steelbrush_grab = 'GRAB_STEELBRUSH'
        _steelbrush_release = 'RELEASE_STEELBRUSH'
        try:
            _config_dir = _Path.home() / 'Documents' / 'MKPSpectrum' / 'Printsetting'
            _cfg_raw = _args.Config if _args.Config else 'MKP standard'
            # 如果 --Config 收到的是完整路径，直接用；否则拼 print_settings/xxx.json
            if os.path.isfile(_cfg_raw):
                _cfg_path = _Path(_cfg_raw)
            else:
                _cfg_path = _config_dir / (_cfg_raw + '.json')
            if _cfg_path.exists():
                with open(_cfg_path, 'r', encoding='utf-8') as _cf:
                    _cfg = _json.load(_cf)
                _ij = _cfg.get('inkjet', {})
                _grab_macro = _ij.get('grab_macro', _grab_macro) or _grab_macro
                _release_macro = _ij.get('release_macro', _release_macro) or _release_macro
                _steelbrush_grab = _ij.get('steelbrush_grab_macro', _steelbrush_grab) or _steelbrush_grab
                _steelbrush_release = _ij.get('steelbrush_release_macro', _steelbrush_release) or _steelbrush_release
                _inkjet_speed = _ij.get('speed', 50)
                _repeat_count = int(_ij.get('repeat_count', 1))
                _dry_time = int(_ij.get('dry_time', 3))
                _drying.update(_ij.get('drying') or {})
        except Exception:
            _inkjet_speed = 50
            _repeat_count = 1
            _dry_time = 3
        process_gcode(_gcode_out_path, output_path=_final_output, params=_params, est=_est,
                      grab_macro=_grab_macro, release_macro=_release_macro,
                      inkjet_layers=_inkjet_dict if _inkjet_dict else None,
                      inkjet_speed=_inkjet_speed, mbrush_ip=MBRUSH_USB_ADDRESS,
                      repeat_count=_repeat_count, dry_time=_dry_time,
                      drying_enabled=bool(_drying.get('enabled', False)),
                      drying_speed=_drying.get('speed', 20), drying_distance=_drying.get('distance', 1),
                      drying_tool=_drying.get('tool', 0), drying_temperature=_drying.get('temperature', 300),
                      wipe_tower_position=_wipe_tower_position)

        # 把后处理结果复制回 Orca 的原始临时文件路径，让 Orca 认为后处理完成
        if _final_output != _gcode_path:
            try:
                _shutil.copy2(_final_output, _gcode_path)
                _logger.info('[后处理] 结果复制回 Orca 路径: %s', _gcode_path)
            except Exception as _cp_ex:
                _logger.warning('[后处理] 复制回 Orca 路径失败: %s', _cp_ex)

        _write_progress({
            'state': 'done',
            'progress': 100,
            'total': 100,
            'stage': 'done',
            'output': _final_output,
            'total_layers': len(_inkjet_dict),
        })
        _logger.info('[后处理] 完成 → {}'.format(_final_output))

    except SystemExit:
        raise
    except Exception as e:
        # 取消异常已在上层处理为 exit 0，这里只处理真正的错误
        is_cancel = e.__class__.__name__ == 'SliceCancelledError' or '已取消' in str(e)
        if is_cancel or _is_cancelled():
            _write_progress({'state': 'cancelled', 'progress': 0, 'total': 0, 'stage': ''})
            try:
                _cancel_flag.unlink(missing_ok=True)
            except Exception:
                pass
            _sys.exit(0)
        _write_progress({'state': 'error', 'error': str(e)})
        _logger.exception('Error in headless postprocess')
        _sys.exit(1)

    # 正常完成：清理取消标志
    try:
        _cancel_flag.unlink(missing_ok=True)
    except Exception:
        pass
    _sys.exit(0)

# ── 检测 OrcaSlicer 后处理调用 ──
# 必须带 __name__ 守卫：纹理切片/条带切割用 multiprocessing(spawn)，Windows 上每个 worker
# 都会重新 import 本模块；若无守卫，子进程会再跑一遍 _run_headless_postprocess()，
# 引发进程风暴 → 图层 PNG 根本写不出来、条带全部报 FileNotFoundError。
if __name__ == '__main__' and '--Gcode' in sys.argv:
    _run_headless_postprocess()
    # 不会执行到下面

# ── CLI 模式：MKPSpectrum.exe --mode slice-and-postprocess ────────
# 在 import webview 之前拦截，CLI 子进程不需要 GUI。
def _run_cli_mode():
    """CLI 模式：执行纹理切片 + 条带切割 + GCode 后处理，进度以 JSON 行输出到 stdout。"""
    import argparse
    import json as _json
    import sys as _sys
    import traceback as _tb
    import tempfile as _tempfile
    import logging as _cli_logging
    _cli_logger = _cli_logging.getLogger('cli')
    _cli_logger.setLevel(_cli_logging.DEBUG)
    try:
        _cli_log_path = _Path.home() / 'Documents' / 'MKPSpectrum' / 'logs' / 'cli.log'
        _cli_log_path.parent.mkdir(parents=True, exist_ok=True)
        _cli_fh = _cli_logging.FileHandler(_cli_log_path, encoding='utf-8')
        _cli_fh.setFormatter(_cli_logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
        _cli_logger.addHandler(_cli_fh)
    except Exception:
        pass

    _parser = argparse.ArgumentParser()
    _parser.add_argument('--mode', required=True)
    _parser.add_argument('--obj', required=True, help='OBJ 模型路径')
    _parser.add_argument('--gcode', required=True, help='基础 GCode 路径（切片器输出）')
    _parser.add_argument('--output', required=True, help='输出目录')
    _parser.add_argument('--layer_height', type=float, default=0.2)
    _parser.add_argument('--resolution', type=int, default=4000)
    _parser.add_argument('--wipe_tower_x', type=float, default=None)
    _parser.add_argument('--wipe_tower_y', type=float, default=None)
    _parser.add_argument('--Config', default='MKP standard', help='喷墨配置名（Printsetting/*.json）')
    _args = _parser.parse_args()

    def _emit(msg_type, data):
        data['type'] = msg_type
        print(_json.dumps(data, ensure_ascii=False), flush=True)

    try:
        # ── Stage 1: 纹理切片 + 条带切割 ──
        _emit('stage', {'stage': 'slice'})

        from slice_standalone import run_slice
        from GCodeGenerator import extract_gcode_params as _ecp

        def _on_progress(msg_type, data):
            if msg_type == 'log':
                _cli_logger.debug(f"[slice] {data.get('message','')}")
            else:
                _emit(msg_type, data)

        # 读取喷墨 XY 偏移配置及 head IP
        _motion_params = {}
        try:
            _config_dir = _Path.home() / 'Documents' / 'MKPSpectrum' / 'Printsetting'
            _cfg_raw = str(getattr(_args, 'Config', '') or 'MKP standard')
            _cfg_path = _Path(_cfg_raw) if os.path.isfile(_cfg_raw) else _config_dir / (_cfg_raw + '.json')
            print('[纹理切片] 喷墨配置: {}'.format(_cfg_path.name), flush=True)
            if _cfg_path.exists():
                with open(_cfg_path, 'r', encoding='utf-8') as _cf:
                    _cfg = _json.load(_cf)
                _ij = _cfg.get('inkjet', {})
                _offset = _ij.get('offset', {})
                _motion_params['offset_x'] = float(_offset.get('x', 0))
                _motion_params['offset_y'] = float(_offset.get('y', 0))
                _motion_params['print_speed'] = float(_ij.get('speed', 20))
                _motion_params['inkjet_density'] = int(float(_ij.get('density', 0.5)) * 100)
                _motion_params['shear_mm'] = float(_ij.get('shear_mm', 0))
                # CMY 色调调节
                _cmy = _ij.get('cmy', {})
                _motion_params['cmy_c'] = float(_cmy.get('c', 1.0))
                _motion_params['cmy_m'] = float(_cmy.get('m', 1.0))
                _motion_params['cmy_y'] = float(_cmy.get('y', 1.0))
                _motion_params['cmy_saturation'] = float(_cmy.get('saturation', 0.0))
                _motion_params['cmy_brightness'] = float(_cmy.get('brightness', 0.0))
                _motion_params['contrast'] = float(_ij.get('contrast', 1.0))
        except Exception:
            pass

        # 读取喷墨头 IP
        try:
            _ps_path = _Path.home() / 'Documents' / 'MKPSpectrum' / 'printer_settings.json'
            if _ps_path.exists():
                with open(_ps_path, 'r', encoding='utf-8') as _f:
                    _ps = _json.load(_f)
                _motion_params['head_ip'] = MBRUSH_USB_ADDRESS
                _motion_params['inkjet_range'] = _ps.get('inkjetRange') or {
                    'xMin': 10, 'xMax': 260, 'yMin': 70, 'yMax': 250}
        except Exception:
            _motion_params['head_ip'] = MBRUSH_USB_ADDRESS

        # 从 GCode 注释中提取真实的层高（优先于前端 --layer_height 传值）
        _slice_layer_height = _args.layer_height
        try:
            _gcode_params_pre = _ecp(_args.gcode)
            _gh = _gcode_params_pre.get('layer_height')
            if _gh:
                _slice_layer_height = _gh
                _cli_logger.info('[CLI] 从 GCode 读取层高: %.3f (前端传入: %.3f)',
                                 _slice_layer_height, _args.layer_height)
        except Exception:
            pass

        _cli_cancel = _Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_cancel.flag'
        def _cli_cancelled():
            try:
                return _cli_cancel.exists()
            except Exception:
                return False

        try:
            result = run_slice(
                obj_path=_args.obj,
                output_dir=_args.output,
                layer_height=_slice_layer_height,
                resolution=_args.resolution,
                do_strip=True,
                bed_size=270.0,
                progress_callback=_on_progress,
                log_callback=lambda msg: _cli_logger.debug(f"[slice] {msg}"),
                motion_params=_motion_params if _motion_params else None,
                cancel_flag_path=str(_cli_cancel),
                should_cancel=_cli_cancelled,
            )
        except Exception as _ce:
            is_c = _ce.__class__.__name__ == 'SliceCancelledError' or '已取消' in str(_ce)
            if is_c or _cli_cancelled():
                try:
                    from strip_processor import shutdown_mbd_procs as _sd2
                    _sd2()
                except Exception:
                    pass
                _emit('cancelled', {'message': '已取消'})
                try:
                    _cli_cancel.unlink(missing_ok=True)
                except Exception:
                    pass
                _sys.exit(0)
            raise

        gcode_lines_all = []
        if result.get('strip_done'):
            gcode_lines_all = result['strip_done'].get('gcode_lines_all', [])

        if not gcode_lines_all:
            if _cli_cancelled():
                _emit('cancelled', {'message': '已取消'})
                try:
                    _cli_cancel.unlink(missing_ok=True)
                except Exception:
                    pass
                _sys.exit(0)
            _emit('error', {'message': '条带切割未生成喷墨 GCode'})
            _sys.exit(1)

        if _cli_cancelled():
            _emit('cancelled', {'message': '已取消'})
            try:
                _cli_cancel.unlink(missing_ok=True)
            except Exception:
                pass
            _sys.exit(0)

        # ── Stage 2: 后处理 —— 将喷墨 GCode 插入基础 GCode ──
        _emit('stage', {'stage': 'postprocess'})

        # 将层列表转为 dict {layer_num: [gcode_lines]}（1-indexed），直接传内存不写文件
        _inkjet_dict = {}
        for _li, _lines in enumerate(gcode_lines_all, 1):
            if _lines:
                _inkjet_dict[_li] = _lines

        # 调用 GCodeGenerator 后处理
        _final_output = os.path.join(_args.output, 'final.gcode')
        from GCodeGenerator import process_gcode, extract_gcode_params, estimate_print_time

        _params = extract_gcode_params(_args.gcode)
        _est = estimate_print_time(_params)

        # 从喷墨配置读取取得/放回宏
        _grab_macro = 'GRAB_INKJET_HEAD'
        _release_macro = 'RELEASE_INKJET_HEAD'
        _inkjet_speed = 50
        _repeat_count = 1
        _dry_time = 3
        _drying = {'enabled': True, 'speed': 20, 'distance': 1, 'tool': 0, 'temperature': 300}
        try:
            _config_dir = _Path.home() / 'Documents' / 'MKPSpectrum' / 'Printsetting'
            _cfg_raw = getattr(_args, 'Config', 'MKP standard')
            if os.path.isfile(_cfg_raw):
                _cfg_path = _Path(_cfg_raw)
            else:
                _cfg_path = _config_dir / (_cfg_raw + '.json')
            if _cfg_path.exists():
                with open(_cfg_path, 'r', encoding='utf-8') as _cf:
                    _cfg = _json.load(_cf)
                _ij = _cfg.get('inkjet', {})
                _grab_macro = _ij.get('grab_macro', _grab_macro) or _grab_macro
                _release_macro = _ij.get('release_macro', _release_macro) or _release_macro
                _inkjet_speed = _ij.get('speed', 50)
                _repeat_count = int(_ij.get('repeat_count', 1))
                _dry_time = int(_ij.get('dry_time', 3))
                _drying.update(_ij.get('drying') or {})
        except Exception:
            _inkjet_speed = 50
            _repeat_count = 1
            _dry_time = 3
        process_gcode(_args.gcode, output_path=_final_output, params=_params, est=_est,
                      grab_macro=_grab_macro, release_macro=_release_macro,
                      inkjet_layers=_inkjet_dict,
                      inkjet_speed=_inkjet_speed, mbrush_ip=MBRUSH_USB_ADDRESS,
                      repeat_count=_repeat_count, dry_time=_dry_time,
                      drying_enabled=bool(_drying.get('enabled', False)),
                      drying_speed=_drying.get('speed', 20), drying_distance=_drying.get('distance', 1),
                      drying_tool=_drying.get('tool', 0), drying_temperature=_drying.get('temperature', 300),
                      wipe_tower_position=(_args.wipe_tower_x, _args.wipe_tower_y)
                      if _args.wipe_tower_x is not None and _args.wipe_tower_y is not None else None)

        _emit('result', {
            'success': True,
            'gcode_path': _final_output,
            'total_layers': result.get('num_layers', 0),
            'total_blocks': result.get('strip_done', {}).get('total_blocks', 0),
        })

    except Exception as e:
        _emit('error', {'message': str(e)})
        _cli_logger.exception('CLI mode error')
        _sys.exit(1)

# 同上：worker 子进程会重新 import 本模块，必须用 __name__ 守卫避免递归进入 CLI 模式。
if __name__ == '__main__' and '--mode' in sys.argv:
    _run_cli_mode()
    sys.exit(0)
# ── End CLI mode ──────────────────────────────────────────────────


import webview
import json
import re
import base64
import mimetypes
import traceback
import subprocess
import tempfile
import threading
import platform
import requests
import shlex
from pathlib import Path
from datetime import datetime
import winreg


class ModelAPI:
    def __init__(self):
        self.last_obj_dir = None
        self.window = None
        self._hwnd = None
        self._is_dragging = False
        self._is_maximized = False
        # 关闭幂等守卫：防止重复销毁 WebView2 窗口触发 .NET 异常
        self._destroy_lock = threading.Lock()
        self._destroy_started = False
        # 纹理切片子进程状态
        self._slice_proc = None
        self._slice_status = {'state': 'idle', 'progress': 0, 'total': 0, 'images': 0, 'stage': '', 'gcode_path': '', 'error': None}
        self._slice_thread = None
        self._slice_lock = threading.Lock()
        self._slice_output_dir = None
        self._slice_focus_mm = None
        self._slice_focus_guide = None
        # 预览原图本地 HTTP 静态服务：让前端 <img> 直接走 HTTP 加载 PNG，
        # 绕开 pywebview bridge 传大 base64 字符串（原图近 MB 传输不稳定）。
        self._preview_http = None
        self._preview_http_port = None
        self._preview_http_base = None
        self._preview_http_lock = threading.Lock()
        # GCode 内存状态
        self._loaded_gcode_text = None
        self._loaded_gcode_path = None
        self._gcode_params = None
        self._gcode_info = None

    def set_window(self, window):
        self.window = window

    # --- 窗口控制 (标题栏替代) ---
    def window_minimize(self):
        if self.window:
            self.window.minimize()

    def window_toggle_maximize(self):
        if self.window:
            if self._is_maximized:
                self.window.restore()
                self._is_maximized = False
            else:
                self.window.maximize()
                self._is_maximized = True
        return self._is_maximized

    def _kill_pid_tree(self, pid):
        """在 Windows 上用 taskkill /T /F 杀掉整棵进程树，无需 psutil。"""
        if not pid:
            return False
        if sys.platform == 'win32':
            # taskkill /T 会递归杀子进程（包括切片子进程的 Pool 线程宿主）
            try:
                subprocess.run(
                    ['taskkill', '/PID', str(pid), '/T', '/F'],
                    capture_output=True, text=True,
                    creationflags=0x08000000,  # CREATE_NO_WINDOW
                    timeout=10,
                )
                return True
            except Exception as e:
                print(f"[kill_tree] taskkill 异常: {e}")
        # 回退：直接杀
        try:
            import signal as _sig
            os.kill(pid, _sig.SIGTERM)
        except Exception:
            pass
        return False

    def _kill_headless_slice_procs(self):
        """杀掉 OrcaSlicer 调起的外部后处理进程（MKPSpectrum.exe --Gcode / --mode slice-and-postprocess）。

        这类进程不是 self._slice_proc，旧的 texture_slice_cancel 完全管不到，
        所以用户点终止后后台 exe 仍在跑。必须用 taskkill /T 连同它的线程池宿主进程一起杀掉。

        修复：之前依赖 WMI CommandLine 枚举，常因权限/引号/截断取不到，导致
        “另一个 MKPSpectrum.exe 没被关掉”。现改为三重兜底：
        1) WMI CommandLine 精确杀；2) Get-Process 镜像名杀（排除自我 PID）；
        3) tasklist 解析兜底。确保无论哪种形态（frozen exe / python.exe）都能杀树。
        """
        if sys.platform != 'win32':
            return
        my_pid = os.getpid()
        killed_any = False

        def _taskkill_pid(pid):
            nonlocal killed_any
            try:
                r = subprocess.run(
                    ['taskkill', '/PID', str(pid), '/T', '/F'],
                    capture_output=True, text=True, timeout=8,
                    creationflags=0x08000000,
                )
                out = ((r.stdout or '') + (r.stderr or '')).strip()
                print(f"[kill_headless] taskkill /PID {pid} /T /F -> {out or 'ok'}")
                killed_any = True
            except Exception as e:
                print(f"[kill_headless] taskkill {pid} 异常: {e}")

        # 1) WMI CommandLine 精确杀（能取到时最准）
        try:
            ps = (
                f"$me={my_pid}; "
                "$pids = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { "
                "  $_.ProcessId -ne $me -and $_.Name -like 'MKPSpectrum*' -and $_.CommandLine -and ("
                "    $_.CommandLine -like '*--Gcode*' -or $_.CommandLine -like '*slice-and-postprocess*' -or $_.CommandLine -like '*--mode*'"
                "  )"
                "} | Select-Object -ExpandProperty ProcessId; "
                "$pids | ForEach-Object { Write-Output $_ }"
            )
            r = subprocess.run(
                ['powershell', '-NoProfile', '-Command', ps],
                capture_output=True, text=True, timeout=10,
                creationflags=0x08000000,
            )
            for line in (r.stdout or '').splitlines():
                line=line.strip()
                if line.isdigit():
                    _taskkill_pid(int(line))
            # 同理处理 python.exe 形态（源码运行）
            ps_py = (
                f"$me={my_pid}; "
                "$pids = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { "
                "  $_.ProcessId -ne $me -and $_.Name -like 'python*' -and $_.CommandLine -and ("
                "    $_.CommandLine -like '*--Gcode*' -or $_.CommandLine -like '*slice-and-postprocess*'"
                "  )"
                "} | Select-Object -ExpandProperty ProcessId; "
                "$pids | ForEach-Object { Write-Output $_ }"
            )
            r2 = subprocess.run(
                ['powershell', '-NoProfile', '-Command', ps_py],
                capture_output=True, text=True, timeout=10,
                creationflags=0x08000000,
            )
            for line in (r2.stdout or '').splitlines():
                line=line.strip()
                if line.isdigit():
                    _taskkill_pid(int(line))
        except Exception as e:
            print(f"[kill_headless] WMI 枚举异常: {e}")

        # 2) 镜像名兜底：杀掉除自我外的所有 MKPSpectrum 进程（正好解决“另一个 MKPSpectrum.exe 没关掉”）
        try:
            ps2 = (
                f"$me={my_pid}; "
                "Get-Process -Name MKPSpectrum* -ErrorAction SilentlyContinue "
                "| Where-Object { $_.Id -ne $me } | Select-Object -ExpandProperty Id | ForEach-Object { Write-Output $_ }"
            )
            r = subprocess.run(
                ['powershell', '-NoProfile', '-Command', ps2],
                capture_output=True, text=True, timeout=10,
                creationflags=0x08000000,
            )
            for line in (r.stdout or '').splitlines():
                line=line.strip()
                if line.isdigit():
                    # 避免重复杀已杀过的
                    _taskkill_pid(int(line))
        except Exception as e:
            print(f"[kill_headless] Get-Process 枚举异常: {e}")

        # 3) tasklist 解析兜底（不依赖 PowerShell，Win11 上 WMI 可能被限）
        if not killed_any:
            try:
                r = subprocess.run(
                    ['tasklist', '/FO', 'CSV', '/NH'],
                    capture_output=True, text=True, timeout=8,
                    creationflags=0x08000000,
                )
                import csv as _csv, io as _io
                reader = _csv.reader(_io.StringIO(r.stdout or ''))
                for row in reader:
                    if not row or len(row) < 2:
                        continue
                    name = row[0].strip().strip('"')
                    pid_s = row[1].strip().strip('"')
                    if name.lower().startswith('mkpspectrum') and pid_s.isdigit():
                        pid = int(pid_s)
                        if pid != my_pid:
                            _taskkill_pid(pid)
            except Exception as e:
                print(f"[kill_headless] tasklist 枚举异常: {e}")

        # 4) 最后再用 taskkill /IM 兜底（若枚举漏掉，仍有机会清掉残留；会排除自我需二次确认）
        try:
            import time as _time
            _time.sleep(0.4)
            r = subprocess.run(
                ['powershell', '-NoProfile', '-Command',
                 f"$me={my_pid}; (Get-Process -Name MKPSpectrum* -ErrorAction SilentlyContinue | Where-Object {{ $_.Id -ne $me }} | Measure-Object).Count"],
                capture_output=True, text=True, timeout=8,
                creationflags=0x08000000,
            )
            try:
                cnt = int((r.stdout or '0').strip().split()[0] or '0')
            except Exception:
                cnt = 0
            if cnt and cnt > 0:
                print(f"[kill_headless] 仍有 {cnt} 个 MKPSpectrum 残留，执行 taskkill /IM 兜底")
                for pid_line in (r.stdout or '').splitlines():
                    pass
                # 逐个 taskkill 已在上面做过，这里再用 /IM 广播一次（带 /T 杀树），PowerShell 已排除自我所以安全
                subprocess.run(
                    ['taskkill', '/IM', 'MKPSpectrum.exe', '/T', '/F'],
                    capture_output=True, text=True, timeout=8,
                    creationflags=0x08000000,
                )
        except Exception:
            pass

    def _request_cancel_flag(self):
        """优雅取消：写入 slice_cancel.flag，让 headless/CLI 的 run_slice 轮询到后自行终止 Pool 并 exit 0。

        这比直接 taskkill 优雅，Orca 不会认为后处理异常崩溃。"""
        try:
            flag = Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_cancel.flag'
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text(str(os.getpid()), encoding='utf-8')
            print(f"[cancel] 已写入取消标志: {flag}")
            return flag
        except Exception as e:
            print(f"[cancel] 写入取消标志失败: {e}")
            return None

    def _wait_for_graceful_exit(self, timeout=4.0):
        """等待 headless 后台优雅退出（slice_progress.json 变为 cancelled 或进程消失）。

        返回 True 表示已优雅退出，无需强杀。"""
        import time as _time
        flag = Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_cancel.flag'
        prog = Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_progress.json'
        start = _time.time()
        while _time.time() - start < timeout:
            # 若 headless 已把进度写为 cancelled，说明已进入优雅退出分支
            try:
                if prog.exists():
                    with open(prog, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                    if data.get('state') == 'cancelled':
                        print("[cancel] 检测到 headless 已优雅取消")
                        return True
            except Exception:
                pass
            # 若已无 MKPSpectrum 残留进程，也算优雅退出
            try:
                r = subprocess.run(
                    ['powershell', '-NoProfile', '-Command',
                     f"$me={os.getpid()}; (Get-Process -Name MKPSpectrum* -ErrorAction SilentlyContinue | Where-Object {{ $_.Id -ne $me }} | Measure-Object).Count"],
                    capture_output=True, text=True, timeout=5,
                    creationflags=0x08000000,
                )
                try:
                    cnt = int((r.stdout or '0').strip().split()[0] or '0')
                except Exception:
                    cnt = 0
                if cnt == 0:
                    # headless 已退出，同时清理标志
                    return True
            except Exception:
                pass
            _time.sleep(0.5)
        return False

    def _kill_slice_proc(self):
        """优雅取消优先：先写 flag 让后台自行退出，仅超时才强杀进程树。"""
        # 1) 内部 CLI 子进程：先尝试优雅（它也会轮询 slice_cancel.flag）
        if self._slice_proc is not None:
            flag = self._request_cancel_flag()
            # 给子进程一点时间优雅退出（Pool.terminate + shutdown MBD + exit 0）
            graceful = False
            try:
                # 等待 CLI 子进程自身退出
                for _ in range(8):  # 最多 4 秒
                    import time as _time
                    _time.sleep(0.5)
                    if self._slice_proc.poll() is not None:
                        graceful = True
                        break
                    # 若子进程已把 flag 消费并写了 cancelled，也可以提前认为完成
                    try:
                        # 检查子进程是否已响应（通过轮询 flag 是否仍存在——headless 退出时会删除）
                        pass
                    except Exception:
                        pass
                if graceful:
                    print("[cancel] CLI 子进程已优雅退出")
                else:
                    print("[cancel] CLI 子进程未在时限内退出，执行强杀兜底")
                    pid = None
                    try:
                        pid = self._slice_proc.pid
                    except Exception:
                        pid = None
                    if pid:
                        self._kill_pid_tree(pid)
            except Exception as e:
                print(f"[cancel] 等待 CLI 优雅退出异常: {e}")
            # 回收句柄
            try:
                try:
                    self._slice_proc.kill()
                except Exception:
                    pass
                try:
                    self._slice_proc.wait(timeout=3)
                except Exception:
                    pass
                for attr in ('stdout', 'stderr', 'stdin'):
                    try:
                        fh = getattr(self._slice_proc, attr, None)
                        if fh:
                            fh.close()
                    except Exception:
                        pass
            except Exception as e:
                print(f"终止切片进程异常: {e}")
            finally:
                self._slice_proc = None
                print("切片子进程已终止")

        # 2) 外部 Orca 调起的 headless：同样先优雅等待
        try:
            # 若当前没有内部进程但有 headless，也需要先写 flag
            # （texture_slice_cancel 已在外层写过，这里补一次也无害）
            self._request_cancel_flag()
            ok = self._wait_for_graceful_exit(timeout=4.0)
            if ok:
                print("[cancel] headless 已优雅退出，无需强杀")
            else:
                print("[cancel] headless 未优雅退出，执行强杀兜底")
                self._kill_headless_slice_procs()
        except Exception:
            try:
                self._kill_headless_slice_procs()
            except Exception:
                pass

        # 清理 MBD 常驻进程 + 强制 GC，但不清除用户加载的 GCode
        try:
            from strip_processor import shutdown_mbd_procs
            shutdown_mbd_procs()
        except Exception:
            pass
        import gc
        gc.collect()
        # 取消流程结束，清理 flag
        try:
            (Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_cancel.flag').unlink(missing_ok=True)
        except Exception:
            pass

    def _cleanup_slice_memory(self):
        """切片结束后释放主进程中的大型缓存对象，避免 RAM 持续占用。"""
        import gc
        # 已加载的 GCode 文本（可能数百 MB），切片后不再需要
        self._loaded_gcode_text = None
        # 注意：不清理 _loaded_gcode_path，后续切片仍需使用
        self._gcode_params = None
        self._gcode_info = None
        self._slice_output_dir = None
        # 清理 strip_processor 中的常驻 MBD 进程（它们会持续占用内存）
        try:
            from strip_processor import shutdown_mbd_procs
            shutdown_mbd_procs()
        except Exception:
            pass
        gc.collect()
        # Windows: 尝试将物理内存归还给 OS（等效于 MemReduct 的清理效果）
        if sys.platform == 'win32':
            try:
                import ctypes
                ctypes.windll.psapi.EmptyWorkingSet(ctypes.windll.kernel32.GetCurrentProcess())
            except Exception:
                pass

    def window_close(self):
        # [已移除] 不再检测是否正在打印 MKPS* GCode，也不再弹窗询问是否最小化到托盘
        # 原因：不再需要后台常驻监控 (fluidd_tray_monitor)
        # try:
        #     status = self.check_printer_printing()
        #     if status.get('printing'):
        #         filename = status.get('filename') or ''
        #         can_minimize = filename.upper().startswith('MKPS')
        #         if self.window:
        #             js_arg = 'true' if can_minimize else 'false'
        #             js = f'window.showCloseTrayDialog && window.showCloseTrayDialog({js_arg})'
        #             self.window.evaluate_js(js)
        #         return
        # except Exception as e:
        #     print(f'[关闭] 打印状态检测失败: {e}')

        self._do_destroy()

    # [已移除] 托盘关闭弹窗回调，不再需要后台常驻监控 (fluidd_tray_monitor)
    # def tray_confirm_close(self, action):
    #     """托盘关闭弹窗回调：minimize=最小化到托盘, exit=终止打印并退出"""
    #     if action == 'minimize':
    #         if self.window:
    #             try:
    #                 self.window.hide()
    #             except Exception as e:
    #                 print(f'[关闭] 隐藏窗口失败: {e}')
    #     elif action == 'exit':
    #         try:
    #             settings = self.load_printer_settings()
    #             if settings.get('success'):
    #                 s = settings.get('settings', {})
    #                 addr = (s.get('printerAddress') or '').strip()
    #                 if addr:
    #                     import requests
    #                     requests.post(f'http://{addr}:7125/printer/print/cancel', timeout=5)
    #                     print('[关闭] 已发送取消打印指令')
    #         except Exception as e:
    #             print(f'[关闭] 取消打印失败: {e}')
    #         self._do_destroy()

    def _do_destroy(self):
        # 关闭须幂等：多次点击关闭按钮 / closing 事件 / JS 触发可能并发进入，
        # 对已销毁或正在销毁的 WebView2 窗口重复调用 destroy() 会抛出 .NET 异常。
        with self._destroy_lock:
            if self._destroy_started:
                return
            self._destroy_started = True
        self._kill_slice_proc()
        if self.window:
            try:
                self.window.destroy()
            except Exception:
                # 窗口可能已在 closing 事件里被销毁，点关闭后 destroy 抛异常属正常
                pass

    def _get_window_handle(self):
        """获取窗口句柄"""
        if self._hwnd:
            return self._hwnd

        try:
            import ctypes
            from ctypes import wintypes

            # 尝试获取 pywebview 窗口的句柄
            if hasattr(self.window, '_hwnd') and self.window._hwnd:
                self._hwnd = self.window._hwnd
                return self._hwnd

            # 使用 ctypes EnumWindows 查找
            EnumWindows = ctypes.windll.user32.EnumWindows
            EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, ctypes.POINTER(ctypes.c_int))
            GetWindowText = ctypes.windll.user32.GetWindowTextW
            GetWindowTextLength = ctypes.windll.user32.GetWindowTextLengthW
            IsWindowVisible = ctypes.windll.user32.IsWindowVisible

            results = []

            def foreach_window(hwnd, lParam):
                if IsWindowVisible(hwnd):
                    length = GetWindowTextLength(hwnd)
                    buff = ctypes.create_unicode_buffer(length + 1)
                    GetWindowText(hwnd, buff, length + 1)
                    if buff.value == 'MKPSpectrum - 3D热床预览':
                        results.append(hwnd)
                return True

            EnumWindows(EnumWindowsProc(foreach_window), 0)

            if results:
                self._hwnd = results[0]
                return self._hwnd
        except Exception as e:
            print(f"Error getting window handle: {e}")

        return None

    def start_drag(self, x, y):
        """开始拖动窗口 - 使用手动跟踪方式"""
        if self.window and sys.platform == 'win32':
            try:
                import ctypes
                from ctypes import wintypes
                import threading
                import time

                hwnd = self._get_window_handle()

                if hwnd:
                    user32 = ctypes.windll.user32

                    # 获取当前鼠标位置
                    class POINT(ctypes.Structure):
                        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

                    pt = POINT()
                    user32.GetCursorPos(ctypes.byref(pt))

                    # 获取当前窗口位置
                    class RECT(ctypes.Structure):
                        _fields_ = [
                            ('left', ctypes.c_long),
                            ('top', ctypes.c_long),
                            ('right', ctypes.c_long),
                            ('bottom', ctypes.c_long)
                        ]

                    rect = RECT()
                    user32.GetWindowRect(hwnd, ctypes.byref(rect))

                    # 计算偏移
                    offset_x = pt.x - rect.left
                    offset_y = pt.y - rect.top

                    # 标记拖动开始
                    self._is_dragging = True

                    # 设置鼠标捕获到窗口
                    user32.SetCapture(hwnd)

                    def drag_loop():
                        loop_count = 0
                        while self._is_dragging and loop_count < 1000:  # 最多10秒防止无限循环
                            loop_count += 1
                            try:
                                # 获取当前鼠标位置
                                user32.GetCursorPos(ctypes.byref(pt))

                                # 计算新窗口位置
                                new_x = pt.x - offset_x
                                new_y = pt.y - offset_y

                                # 移动窗口 - SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
                                user32.SetWindowPos(hwnd, 0, new_x, new_y, 0, 0, 0x0001 | 0x0004 | 0x0010)

                                # 检查鼠标左键是否释放
                                key_state = user32.GetAsyncKeyState(0x01)  # VK_LBUTTON
                                if (key_state & 0x8000) == 0:
                                    self._is_dragging = False

                                time.sleep(0.005)  # 5ms 刷新率
                            except Exception as e:
                                print(f"Drag loop error: {e}")
                                self._is_dragging = False

                        # 释放鼠标捕获
                        try:
                            user32.ReleaseCapture()
                        except:
                            pass

                    # 在新线程中运行拖动循环
                    drag_thread = threading.Thread(target=drag_loop)
                    drag_thread.daemon = True
                    drag_thread.start()

                    return {"success": True, "method": "manual_track"}
            except Exception as e:
                print(f"Drag error: {e}")
                import traceback
                traceback.print_exc()

        return {"success": False, "error": "Could not initiate drag"}

    def open_file_dialog(self, file_types=None):
        try:
            if self.window is None:
                print("错误: window 未设置")
                return None
            result = self.window.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=False,
                file_types=file_types or ['3D Models (*.obj;*.stl;*.gltf;*.glb;*.fbx)', 'All files (*.*)']
            )
            if result and len(result) > 0:
                file_path = result[0]
                self.last_obj_dir = os.path.dirname(file_path)
                return {
                    'path': file_path,
                    'name': os.path.basename(file_path),
                    'dir': self.last_obj_dir
                }
            return None
        except Exception as e:
            print(f"打开文件对话框失败: {e}")
            traceback.print_exc()
            return None

    def save_text_file_dialog(self, content, default_name='toolpath.gcode', file_types=None):
        """保存文本文件（刀路 G-code 等），弹出系统另存为对话框。"""
        try:
            if self.window is None:
                return {'success': False, 'error': 'window 未设置'}
            if isinstance(file_types, str):
                file_types = [file_types]
            result = self.window.create_file_dialog(
                webview.SAVE_DIALOG,
                save_filename=default_name or 'toolpath.gcode',
                file_types=file_types or ['G-code (*.gcode;*.nc;*.tap)', 'All files (*.*)']
            )
            if not result:
                return {'success': False, 'cancelled': True}
            file_path = result[0] if isinstance(result, (list, tuple)) else result
            if not file_path:
                return {'success': False, 'cancelled': True}
            with open(file_path, 'w', encoding='utf-8', newline='\n') as f:
                f.write(content)
            return {'success': True, 'path': file_path}
        except Exception as e:
            print(f'保存文本文件失败: {e}')
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def load_model(self, file_info):
        try:
            print(f"load_model 被调用, file_info 类型: {type(file_info)}")

            if isinstance(file_info, str):
                import json
                try:
                    file_info = json.loads(file_info)
                except json.JSONDecodeError:
                    print(f"JSON解析失败: {file_info}")
                    return {'success': False, 'error': '参数格式错误'}

            if not isinstance(file_info, dict):
                print(f"错误: file_info 不是字典, 而是 {type(file_info)}")
                return {'success': False, 'error': f'参数类型错误: {type(file_info)}'}

            file_path = file_info.get('path')
            print(f"文件路径: {file_path}")

            if not file_path:
                return {'success': False, 'error': '文件路径为空'}
            if not os.path.exists(file_path):
                return {'success': False, 'error': f'文件不存在: {file_path}'}

            self.last_obj_dir = os.path.dirname(file_path)
            ext = os.path.splitext(file_path)[1].lower()
            print(f"文件扩展名: {ext}")

            if ext == '.stl':
                return self._load_stl(file_path)
            elif ext == '.obj':
                return self._load_obj(file_path)
            elif ext in ['.gltf', '.glb']:
                return self._load_gltf(file_path)
            elif ext == '.fbx':
                return self._load_fbx(file_path)
            else:
                return {'success': False, 'error': f'不支持的文件格式: {ext}'}
        except Exception as e:
            print(f"load_model 异常: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def _read_file_base64(self, file_path):
        with open(file_path, 'rb') as f:
            data = f.read()
        mime = mimetypes.guess_type(file_path)[0] or 'application/octet-stream'
        b64 = base64.b64encode(data).decode('utf-8')
        return f'data:{mime};base64,{b64}'

    def load_model_by_path(self, file_path):
        """通过文件路径直接加载模型（用于从磁盘重新加载）"""
        return self.load_model({'path': file_path})

    def get_calibration_model_path(self):
        """返回校准模型 GLB 文件的绝对路径（兼容开发环境和 PyInstaller 打包）"""
        if getattr(sys, 'frozen', False):
            return os.path.join(sys._MEIPASS, 'calibe.glb')
        else:
            return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'calibe.glb')

    def _load_stl(self, file_path):
        return {
            'success': True,
            'type': 'stl',
            'data': self._read_file_base64(file_path)
        }

    def _load_gltf(self, file_path):
        if str(file_path).lower().endswith('.gltf'):
            try:
                import json as _json
                import mimetypes as _mimetypes
                file_path = str(file_path)
                base_dir = os.path.dirname(file_path)
                with open(file_path, 'r', encoding='utf-8') as f:
                    gltf = _json.load(f)

                def _inline_uri(uri):
                    if not uri or uri.startswith('data:') or '://' in uri:
                        return uri
                    dep_path = os.path.normpath(os.path.join(base_dir, uri.replace('/', os.sep)))
                    if not os.path.exists(dep_path):
                        return uri
                    mime = _mimetypes.guess_type(dep_path)[0] or 'application/octet-stream'
                    with open(dep_path, 'rb') as df:
                        raw = base64.b64encode(df.read()).decode('utf-8')
                    return f'data:{mime};base64,{raw}'

                for buf in gltf.get('buffers', []) or []:
                    if isinstance(buf, dict) and 'uri' in buf:
                        buf['uri'] = _inline_uri(buf.get('uri'))
                for img in gltf.get('images', []) or []:
                    if isinstance(img, dict) and 'uri' in img:
                        img['uri'] = _inline_uri(img.get('uri'))

                payload = _json.dumps(gltf, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
                b64 = base64.b64encode(payload).decode('utf-8')
                return {
                    'success': True,
                    'type': 'gltf',
                    'data': f'data:model/gltf+json;base64,{b64}'
                }
            except Exception as e:
                print(f"内联 GLTF 资源失败，回退原文件: {e}")
        return {
            'success': True,
            'type': 'gltf',
            'data': self._read_file_base64(file_path)
        }

    def _parse_gltf_resources(self, gltf_path):
        resources = set()
        try:
            import json as _json
            with open(gltf_path, 'r', encoding='utf-8') as f:
                gltf = _json.load(f)
            for item in (gltf.get('buffers', []) or []) + (gltf.get('images', []) or []):
                uri = item.get('uri') if isinstance(item, dict) else None
                if not uri or uri.startswith('data:') or '://' in uri:
                    continue
                norm = uri.replace('\\', '/').lstrip('/')
                if '..' not in norm.split('/'):
                    resources.add(norm)
        except Exception as e:
            print(f"解析 GLTF 资源失败: {e}")
        return resources

    def _load_obj(self, file_path):
        file_path = str(file_path)
        obj_data = self._read_file_base64(file_path)
        result = {
            'success': True,
            'type': 'obj',
            'obj': obj_data,
            'mtl': None,
            'textures': {}
        }

        mtl_path = file_path.replace('.obj', '.mtl')
        if os.path.exists(mtl_path):
            result['mtl'] = self._read_file_base64(mtl_path)
            texture_files = self._parse_mtl_textures(mtl_path)
            # 贴图文件与 MTL 同目录
            tex_base = os.path.dirname(mtl_path)
            for tex_name in texture_files:
                tex_path = os.path.join(tex_base, tex_name)
                if os.path.exists(tex_path):
                    result['textures'][tex_name] = self._read_file_base64(tex_path)

        return result

    def _load_fbx(self, file_path):
        return {
            'success': True,
            'type': 'fbx',
            'data': self._read_file_base64(file_path)
        }

    def _parse_mtl_textures(self, mtl_path):
        textures = set()
        try:
            with open(mtl_path, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    line = line.strip()
                    if line.startswith('map_Kd ') or line.startswith('map_Ka ') or \
                       line.startswith('map_Ks ') or line.startswith('map_Bump ') or \
                       line.startswith('bump ') or line.startswith('map_d '):
                        parts = line.split()
                        if len(parts) >= 2:
                            tex_name = parts[-1].strip()
                            if tex_name:
                                textures.add(tex_name)
        except Exception as e:
            print(f"解析MTL失败: {e}")
        return textures

    def _get_settings_path(self):
        """获取软件设置文件路径: Documents/MKPSpectrum/settings.json"""
        docs_dir = Path.home() / 'Documents' / 'MKPSpectrum'
        docs_dir.mkdir(parents=True, exist_ok=True)
        return str(docs_dir / 'settings.json')

    def _get_printer_settings_path(self):
        """获取打印机设置文件路径: Documents/MKPSpectrum/printer_settings.json"""
        docs_dir = Path.home() / 'Documents' / 'MKPSpectrum'
        docs_dir.mkdir(parents=True, exist_ok=True)
        return str(docs_dir / 'printer_settings.json')

    def _get_print_settings_dir(self):
        """获取喷墨配置文件夹路径: Documents/MKPSpectrum/Printsetting/"""
        docs_dir = Path.home() / 'Documents' / 'MKPSpectrum' / 'Printsetting'
        docs_dir.mkdir(parents=True, exist_ok=True)
        return str(docs_dir)

    def list_print_settings(self):
        """列出所有喷墨配置文件，若无则自动创建默认"""
        try:
            self.ensure_default_config()
            settings_dir = self._get_print_settings_dir()
            files = []
            for fname in sorted(os.listdir(settings_dir)):
                if fname.lower().endswith('.json'):
                    name = os.path.splitext(fname)[0]
                    fpath = os.path.join(settings_dir, fname)
                    mtime = os.path.getmtime(fpath)
                    files.append({'name': name, 'mtime': mtime})
            return {'success': True, 'files': files}
        except Exception as e:
            print(f"列出喷墨配置失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e), 'files': []}

    def save_print_setting(self, name, data_str):
        """保存喷墨配置文件；保存即视为“当前配置”，后续切片立刻用它。"""
        try:
            settings_dir = self._get_print_settings_dir()
            data = json.loads(data_str) if isinstance(data_str, str) else data_str
            fpath = os.path.join(settings_dir, name + '.json')
            with open(fpath, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            self._current_inkjet_config = name
            print(f"喷墨配置已保存(并设为当前): {fpath}")
            return {'success': True}
        except Exception as e:
            print(f"保存喷墨配置失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def save_config_inkjet_macros(self, name, macros_str):
        """Only update the four inkjet macros of one config; read-modify-write."""
        try:
            if not name:
                return {'success': False, 'error': 'no config name'}
            macros = json.loads(macros_str) if isinstance(macros_str, str) else macros_str
            settings_dir = self._get_print_settings_dir()
            fpath = os.path.join(settings_dir, name + '.json')
            if not os.path.exists(fpath):
                return {'success': False, 'error': 'config not found'}
            data = {}
            with open(fpath, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
            ij = data.get('inkjet')
            if not isinstance(ij, dict):
                ij = {}
            mapping = {
                'steelbrush_grab_macro': 'brushGrab',
                'steelbrush_release_macro': 'brushRelease',
                'grab_macro': 'headGrab',
                'release_macro': 'headRelease',
            }
            for key, src in mapping.items():
                val = (macros.get(src) or '').strip()
                if val:
                    ij[key] = val
            data['inkjet'] = ij
            with open(fpath, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            print('inkjet macros saved: ' + fpath)
            return {'success': True, 'path': fpath}
        except Exception as e:
            print('save inkjet macros failed: ' + str(e))
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def load_print_setting(self, name):
        """加载喷墨配置文件"""
        try:
            settings_dir = self._get_print_settings_dir()
            fpath = os.path.join(settings_dir, name + '.json')
            if not os.path.exists(fpath):
                return {'success': False, 'error': '文件不存在'}
            with open(fpath, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self._current_inkjet_config = name  # 记住当前配置
            return {'success': True, 'data': data}
        except Exception as e:
            print(f"加载喷墨配置失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def _get_current_macros(self):
        """从当前喷墨配置读取取得/放回宏"""
        name = getattr(self, '_current_inkjet_config', None)
        if not name:
            return ('GRAB_INKJET_HEAD', 'RELEASE_INKJET_HEAD')
        try:
            data = self.load_print_setting(name)
            if data.get('success') and data.get('data', {}).get('inkjet'):
                ij = data['data']['inkjet']
                return (
                    ij.get('grab_macro') or 'GRAB_INKJET_HEAD',
                    ij.get('release_macro') or 'RELEASE_INKJET_HEAD',
                )
        except Exception:
            pass
        return ('GRAB_INKJET_HEAD', 'RELEASE_INKJET_HEAD')

    def get_postprocess_command(self, config_name):
        """获取后处理命令字符串，格式: "完整路径" --Config "xxx.json" --Gcode"""
        return self.get_gcode_generator_path(config_name)

    def save_settings(self, settings_str):
        """保存用户设置到文件（合并模式：只更新传入的字段，保留已有设置）"""
        try:
            new_settings = json.loads(settings_str) if isinstance(settings_str, str) else settings_str
            path = self._get_settings_path()

            # 合并：先读取已有设置，再用新值覆盖
            existing = {}
            if os.path.exists(path):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        existing = json.load(f)
                except (json.JSONDecodeError, IOError):
                    existing = {}

            merged = {**existing, **new_settings}
            merged.pop('headAddress', None)

            with open(path, 'w', encoding='utf-8') as f:
                json.dump(merged, f, indent=2, ensure_ascii=False)
            print(f"设置已保存到: {path}")
            return {'success': True}
        except Exception as e:
            print(f"保存设置失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def load_settings(self):
        """从文件加载软件设置"""
        try:
            path = self._get_settings_path()
            def _installer_default_language():
                if sys.platform != 'win32':
                    return 'zh-CN'
                try:
                    import winreg
                    with winreg.OpenKey(
                        winreg.HKEY_LOCAL_MACHINE,
                        r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MKPSpectrum"
                    ) as key:
                        value, _ = winreg.QueryValueEx(key, "NSIS:Language")
                    return 'en-US' if str(value) == '1033' else 'zh-CN'
                except Exception:
                    return 'zh-CN'

            if not os.path.exists(path):
                print(f"设置文件不存在，使用默认值: {path}")
                return {
                    'success': True,
                    'settings': {
                        'maxHistory': 20,
                        'showGrid': True,
                        'gridTheme': 'dark',
                        'gridSize': 10,
                        'cameraMode': 'perspective',
                        'orcaSlicerPath': '',
                        'snapmakerOrcaPath': '',
                        'gcodeSlicerType': 'orcaslicer',
                        'textureResolution': 1024,
                        'language': _installer_default_language()
                    }
                }
            with open(path, 'r', encoding='utf-8') as f:
                settings = json.load(f)
            settings.setdefault('language', _installer_default_language())
            print(f"设置已从 {path} 加载")
            return {'success': True, 'settings': settings}
        except Exception as e:
            print(f"加载设置失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e), 'settings': None}

    def get_initial_language(self):
        """Return the language to use before the first UI paint."""
        result = self.load_settings()
        if result.get('success') and result.get('settings'):
            return {'success': True, 'language': result['settings'].get('language', 'zh-CN')}
        return {'success': False, 'language': 'zh-CN', 'error': result.get('error', '')}

    def load_printer_settings(self):
        """从 Documents/MKPSpectrum/printer_settings.json 加载打印机设置"""
        try:
            path = self._get_printer_settings_path()
            if not os.path.exists(path):
                print(f"打印机设置文件不存在，使用默认值: {path}")
                return {
                    'success': True,
                    'settings': {
                        'bedSize': {'x': 270, 'y': 270, 'z': 270},
                        'printerAddress': '',
                        'sshHostKeyFingerprint': '',
                        'inkjetRange': {'xMin': 10, 'xMax': 260, 'yMin': 70, 'yMax': 250}
                    }
                }
            with open(path, 'r', encoding='utf-8') as f:
                settings = json.load(f)
            settings.setdefault('inkjetRange', {'xMin': 10, 'xMax': 260, 'yMin': 70, 'yMax': 250})
            print(f"打印机设置已从 {path} 加载")
            return {'success': True, 'settings': settings}
        except Exception as e:
            print(f"加载打印机设置失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e), 'settings': None}

    def save_printer_settings(self, settings_str):
        """保存打印机设置到文件（合并模式）"""
        try:
            new_settings = json.loads(settings_str) if isinstance(settings_str, str) else settings_str
            inkjet_range = new_settings.get('inkjetRange')
            if inkjet_range is not None:
                vals = {k: float(inkjet_range[k]) for k in ('xMin', 'xMax', 'yMin', 'yMax')}
                if not all(math.isfinite(v) for v in vals.values()):
                    raise ValueError('喷墨范围必须是有限数值')
                if vals['xMin'] >= vals['xMax'] or vals['yMin'] >= vals['yMax']:
                    raise ValueError('喷墨范围最小值必须小于最大值')
                new_settings['inkjetRange'] = vals
            path = self._get_printer_settings_path()

            existing = {}
            if os.path.exists(path):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        existing = json.load(f)
                except (json.JSONDecodeError, IOError):
                    existing = {}

            merged = {**existing, **new_settings}

            with open(path, 'w', encoding='utf-8') as f:
                json.dump(merged, f, indent=2, ensure_ascii=False)
            print(f"打印机设置已保存到: {path}")
            return {'success': True}
        except Exception as e:
            print(f"保存打印机设置失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def export_model_files(self, file_path):
        """导出模型文件到目标文件夹（支持 OBJ/GLB/GLTF）"""
        try:
            if not file_path or not os.path.exists(file_path):
                return {'success': False, 'error': '文件不存在'}

            if self.window is None:
                return {'success': False, 'error': '窗口未初始化'}

            # 打开文件夹选择对话框
            folder = self.window.create_file_dialog(
                webview.FOLDER_DIALOG,
                directory=self.last_obj_dir or os.path.dirname(file_path)
            )
            if not folder:
                return {'success': False, 'error': '未选择文件夹'}

            target_dir = folder[0] if isinstance(folder, (list, tuple)) else folder
            source_dir = os.path.dirname(file_path)

            import shutil

            ext = os.path.splitext(file_path)[1].lower()

            # GLB / GLTF：直接复制单个文件
            if ext in ['.glb', '.gltf']:
                obj_name = os.path.basename(file_path)
                shutil.copy2(file_path, os.path.join(target_dir, obj_name))
            else:
                # 复制 OBJ 文件
                obj_name = os.path.basename(file_path)
                shutil.copy2(file_path, os.path.join(target_dir, obj_name))

                # 复制 MTL 文件
                mtl_path = file_path.replace('.obj', '.mtl')
                if os.path.exists(mtl_path):
                    shutil.copy2(mtl_path, os.path.join(target_dir, os.path.basename(mtl_path)))
                    # 复制纹理文件
                    texture_files = self._parse_mtl_textures(mtl_path)
                    for tex_name in texture_files:
                        tex_path = os.path.join(source_dir, tex_name)
                        if os.path.exists(tex_path):
                            shutil.copy2(tex_path, os.path.join(target_dir, tex_name))

            print(f"模型文件已导出到: {target_dir}")
            return {'success': True, 'path': target_dir}
        except Exception as e:
            print(f"导出模型失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def save_mkp_project(self, project_json_str, save_path=None, default_name=None):
        """保存MKP项目文件（ZIP格式：model/ + position + tex/）
        
        如果 save_path 已提供则直接保存，否则弹出保存对话框。
        default_name 用于未保存时自定义对话框默认文件名。
        """
        import json
        import zipfile
        from datetime import datetime

        try:
            project = json.loads(project_json_str) if isinstance(project_json_str, str) else project_json_str

            # 诊断：dump 前端传来的 models 数据（不含大字段）
            for i, m in enumerate(project.get('models', [])):
                print(f"  [save_mkp] 前端传入 model[{i}]: name={m.get('name')}, scale={m.get('scale')}, pos={m.get('position')}, rot={m.get('rotation')}, filePath={m.get('filePath')}")

            if self.window is None:
                return {'success': False, 'error': '窗口未初始化'}

            if save_path:
                # 已有路径，直接保存
                target_path = save_path
            else:
                # 确定默认文件名
                if default_name:
                    fn = f'{default_name}.mkp'
                else:
                    fn = f'project_{datetime.now().strftime("%Y%m%d")}.mkp'
                # 打开保存对话框
                save_path = self.window.create_file_dialog(
                    webview.SAVE_DIALOG,
                    save_filename=fn,
                    file_types=['MKP Project (*.mkp)', 'All files (*.*)']
                )
                if not save_path:
                    return {'success': False, 'error': '未选择保存路径'}

                target_path = save_path[0] if isinstance(save_path, (list, tuple)) else save_path

            if not target_path.endswith('.mkp'):
                target_path += '.mkp'

            model_archive_paths = {}

            with zipfile.ZipFile(target_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                # 添加模型文件到 model/ 目录
                for i, model in enumerate(project.get('models', [])):
                    file_path = model.get('filePath')
                    if file_path and os.path.exists(file_path):
                        model_key = str(model.get('id') if model.get('id') is not None else i)
                        safe_key = ''.join(c if c.isalnum() or c in ('-', '_') else '_' for c in model_key) or str(i)
                        model_subdir = f'model_{safe_key}_{i}'
                        ext = os.path.splitext(file_path)[1].lower()
                        # 复制 GLB / GLTF 文件
                        if ext in ['.glb', '.gltf']:
                            arcname = f'model/{model_subdir}/{os.path.basename(file_path)}'
                            zf.write(file_path, arcname)
                            model_archive_paths[model_key] = f'{model_subdir}/{os.path.basename(file_path)}'
                            if ext == '.gltf':
                                source_dir = os.path.dirname(file_path)
                                for res_name in self._parse_gltf_resources(file_path):
                                    res_path = os.path.join(source_dir, res_name)
                                    if os.path.exists(res_path):
                                        zf.write(res_path, f'model/{model_subdir}/{res_name}')
                        # 复制 OBJ 文件 + MTL + 贴图
                        elif ext == '.obj':
                            obj_name = os.path.basename(file_path)
                            zf.write(file_path, f'model/{model_subdir}/{obj_name}')
                            model_archive_paths[model_key] = f'{model_subdir}/{obj_name}'

                            # 复制关联的 MTL 文件
                            mtl_path = os.path.splitext(file_path)[0] + '.mtl'
                            if os.path.exists(mtl_path):
                                zf.write(mtl_path, f'model/{model_subdir}/{os.path.basename(mtl_path)}')
                                # 复制纹理文件
                                source_dir = os.path.dirname(file_path)
                                texture_files = self._parse_mtl_textures(mtl_path)
                                for tex_name in texture_files:
                                    tex_path = os.path.join(source_dir, tex_name)
                                    if os.path.exists(tex_path):
                                        tex_arc = tex_name.replace('\\', '/').lstrip('/')
                                        if '..' not in tex_arc.split('/'):
                                            zf.write(tex_path, f'model/{model_subdir}/{tex_arc}')

                # 添加 position 文件（不包含 filePath 等路径信息）
                position_data = {
                    'version': project.get('version', '1.0'),
                    'timestamp': project.get('timestamp', ''),
                    'bedSize': project.get('bedSize', {}),
                    'gridSize': project.get('gridSize', 10),
                    'showGrid': project.get('showGrid', True),
                    'plates': project.get('plates', []),
                    'currentPlateId': project.get('currentPlateId'),
                    'models': []
                }
                for model in project.get('models', []):
                    model_key = str(model.get('id')) if model.get('id') is not None else None
                    model_scale = model.get('scale')
                    print(f"  [save_mkp] 写入模型: name={model.get('name')}, scale={model_scale}, pos={model.get('position')}")
                    position_data['models'].append({
                        'id': model.get('id'),
                        'name': model.get('name'),
                        'position': model.get('position'),
                        'rotation': model.get('rotation'),
                        'scale': model_scale,
                        'plateId': model.get('plateId'),
                        'assetMode': model.get('assetMode'),
                        'modelFile': model_archive_paths.get(model_key)
                    })
                print(f"  [save_mkp] position_data.models 完整内容: {json.dumps(position_data['models'], indent=2, ensure_ascii=False)}")
                zf.writestr('position', json.dumps(position_data, indent=2, ensure_ascii=False))

                # 创建 tex/ 空文件夹
                zf.writestr('tex/', '')

            print(f"MKP项目已保存到: {target_path}")
            return {'success': True, 'path': target_path}
        except Exception as e:
            print(f"保存MKP项目失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def open_mkp_project(self):
        """打开MKP项目文件（从ZIP提取并加载模型）"""
        import json
        import zipfile
        import tempfile
        import shutil

        try:
            if self.window is None:
                return {'success': False, 'error': '窗口未初始化'}

            # 打开文件对话框选择 .mkp 文件
            result = self.window.create_file_dialog(
                webview.OPEN_DIALOG,
                file_types=['MKP Project (*.mkp)', 'All files (*.*)']
            )
            if not result:
                return None

            mkp_path = result[0] if isinstance(result, (list, tuple)) else result

            # 创建临时目录用于提取
            extract_dir = tempfile.mkdtemp(prefix='mkp_')

            with zipfile.ZipFile(mkp_path, 'r') as zf:
                zf.extractall(extract_dir)

            # 读取 position 文件
            position_path = os.path.join(extract_dir, 'position')
            if not os.path.exists(position_path):
                shutil.rmtree(extract_dir, ignore_errors=True)
                return {'success': False, 'error': '无效的MKP文件：缺少 position 文件'}

            with open(position_path, 'r', encoding='utf-8') as f:
                project = json.load(f)

            # 从 model/ 目录加载模型
            model_dir = os.path.join(extract_dir, 'model')
            if os.path.exists(model_dir):
                print(f"  [load_mkp] model/ 目录内容: {os.listdir(model_dir)}")
                for model in project.get('models', []):
                    model_name = (model.get('name') or '')
                    print(f"  [load_mkp] 加载模型: '{model_name}', scale={model.get('scale')}")
                    # 找到对应的模型文件
                    obj_file = None
                    file_ext = None
                    model_file = model.get('modelFile')
                    if model_file:
                        candidate = os.path.normpath(os.path.join(model_dir, model_file))
                        model_root = os.path.abspath(model_dir)
                        if os.path.abspath(candidate).startswith(model_root) and os.path.exists(candidate):
                            obj_file = os.path.relpath(candidate, model_dir)
                            file_ext = os.path.splitext(candidate)[1].lower()
                    for fname in os.listdir(model_dir):
                        if obj_file:
                            break
                        fl = fname.lower()
                        if fl.endswith(('.obj', '.glb', '.gltf')):
                            base = os.path.splitext(fname)[0]
                            # 匹配：模型名 或 模型名+后缀
                            if base == model_name or model_name.startswith(base):
                                obj_file = fname
                                file_ext = os.path.splitext(fname)[1].lower()
                                break
                    if not obj_file:
                        print(f"  [load_mkp]   -> 未找到匹配的模型文件，跳过")
                        continue

                    obj_path = os.path.join(model_dir, obj_file)
                    print(f"  [load_mkp]   -> 匹配到: {obj_file}")
                    if file_ext in ['.glb', '.gltf']:
                        gltf_data = self._load_gltf(obj_path)
                        model['_modelData'] = {
                            'type': 'gltf',
                            'gltf': gltf_data.get('data') if gltf_data and gltf_data.get('success') else self._read_file_base64(obj_path)
                        }
                        model['_modelFilePath'] = obj_path
                        print(f"  [load_mkp]   -> GLTF _modelData 已设置")
                    else:
                        # 用 _load_obj 加载模型数据
                        model_data = self._load_obj(obj_path)
                        if model_data and model_data.get('success'):
                            model['_modelData'] = model_data
                            model['_modelFilePath'] = obj_path
                            print(f"  [load_mkp]   -> OBJ _modelData 已设置, obj长度={len(model_data.get('obj','') or '')}")
                        else:
                            print(f"  [load_mkp]   -> _load_obj 失败")

            # 记录临时目录和源文件路径
            project['_extractDir'] = extract_dir
            project['_mkpPath'] = mkp_path

            return {'success': True, 'project': project}
        except Exception as e:
            print(f"打开MKP项目失败: {e}")
            traceback.print_exc()
            # 清理临时目录
            try:
                shutil.rmtree(extract_dir, ignore_errors=True)
            except:
                pass
            return {'success': False, 'error': str(e)}

    def _extract_params_via_subprocess(self, gcode_path):
        """直接导入 GCodeGenerator 提取参数，返回 info dict"""
        import json as _json
        from GCodeGenerator import extract_gcode_params as _extract_params, estimate_print_time, params_to_json
        params = _extract_params(gcode_path)
        est = estimate_print_time(params)
        return _json.loads(params_to_json(params, est))

    def load_gcode_file(self, file_path):
        """从文件读取 GCode 内容，提取参数，存入内存并返回"""
        try:
            if not file_path or not os.path.exists(file_path):
                return {'success': False, 'error': '文件不存在'}
            if not file_path.lower().endswith('.gcode'):
                return {'success': False, 'error': '不是 .gcode 文件'}

            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                gcode = f.read()

            # 存入内存
            self._loaded_gcode_text = gcode
            self._loaded_gcode_path = file_path

            # 同步到切片状态，供 upload_gcode_to_printer 读取
            with self._slice_lock:
                self._slice_status['gcode_path'] = file_path

            # 通过子进程提取参数（避免主进程卡顿）
            import json as _json
            try:
                info = self._extract_params_via_subprocess(file_path)
                # 缓存 GCodeGenerator.estimate_print_time 所需的关键参数
                self._gcode_params = {
                    'inner_wall_speed': info.get('inner_wall_speed', 300),
                    'outer_wall_speed': info.get('outer_wall_speed', 200),
                    'total_print_distance': info.get('total_print_distance', 0),
                    'total_travel_distance': info.get('total_travel_distance', 0),
                    'travel_speed': info.get('travel_speed', 500),
                    'total_layers': info.get('total_layers', 0),
                    'layer_height': info.get('layer_height', 0.2),
                    'first_layer_height': info.get('first_layer_height', 0),
                    'travel_accel': info.get('travel_accel', 10000),
                    'total_e_distance': info.get('total_e_distance', 0),
                }
                self._gcode_info = info
                extra = {
                    'name': os.path.basename(file_path),
                    'path': file_path,
                    'size_bytes': len(gcode),
                }
                info.update(extra)
                return {'success': True, 'gcode': gcode, 'info': info}
            except Exception as e:
                # 参数提取失败不影响 gcode 加载
                print(f'提取 GCode 参数失败: {e}')
                self._gcode_params = None
                self._gcode_info = None
                return {
                    'success': True,
                    'gcode': gcode,
                    'info': {
                        'name': os.path.basename(file_path),
                        'path': file_path,
                        'size_bytes': len(gcode),
                    }
                }
        except Exception as e:
            print(f"读取GCode文件失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def get_gcode_info(self):
        """返回当前已加载的 GCode 信息（不导入任何模块）"""
        if self._loaded_gcode_text is None:
            return {'success': True, 'loaded': False}
        info = {
            'success': True,
            'loaded': True,
            'name': os.path.basename(self._loaded_gcode_path) if self._loaded_gcode_path else '',
            'path': self._loaded_gcode_path or '',
            'size_bytes': len(self._loaded_gcode_text),
        }
        if self._gcode_info:
            info.update(self._gcode_info)
        return info

    def get_gcode_generator_path(self, config_name="MKP standard"):
        """返回完整的后处理命令，包含 --Config 和 --Gcode"""
        if getattr(sys, 'frozen', False):
            exe_path = sys.executable
        else:
            exe_path = os.path.abspath(__file__)
        # 传完整配置文件路径（避免名称含空格被命令行拆散）
        settings_dir = self._get_print_settings_dir()
        config_path = os.path.join(settings_dir, config_name + '.json')
        if not os.path.exists(config_path):
            # 确保默认配置存在
            config_path = self.ensure_default_config()
        command = '"{}" --Config "{}" --Gcode'.format(exe_path, config_path)
        return {'success': True, 'command': command}

    def write_pending_slice(self, obj_path, layer_height=0.2, resolution=4000, focus_mm=None,
                            wipe_tower=None):
        """在触发 OrcaSlicer 前写入待处理信息，供后台子进程读取。
        若传入 focus_mm（前端算好的模型聚焦区 + padding，OBJ 空间 mm），
        同时算出聚焦缩放指导并写入 slice_focus.json，供预览预放大使用。
        """
        try:
            from pathlib import Path
            pending_path = Path.home() / 'Documents' / 'MKPSpectrum' / 'pending_slice.json'
            pending_path.parent.mkdir(parents=True, exist_ok=True)
            # 同时删除旧的进度文件，确保新一轮切片从干净状态开始
            old_progress = Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_progress.json'
            if old_progress.exists():
                try:
                    old_progress.unlink()
                    print('[write_pending_slice] 已删除旧进度文件')
                except Exception:
                    pass
            # 若给了聚焦区，就当场由主进程据此算好聚焦指导并写完 JSON（不依赖子进程）
            if focus_mm:
                self._slice_focus_mm = focus_mm
                self._slice_focus_guide = self._compute_focus_guide(obj_path, focus_mm, resolution)
                self._save_focus_guide(self._slice_focus_guide)
                print(f'[write_pending_slice] 已写入聚焦指导: {self._slice_focus_guide}')
            if not isinstance(wipe_tower, dict):
                raise ValueError('前端未提供擦嘴塔位置')
            tower_x = float(wipe_tower['x'])
            tower_y = float(wipe_tower['y'])
            if not (math.isfinite(tower_x) and math.isfinite(tower_y)):
                raise ValueError('擦嘴塔坐标必须是有限数值')
            data = {
                'obj': obj_path,
                'layer_height': float(layer_height) if layer_height else 0.2,
                'resolution': int(resolution) if resolution else 4000,
                'wipe_tower': {'x': tower_x, 'y': tower_y},
            }
            with open(pending_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            return {'success': True}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def read_slice_progress(self):
        """读取后台子进程的切片进度"""
        try:
            from pathlib import Path
            progress_path = Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_progress.json'
            if progress_path.exists():
                with open(progress_path, 'r', encoding='utf-8') as f:
                    return {'success': True, 'progress': json.load(f)}
            return {'success': True, 'progress': None}
        except Exception as e:
            return {'success': False, 'error': str(e)}

    def ensure_default_config(self):
        """确保 MKP standard.json 存在，不存在则从 Gitee 自动下载"""
        import urllib.request
        settings_dir = self._get_print_settings_dir()
        fpath = os.path.join(settings_dir, 'MKP standard.json')
        if not os.path.exists(fpath):
            _url = 'https://gitee.com/Jhmodel/mkpspectrum/raw/master/CONF/MKP%20standard.json'
            print(f"[Config] MKP standard.json 不存在，正在从 Gitee 自动下载...")
            try:
                urllib.request.urlretrieve(_url, fpath)
                print(f"[Config] 下载成功: {fpath}")
                return {'success': True, 'created': True}
            except Exception as e:
                print(f"[Config] 自动下载失败: {e}")
                print("[Config] 将创建最小默认配置以继续运行")
                default_data = {
                    "inkjet": {
                        "offset": {"x": 0, "y": 0},
                        "step": 0.1,
                        "imageOffset": {"x": "---", "y": "---"},
                        "density": 0.5,
                        "speed": 50,
                        "grab_macro": "GRAB_INKJET_HEAD",
                        "release_macro": "RELEASE_INKJET_HEAD",
                        "drying": {"enabled": True, "speed": 20, "distance": 1, "tool": 0, "temperature": 300},
                        "cmy": {"c": 1.0, "m": 1.0, "y": 1.0, "saturation": 0.0, "brightness": 0.0}
                    }
                }
                with open(fpath, 'w', encoding='utf-8') as f:
                    json.dump(default_data, f, indent=2, ensure_ascii=False)
                print(f"自动创建最小默认配置: {fpath}")
            return {'success': True, 'created': True}
        return {'success': True, 'created': False}

    def extract_gcode_params(self, gcode_path, inkjet_speed=None):
        """通过子进程提取切片参数（空驶速度/加速度/层高等）"""
        try:
            if not os.path.exists(gcode_path):
                return {'success': False, 'error': 'GCode 文件不存在: {}'.format(gcode_path)}
            info = self._extract_params_via_subprocess(gcode_path)
            return {'success': True, 'params': info}
        except Exception as e:
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def parse_gcode_toolpath(self):
        """在 Python 侧解析已加载的 GCode 为工具路径层/段数据，
        避免 JS 主线程解析大文本导致 UI 卡顿。
        返回 {success, layers: [{z, segments: [{type, points: [[x,y,z],...], color}]}]}"""
        import json as _json
        gcode = self._loaded_gcode_text
        if not gcode:
            return {'success': True, 'layers': []}

        TYPE_MAP = {
            'inner wall': 'inner_wall',
            'outer wall': 'outer_wall',
            'overhang wall': 'inner_wall',
            'sparse infill': 'infill',
            'internal solid infill': 'solid',
            'bottom surface': 'solid',
            'top surface': 'solid',
            'gap fill': 'infill',
            'support': 'support',
            'support interface': 'support',
            'skirt': 'travel',
            'brim': 'outer_wall',
            'inkjet drying': 'drying',
        }
        COLOR_MAP = {
            'inner_wall': 0x4a9eff,
            'outer_wall': 0xff6b6b,
            'infill': 0x51cf66,
            'solid': 0xffd43b,
            'support': 0xcc9eff,
            'travel': 0x666666,
            'drying': 0xff9f43,
        }

        layers = []
        current_layer = None
        current_seg_type = 'travel'
        last_x = None
        last_y = None
        last_z = 0.0
        last_e = 0.0
        current_seg_points = []

        def flush_segment():
            nonlocal current_seg_points
            if len(current_seg_points) >= 2 and current_layer is not None:
                current_layer['segments'].append({
                    'type': current_seg_type,
                    'points': current_seg_points,
                    'color': COLOR_MAP.get(current_seg_type, COLOR_MAP['travel']),
                })
                current_seg_points = []

        def start_new_segment(seg_type):
            nonlocal current_seg_type, current_seg_points
            flush_segment()
            current_seg_type = seg_type
            if last_x is not None and last_y is not None:
                current_seg_points = [[last_x, last_y, last_z]]
            else:
                current_seg_points = []

        for line in gcode.split('\n'):
            line = line.strip()
            if not line or line.startswith(';'):
                m = re.match(r'^;LAYER_CHANGE', line, re.IGNORECASE)
                if m:
                    flush_segment()
                    current_layer = {'z': last_z, 'segments': []}
                    layers.append(current_layer)
                    current_seg_points = []
                    current_seg_type = 'travel'
                    last_e = 0.0
                m = re.match(r'^;TYPE:\s*(.+)', line, re.IGNORECASE)
                if m:
                    raw_type = m.group(1).strip().lower()
                    mapped = TYPE_MAP.get(raw_type, current_seg_type)
                    start_new_segment(mapped)
                m = re.match(r'^;Z:\s*([\d.]+)', line, re.IGNORECASE)
                if m and current_layer is not None:
                    current_layer['z'] = float(m.group(1))
                continue

            cmd_match = re.match(r'^(G[0-3])\s', line, re.IGNORECASE)
            if not cmd_match:
                continue
            cmd = cmd_match.group(1)

            x_val = None
            y_val = None
            z_val = None
            e_val = None
            i_val = None
            j_val = None

            for part in line.split():
                if part.startswith('X') or part.startswith('x'):
                    try: x_val = float(part[1:])
                    except: pass
                elif part.startswith('Y') or part.startswith('y'):
                    try: y_val = float(part[1:])
                    except: pass
                elif part.startswith('Z') or part.startswith('z'):
                    try: z_val = float(part[1:])
                    except: pass
                elif part.startswith('E') or part.startswith('e'):
                    try: e_val = float(part[1:])
                    except: pass
                elif part.startswith('I') or part.startswith('i'):
                    try: i_val = float(part[1:])
                    except: pass
                elif part.startswith('J') or part.startswith('j'):
                    try: j_val = float(part[1:])
                    except: pass

            if z_val is not None:
                last_z = z_val

            is_extrude = False
            if e_val is not None:
                if e_val > 0.0001:
                    is_extrude = True
                last_e = e_val

            if x_val is not None and y_val is not None:
                if not is_extrude and current_seg_type not in ('travel', 'drying'):
                    start_new_segment('travel')
                    current_seg_points.append([x_val, y_val, last_z])

                if not current_seg_points:
                    current_seg_points.append([x_val, y_val, last_z])

                # G2/G3 arc
                if cmd in ('G2', 'G3') and i_val is not None and j_val is not None:
                    cx = (last_x or 0) + i_val
                    cy = (last_y or 0) + j_val
                    rad = math.sqrt(i_val ** 2 + j_val ** 2)
                    if rad > 0.01:
                        start_angle = math.atan2((last_y or 0) - cy, (last_x or 0) - cx)
                        end_angle = math.atan2(y_val - cy, x_val - cx)
                        arc_segs = 16
                        ccw = cmd == 'G3'
                        for s in range(1, arc_segs):
                            t = s / arc_segs
                            if ccw and end_angle <= start_angle:
                                angle = start_angle + (end_angle + 2 * math.pi - start_angle) * t
                            elif not ccw and end_angle > start_angle:
                                angle = start_angle + (end_angle - 2 * math.pi - start_angle) * t
                            else:
                                angle = start_angle + (end_angle - start_angle) * t
                            ax = cx + rad * math.cos(angle)
                            ay = cy + rad * math.sin(angle)
                            current_seg_points.append([ax, ay, last_z])

                current_seg_points.append([x_val, y_val, last_z])
                last_x = x_val
                last_y = y_val

        flush_segment()
        return {'success': True, 'layers': layers}

    def cleanup_temp_dir(self, dir_path):
        """清理 MKP 解压后的临时目录"""
        import shutil
        try:
            if dir_path and os.path.exists(dir_path):
                shutil.rmtree(dir_path, ignore_errors=True)
            return True
        except Exception:
            return False

    def get_recent_projects(self):
        """获取最近打开的项目列表（缩略图以 base64 嵌入）"""
        import base64
        import hashlib
        try:
            config = self._get_full_config()
            raw_projects = config.get('recentProjects', [])
            thumb_dir = self._get_thumb_dir()
            projects = []
            for proj in raw_projects:
                path = proj.get('path') or ''
                # 原文件已不存在时不再显示
                if not os.path.exists(path):
                    continue
                item = {
                    'path': path,
                    'name': proj.get('name') or '',
                    'date': proj.get('date') or '',
                    'thumbnail': ''
                }
                # 尝试从 Thumb 目录读取缩略图
                path_hash = hashlib.md5((proj.get('path') or '').encode('utf-8')).hexdigest()
                thumb_path = str(thumb_dir / f'{path_hash}.png')
                if os.path.exists(thumb_path):
                    try:
                        with open(thumb_path, 'rb') as f:
                            img_data = f.read()
                            b64 = base64.b64encode(img_data).decode('utf-8')
                            item['thumbnailData'] = 'data:image/png;base64,' + b64
                    except:
                        pass
                projects.append(item)
            return {'success': True, 'projects': projects}
        except Exception as e:
            print(f"获取最近项目失败: {e}")
            return {'success': False, 'projects': []}

    def add_recent_project(self, file_path):
        """添加项目到最近列表（最多5个，超出移除较老项目和对应缩略图）"""
        import hashlib
        try:
            if not file_path or not os.path.exists(file_path):
                return {'success': False}
            config = self._get_full_config()
            projects = config.get('recentProjects', [])
            # 去重
            projects = [p for p in projects if p.get('path') != file_path]
            # 添加到最前
            projects.insert(0, {
                'path': file_path,
                'name': os.path.splitext(os.path.basename(file_path))[0],
                'date': datetime.now().strftime('%Y-%m-%d %H:%M')
            })
            # 超过5个时，删除较老项目的缩略图
            if len(projects) > 5:
                thumb_dir = self._get_thumb_dir()
                for old_proj in projects[5:]:
                    old_hash = hashlib.md5((old_proj.get('path') or '').encode('utf-8')).hexdigest()
                    old_thumb = thumb_dir / f'{old_hash}.png'
                    if old_thumb.exists():
                        try:
                            old_thumb.unlink()
                            print(f"已移除旧缩略图: {old_thumb}")
                        except:
                            pass
            # 保留最多5个
            config['recentProjects'] = projects[:5]
            self._save_full_config(config)
            return {'success': True}
        except Exception as e:
            print(f"添加最近项目失败: {e}")
            return {'success': False}

    def clear_recent_projects(self):
        """清空最近项目列表和所有缩略图"""
        try:
            thumb_dir = self._get_thumb_dir()
            # 删除所有缩略图文件
            for f in thumb_dir.glob('*.png'):
                try:
                    f.unlink()
                except:
                    pass
            config = self._get_full_config()
            config['recentProjects'] = []
            self._save_full_config(config)
            print("最近项目已清空")
            return {'success': True}
        except Exception as e:
            print(f"清空最近项目失败: {e}")
            return {'success': False}

    def _get_thumb_dir(self):
        """获取缩略图存储目录 Documents/MKPSpectrum/Thumb/"""
        thumb_dir = Path.home() / 'Documents' / 'MKPSpectrum' / 'Thumb'
        thumb_dir.mkdir(parents=True, exist_ok=True)
        return thumb_dir

    def save_project_thumbnail(self, mkp_path, thumbnail_base64):
        """保存项目缩略图（128x128 PNG）到 Documents/MKPSpectrum/Thumb/"""
        import base64
        import hashlib
        try:
            if not mkp_path:
                return {'success': False, 'error': '路径为空'}
            # 用 mkp 路径的 hash 作为缩略图文件名，避免路径中特殊字符问题
            path_hash = hashlib.md5(mkp_path.encode('utf-8')).hexdigest()
            thumb_dir = self._get_thumb_dir()
            thumb_path = str(thumb_dir / f'{path_hash}.png')
            # 解析 base64（可能包含 data:image/png;base64, 前缀）
            if ',' in thumbnail_base64:
                thumbnail_base64 = thumbnail_base64.split(',')[1]
            img_data = base64.b64decode(thumbnail_base64)
            with open(thumb_path, 'wb') as f:
                f.write(img_data)
            print(f"缩略图已保存: {thumb_path}")
            return {'success': True, 'thumbnail': thumb_path}
        except Exception as e:
            print(f"保存缩略图失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def _get_full_config(self):
        """读取完整配置文件"""
        import json
        path = self._get_settings_path()
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except:
                pass
        return {}

    def _save_full_config(self, config):
        """写入完整配置文件"""
        import json
        path = self._get_settings_path()
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2, ensure_ascii=False)

    def load_mkp_project(self, file_path):
        """按路径直接打开 MKP 项目（用于最近项目列表）"""
        import json
        import zipfile
        import tempfile
        import shutil

        try:
            if not file_path or not os.path.exists(file_path):
                return {'success': False, 'error': '文件不存在'}

            extract_dir = tempfile.mkdtemp(prefix='mkp_')

            with zipfile.ZipFile(file_path, 'r') as zf:
                zf.extractall(extract_dir)

            position_path = os.path.join(extract_dir, 'position')
            if not os.path.exists(position_path):
                shutil.rmtree(extract_dir, ignore_errors=True)
                return {'success': False, 'error': '无效的MKP文件：缺少 position 文件'}

            with open(position_path, 'r', encoding='utf-8') as f:
                project = json.load(f)

            # 从 model/ 加载模型
            model_dir = os.path.join(extract_dir, 'model')
            if os.path.exists(model_dir):
                for model in project.get('models', []):
                    model_name = model.get('name', '')
                    obj_file = None
                    file_ext = None
                    model_file = model.get('modelFile')
                    if model_file:
                        candidate = os.path.normpath(os.path.join(model_dir, model_file))
                        model_root = os.path.abspath(model_dir)
                        if os.path.abspath(candidate).startswith(model_root) and os.path.exists(candidate):
                            obj_file = os.path.relpath(candidate, model_dir)
                            file_ext = os.path.splitext(candidate)[1].lower()
                    # 先查找 .obj 文件
                    if not obj_file:
                        for fname in os.listdir(model_dir):
                            if fname.lower().endswith('.obj'):
                                base = os.path.splitext(fname)[0]
                                if base == model_name or model_name.startswith(base):
                                    obj_file = fname
                                    file_ext = '.obj'
                                    break
                    # 再查找 .glb / .gltf 文件
                    if not obj_file:
                        for fname in os.listdir(model_dir):
                            if fname.lower().endswith(('.glb', '.gltf')):
                                base = os.path.splitext(fname)[0]
                                if base == model_name or model_name.startswith(base):
                                    obj_file = fname
                                    file_ext = os.path.splitext(fname)[1].lower()
                                    break
                    if not obj_file:
                        print(f"  [load_mkp]   -> 未找到模型文件: {model_name}")
                        continue
                    obj_path = os.path.join(model_dir, obj_file)
                    print(f"  [load_mkp]   -> 加载: {obj_path}")
                    if file_ext in ['.glb', '.gltf']:
                        # GLB/GLTF: 读取为 base64 data URL
                        gltf_data = self._load_gltf(obj_path)
                        model['_modelData'] = {
                            'type': 'gltf',
                            'gltf': gltf_data.get('data') if gltf_data and gltf_data.get('success') else self._read_file_base64(obj_path)
                        }
                        model['_modelFilePath'] = obj_path
                        print(f"  [load_mkp]   -> GLTF 成功")
                    else:
                        model_data = self._load_obj(obj_path)
                        if model_data and model_data.get('success'):
                            model['_modelData'] = model_data
                            model['_modelFilePath'] = obj_path
                            print(f"  [load_mkp]   -> OBJ 成功")
                        else:
                            err = (model_data or {}).get('error', '未知错误')
                            print(f"  [load_mkp]   -> 失败: {err}")

            project['_extractDir'] = extract_dir
            return {'success': True, 'project': project}
        except Exception as e:
            print(f"打开MKP项目失败: {e}")
            traceback.print_exc()
            try:
                shutil.rmtree(extract_dir, ignore_errors=True)
            except:
                pass
            return {'success': False, 'error': str(e)}

    def register_mkp_association(self):
        """注册 .mkp 文件关联到本程序（Windows）——极简方案：只写 HKCU，不碰 UserChoice。

        首次双击会弹出“打开方式”选择框，本程序排在首位，用户勾选“始终使用此应用”后即为默认。
        无需管理员权限，不依赖 SetUserFTA/Hash。
        """
        try:
            if platform.system() != 'Windows':
                return {'success': False, 'error': '仅支持Windows系统'}

            if getattr(sys, 'frozen', False):
                exe_path = os.path.abspath(sys.executable)
                base_dir = getattr(sys, '_MEIPASS', os.path.dirname(exe_path))
                open_cmd = f'"{exe_path}" "%1"'
            else:
                exe_path = os.path.abspath(sys.executable)
                script_path = os.path.abspath(__file__)
                base_dir = os.path.dirname(script_path)
                open_cmd = f'"{exe_path}" "{script_path}" "%1"'

            ico_candidates = [
                os.path.join(base_dir, 'MKPProgram.ico'),
                os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'MKPProgram.ico'),
                os.path.join(os.path.dirname(os.path.abspath(sys.executable)), '_internal', 'MKPProgram.ico'),
                os.path.join(os.path.dirname(os.path.abspath(__file__)), 'MKPProgram.ico'),
            ]
            ico_path = next((p for p in ico_candidates if os.path.exists(p)), None)
            if ico_path:
                ico_path = os.path.abspath(ico_path)
                ico_value = f'{ico_path},0'
            else:
                ico_value = None
                print(f'[register] 未找到 MKPProgram.ico，跳过图标写入')

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Classes\.mkp') as key:
                winreg.SetValueEx(key, '', 0, winreg.REG_SZ, 'MKPSpectrum.Project')

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Classes\MKPSpectrum.Project') as key:
                winreg.SetValueEx(key, '', 0, winreg.REG_SZ, 'MKP Project')

            if ico_value:
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Classes\MKPSpectrum.Project\DefaultIcon') as key:
                    winreg.SetValueEx(key, '', 0, winreg.REG_SZ, ico_value)
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Classes\.mkp\DefaultIcon') as key:
                    winreg.SetValueEx(key, '', 0, winreg.REG_SZ, ico_value)
                try:
                    for progid in _get_mkp_progids():
                        if progid == 'MKPSpectrum.Project':
                            continue
                        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf'Software\Classes\{progid}\DefaultIcon') as key:
                            try:
                                cur, _ = winreg.QueryValueEx(key, '')
                            except FileNotFoundError:
                                cur = None
                            if cur != ico_value:
                                winreg.SetValueEx(key, '', 0, winreg.REG_SZ, ico_value)
                except Exception:
                    pass

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Classes\MKPSpectrum.Project\shell\open\command') as key:
                winreg.SetValueEx(key, '', 0, winreg.REG_SZ, open_cmd)

            try:
                import ctypes
                ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
            except Exception:
                pass

            try:
                cfg = _get_config()
                cfg['icon_registered'] = True
                _save_config(cfg)
            except Exception:
                pass

            print("MKP文件关联注册成功（极简：首次双击需勾选始终使用）")
            return {'success': True, 'message': 'MKP文件关联注册成功，首次双击请勾选“始终使用此应用”'}
        except Exception as e:
            print(f"注册MKP文件关联异常: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def process_dropped_file(self, file_name, base64_data, extra_files_str=None):
        """处理拖拽导入的文件（保存到临时目录后加载）
        
        extra_files_str: JSON 字符串，格式 [{"name": "file.mtl", "data": "base64..."}, ...]
        用于在拖拽 OBJ 时一起保存 MTL 和贴图文件。
        """
        import tempfile
        import base64
        import shutil
        import json

        try:
            # 解码并保存主文件
            if ',' in base64_data:
                base64_data = base64_data.split(',')[1]
            file_content = base64.b64decode(base64_data)

            temp_dir = tempfile.mkdtemp(prefix='drop_')
            save_path = os.path.join(temp_dir, file_name)
            with open(save_path, 'wb') as f:
                f.write(file_content)

            # 保存额外文件（MTL、贴图等）
            if extra_files_str:
                try:
                    extra_files = json.loads(extra_files_str) if isinstance(extra_files_str, str) else extra_files_str
                    for ef in extra_files:
                        ef_name = ef.get('name', '')
                        ef_data = ef.get('data', '')
                        if ef_name and ef_data:
                            if ',' in ef_data:
                                ef_data = ef_data.split(',')[1]
                            ef_bytes = base64.b64decode(ef_data)
                            ef_path = os.path.join(temp_dir, ef_name)
                            with open(ef_path, 'wb') as f:
                                f.write(ef_bytes)
                            print(f"  额外文件已保存: {ef_name}")
                except Exception as e:
                    print(f"保存额外文件失败 (非致命): {e}")

            ext = os.path.splitext(file_name)[1].lower()

            # MKP 项目文件
            if ext == '.mkp':
                result = self.load_mkp_project(save_path)
                if result and result.get('success'):
                    result['mkpPath'] = save_path  # 供前端 add_recent_project 使用
                return result

            # 模型文件
            result = self.load_model({'path': save_path})
            if result and result.get('success'):
                result['savedPath'] = save_path
                # 记录临时目录，后续清理
                result['_tempDir'] = temp_dir
            else:
                shutil.rmtree(temp_dir, ignore_errors=True)
            return result

        except Exception as e:
            print(f"处理拖拽文件失败: {e}")
            traceback.print_exc()
            try:
                shutil.rmtree(temp_dir, ignore_errors=True)
            except:
                pass
            return {'success': False, 'error': str(e)}

    def save_stl_to_temp(self, stl_str, filename):
        """保存STL字符串到 Documents/MKPSpectrum/Temp/Model/Stl 文件夹（先清空旧文件）"""
        try:
            import shutil
            stl_dir = Path.home() / 'Documents' / 'MKPSpectrum' / 'Temp' / 'Model' / 'Stl'
            # 清空已有文件
            if stl_dir.exists():
                shutil.rmtree(stl_dir)
            stl_dir.mkdir(parents=True, exist_ok=True)
            file_path = stl_dir / filename
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(stl_str)
            print(f"STL已保存到: {file_path}")
            return {'success': True, 'path': str(file_path)}
        except Exception as e:
            print(f"保存STL失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def save_baked_model_to_temp(self, data_json_str):
        """保存烘焙后的模型（OBJ + MTL + 贴图）到临时目录，返回文件路径"""
        import json
        import base64
        import tempfile

        try:
            data = json.loads(data_json_str) if isinstance(data_json_str, str) else data_json_str

            # 创建临时目录
            temp_dir = tempfile.mkdtemp(prefix='mkp_baked_')

            obj_content = data.get('obj', '')
            model_name = data.get('name', 'model')
            # 去掉扩展名，确保保存为 .obj
            model_base = os.path.splitext(model_name)[0]
            obj_name = f'{model_base}.obj'
            obj_path = os.path.join(temp_dir, obj_name)
            with open(obj_path, 'w', encoding='utf-8') as f:
                f.write(obj_content)

            mtl_content = data.get('mtl', '')
            if mtl_content:
                mtl_name = f'{model_base}.mtl'
                mtl_path = os.path.join(temp_dir, mtl_name)
                with open(mtl_path, 'w', encoding='utf-8') as f:
                    f.write(mtl_content)

            for tex_name, tex_data in data.get('textures', {}).items():
                if ',' in tex_data:
                    tex_data = tex_data.split(',')[1]
                img_bytes = base64.b64decode(tex_data)
                with open(os.path.join(temp_dir, tex_name), 'wb') as f:
                    f.write(img_bytes)

            print(f"烘焙模型已保存到: {obj_path}")
            return {'success': True, 'path': obj_path}
        except Exception as e:
            print(f"保存烘焙模型失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def _baked_base_name(self, name_hint):
        base = os.path.splitext((name_hint or 'model').strip() or 'model')[0]
        base = ''.join(c if c.isalnum() or c in ('-', '_') else '_' for c in base).strip('_') or 'model'
        return base

    def save_baked_glb(self, glb_b64, name_hint='model'):
        """烘焙后的 GLB（已把当前变换写入顶点）。弹出系统另存为对话框，默认文件名 <模型名>.glb。"""
        import base64
        try:
            if self.window is None:
                return {'success': False, 'error': '窗口未初始化'}
            if not glb_b64:
                return {'success': False, 'error': 'GLB 数据为空'}
            raw = glb_b64.split(',', 1)[1] if ',' in glb_b64 else glb_b64
            glb_bytes = base64.b64decode(raw)
            base = self._baked_base_name(name_hint)
            suggestion = f'{base}.glb'
            target = self.window.create_file_dialog(
                webview.SAVE_DIALOG,
                save_filename=suggestion,
                file_types=['GLB (*.glb)', 'All files (*.*)'],
            )
            if not target:
                return {'success': False, 'error': '已取消'}
            target_path = target[0] if isinstance(target, (list, tuple)) else target
            if not target_path.lower().endswith('.glb'):
                target_path += '.glb'
            os.makedirs(os.path.dirname(os.path.abspath(target_path)) or '.', exist_ok=True)
            with open(target_path, 'wb') as f:
                f.write(glb_bytes)
            print(f"[导出GLB] 已导出到: {target_path} ({len(glb_bytes)} bytes)")
            return {'success': True, 'path': target_path}
        except Exception as e:
            print(f"[导出GLB] 失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def save_baked_obj_bundle(self, data_json_str):
        """烘焙后的 OBJ + MTL + 贴图。弹出系统另存为（选 OBJ 路径），同目录同步写出 MTL 与贴图。"""
        import json as _json
        import base64 as _b64
        try:
            if self.window is None:
                return {'success': False, 'error': '窗口未初始化'}
            data = _json.loads(data_json_str) if isinstance(data_json_str, str) else data_json_str
            name_hint = data.get('name') or data.get('name_hint') or 'model'
            base = self._baked_base_name(name_hint)
            suggestion = f'{base}.obj'
            target = self.window.create_file_dialog(
                webview.SAVE_DIALOG,
                save_filename=suggestion,
                file_types=['Wavefront OBJ (*.obj)', 'All files (*.*)'],
            )
            if not target:
                return {'success': False, 'error': '已取消'}
            obj_path = target[0] if isinstance(target, (list, tuple)) else target
            if not obj_path.lower().endswith('.obj'):
                obj_path += '.obj'
            out_dir = os.path.dirname(os.path.abspath(obj_path)) or '.'
            os.makedirs(out_dir, exist_ok=True)
            base_no_ext = os.path.splitext(os.path.basename(obj_path))[0]
            obj_content = data.get('obj') or ''
            mtl_content = data.get('mtl') or ''
            textures = data.get('textures') or {}
            if mtl_content:
                obj_content = obj_content.replace(f'mtllib {base}.mtl', f'mtllib {base_no_ext}.mtl')
                obj_content = obj_content.replace('mtllib model.mtl', f'mtllib {base_no_ext}.mtl')
            with open(obj_path, 'w', encoding='utf-8') as f:
                f.write(obj_content)
            if mtl_content:
                mtl_path = os.path.join(out_dir, f'{base_no_ext}.mtl')
                mtl_to_write = mtl_content
                with open(mtl_path, 'w', encoding='utf-8') as f:
                    f.write(mtl_to_write)
            for tex_name, tex_b64 in textures.items():
                raw = tex_b64.split(',', 1)[1] if isinstance(tex_b64, str) and ',' in tex_b64 else tex_b64
                try:
                    img = _b64.b64decode(raw) if isinstance(raw, str) else raw
                except Exception:
                    continue
                # 贴图与 OBJ 同目录
                safe_name = os.path.basename(tex_name)
                with open(os.path.join(out_dir, safe_name), 'wb') as f:
                    f.write(img)
            print(f"[导出OBJ] 已导出到: {obj_path} (+ .mtl + {len(textures)} 张贴图)")
            return {'success': True, 'path': obj_path}
        except Exception as e:
            print(f"[导出OBJ] 失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def save_textured_obj_to_temp(self, data_json_str):
        """保存 OBJ + MTL + 贴图到 Documents/MKPSpectrum/Temp/Model/Tex 目录（先清空旧文件）"""
        import json
        import base64
        import shutil

        try:
            data = json.loads(data_json_str) if isinstance(data_json_str, str) else data_json_str

            # 固定目录: Documents/MKPSpectrum/Temp/Model/Tex
            tex_dir = Path.home() / 'Documents' / 'MKPSpectrum' / 'Temp' / 'Model' / 'Tex'
            if tex_dir.exists():
                shutil.rmtree(tex_dir)
            tex_dir.mkdir(parents=True, exist_ok=True)

            # 写 OBJ 文件
            obj_content = data.get('obj', '')
            obj_path = tex_dir / 'model.obj'
            with open(obj_path, 'w', encoding='utf-8') as f:
                f.write(obj_content)

            # 写 MTL 文件
            mtl_content = data.get('mtl', '')
            if mtl_content:
                with open(tex_dir / 'model.mtl', 'w', encoding='utf-8') as f:
                    f.write(mtl_content)

            # 写贴图文件
            for tex_name, tex_data in data.get('textures', {}).items():
                if ',' in tex_data:
                    tex_data = tex_data.split(',')[1]
                img_bytes = base64.b64decode(tex_data)
                with open(tex_dir / tex_name, 'wb') as f:
                    f.write(img_bytes)

            print(f"纹理 OBJ 已保存到: {obj_path}")
            return {'success': True, 'path': str(obj_path)}
        except Exception as e:
            print(f"保存纹理 OBJ 失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def slice_model(self, project_json_str):
        """切片模型：调用 OrcaSlicer 进行层积切片
        
        接收前端传递的项目数据（含切片参数），
        生成 OrcaSlicer 配置文件并执行切片。
        """
        import json
        import subprocess
        from datetime import datetime

        try:
            project = json.loads(project_json_str) if isinstance(project_json_str, str) else project_json_str

            # 1. 获取切片参数
            slice_params = project.get('sliceParams', {})
            orca_path = project.get('orcaSlicerPath', '') or self.resolve_orca_slicer().get('path', '')

            if not orca_path or not os.path.exists(orca_path):
                # 尝试从配置加载
                config = self._get_full_config()
                orca_path = config.get('orcaSlicerPath', '')
                if not orca_path or not os.path.exists(orca_path):
                    return {'success': False, 'error': 'OrcaSlicer 路径未配置'}

            # 2. 找到最近的 STL 文件
            temp_dir = Path.home() / 'Documents' / 'MKPSpectrum' / 'Temp' / 'Model' / 'Stl'
            stl_files = sorted(temp_dir.glob('*.stl'), key=os.path.getmtime, reverse=True)
            if not stl_files:
                return {'success': False, 'error': '未找到导出的 STL 文件，请先导出 STL'}
            stl_path = str(stl_files[0])

            # 3. 生成 OrcaSlicer 配置文件
            now_str = datetime.now().strftime('%Y%m%d_%H%M%S')
            config_dir = temp_dir / 'configs'
            config_dir.mkdir(parents=True, exist_ok=True)

            # 提取参数（带默认值）
            layer_height = float(slice_params.get('layer_height', 0.20))
            infill_density = int(slice_params.get('infill_density', 20))
            wall_count = int(slice_params.get('wall_count', 3))
            top_layers = int(slice_params.get('top_layers', 4))
            bottom_layers = int(slice_params.get('bottom_layers', 4))
            print_speed = int(slice_params.get('print_speed', 60))
            support = slice_params.get('support', 'none')

            # 生成 .config 配置（OrcaSlicer ini 风格）
            config_lines = [
                '# generated by MKPSpectrum',
                f'# {datetime.now().isoformat()}',
                '',
                'print_settings = MKPSpectrum_Process',
                '',
                '[MKPSpectrum_Process]',
                f'layer_height = {layer_height}',
                f'initial_layer_print_height = {layer_height}',
                f'wall_loops = {wall_count}',
                f'top_shell_layers = {top_layers}',
                f'bottom_shell_layers = {bottom_layers}',
                f'sparse_infill_density = {infill_density}%',
                f'speed = {print_speed}',
                # Irregular Klipper mesh needs slicer object polygons at start.
                # Keep object exclusion and labels enabled in the generated
                # Orca process profile so EXCLUDE_OBJECT_DEFINE is emitted.
                'exclude_object = 1',
                'gcode_label_objects = 1',
                '',
                '[filament_settings]',
                'filament_settings_id = MKPSpectrum_Filament',
                '',
                '[MKPSpectrum_Filament]',
                'filament_type = PLA',
                'filament_density = 1.24',
                f'print_speed = {print_speed}',
                '',
                '[printer_settings]',
                'printer_settings_id = MKPSpectrum_Printer',
                '',
                '[MKPSpectrum_Printer]',
                f'printable_area = 0x0,{project.get("bedSize",{}).get("x",270)}x0,{project.get("bedSize",{}).get("x",270)}x{project.get("bedSize",{}).get("y",270)},0x{project.get("bedSize",{}).get("y",270)}',
                f'printable_height = {project.get("bedSize",{}).get("z",270)}',
            ]

            if support != 'none':
                config_lines.append(f'enable_support = 1')
                config_lines.append(f'support_type = {support}')
            else:
                config_lines.append(f'enable_support = 0')

            config_path = config_dir / f'mkp_config_{now_str}.config'
            with open(config_path, 'w', encoding='utf-8') as f:
                f.write('\n'.join(config_lines))

            # 4. 输出 GCode 路径
            output_gcode = str(temp_dir / f'mkp_output_{now_str}.gcode')

            # 5. 调用 OrcaSlicer
            # OrcaSlicer_console 在 OrcaSlicer 安装目录下
            orca_dir = os.path.dirname(orca_path)
            console_path = os.path.join(orca_dir, 'OrcaSlicer_console.exe')
            if not os.path.exists(console_path):
                # 直接用 orca_path（可能是 orca_slicer.exe）
                console_path = orca_path

            cmd = [
                console_path,
                '--export-gcode',
                '--load', str(config_path),
                '--output', output_gcode,
                stl_path,
            ]

            print(f"执行切片命令: {' '.join(cmd)}")
            result = subprocess.run(
                cmd,
                capture_output=True, text=True, timeout=600
            )

            if result.returncode != 0:
                error_msg = result.stderr.strip() or result.stdout.strip() or '未知错误'
                return {'success': False, 'error': f'OrcaSlicer 返回错误: {error_msg[:500]}'}

            # 6. 读取生成的 GCode
            if os.path.exists(output_gcode):
                self._last_slice_output = output_gcode
                with open(output_gcode, 'r', encoding='utf-8', errors='replace') as f:
                    gcode_text = f.read()
                return {
                    'success': True,
                    'gcode': gcode_text,
                    'path': output_gcode,
                    'params': slice_params
                }
            else:
                return {'success': False, 'error': 'OrcaSlicer 未生成 GCode 文件'}

        except subprocess.TimeoutExpired:
            return {'success': False, 'error': '切片超时（超过 10 分钟）'}
        except Exception as e:
            print(f"切片异常: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def texture_slice_start(self, config_str):
        """纹理切片 + 后处理一体化：
        启动 MKPSpectrum.exe --mode slice-and-postprocess 子进程，
        子进程执行 纹理切片 → 条带切割 → GCode 后处理，
        进度以 JSON 行输出到 stdout，完成后生成最终 GCode。
        """
        import json

        if self._slice_proc is not None:
            return {'success': False, 'error': '已有切片任务在进行中'}

        try:
            config = json.loads(config_str) if isinstance(config_str, str) else config_str

            obj_path = config.get('obj_path', '')
            if not obj_path or not os.path.exists(obj_path):
                return {'success': False, 'error': 'OBJ 文件不存在'}

            # 需要先加载基础 GCode
            if not self._loaded_gcode_path or not os.path.exists(self._loaded_gcode_path):
                return {'success': False, 'error': '请先加载基础 GCode 文件'}

            layer_height = float(config.get('layer_height', 0.2))
            resolution = int(config.get('resolution', 4000))
            wipe_tower = config.get('wipe_tower') or {}
            try:
                wipe_tower_x = float(wipe_tower['x'])
                wipe_tower_y = float(wipe_tower['y'])
                if not (math.isfinite(wipe_tower_x) and math.isfinite(wipe_tower_y)):
                    raise ValueError('坐标必须是有限数值')
            except (KeyError, TypeError, ValueError):
                return {'success': False, 'error': '擦嘴塔位置无效，请重新移动擦嘴塔后再切片'}

            # 前端传来的聚焦矩形（OBJ 空间的模型包围盒 + padding，mm）→ 预览图缩放指导
            focus_mm = config.get('focus_mm', None)
            self._slice_focus_mm = focus_mm
            self._slice_focus_guide = self._compute_focus_guide(obj_path, focus_mm, resolution)
            self._save_focus_guide(self._slice_focus_guide)

            # 输出目录
            import shutil
            output_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            if os.path.exists(output_dir):
                shutil.rmtree(output_dir)
            os.makedirs(output_dir, exist_ok=True)
            self._slice_output_dir = output_dir

            # 重置状态
            with self._slice_lock:
                self._slice_status = {
                    'state': 'running',
                    'progress': 0,
                    'total': 0,
                    'images': 0,
                    'stage': 'slice',
                    'gcode_path': '',
                    'error': None,
                }

            # 构建子进程命令行
            if getattr(sys, 'frozen', False):
                cmd = [sys.executable]
            else:
                cmd = [sys.executable, os.path.abspath(__file__)]

            # 喷墨参数现在由 Orca 预设提供：前端把整组参数随 config 传下来，
            # 这里落成一份临时配置交给子进程，不再依赖 Printsetting/*.json。
            cfg_arg = str(config.get('config_name')
                          or getattr(self, '_current_inkjet_config', None)
                          or 'MKP standard')
            inkjet_override = config.get('inkjet')
            if isinstance(inkjet_override, dict) and inkjet_override:
                try:
                    tmp_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp')
                    os.makedirs(tmp_dir, exist_ok=True)
                    cfg_tmp = os.path.join(tmp_dir, 'OrcaPreset_inkjet.json')
                    payload = {'inkjet': inkjet_override,
                               'wipe_tower': {'x': wipe_tower_x, 'y': wipe_tower_y}}
                    with open(cfg_tmp, 'w', encoding='utf-8') as _fh:
                        json.dump(payload, _fh, ensure_ascii=False, indent=2)
                    cfg_arg = cfg_tmp
                    print('[纹理切片] 使用 Orca 预设参数: %s' % cfg_tmp, flush=True)
                except Exception as _e:
                    print('[纹理切片] 写入预设参数失败，回退配置名: %s' % _e, flush=True)

            cmd += [
                '--mode', 'slice-and-postprocess',
                '--obj', obj_path,
                '--gcode', self._loaded_gcode_path,
                '--output', output_dir,
                '--layer_height', str(layer_height),
                '--resolution', str(resolution),
                '--wipe_tower_x', str(wipe_tower_x),
                '--wipe_tower_y', str(wipe_tower_y),
                '--Config', cfg_arg,
            ]

            # 启动子进程
            creationflags = 0x08000000 if sys.platform == 'win32' else 0  # CREATE_NO_WINDOW
            self._slice_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=creationflags,
            )

            # 后台线程读取子进程 stdout
            def _read_subprocess_output():
                try:
                    for line in self._slice_proc.stdout:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        msg_type = msg.get('type', '')
                        if msg_type == 'progress':
                            with self._slice_lock:
                                self._slice_status['progress'] = msg.get('current', 0)
                                self._slice_status['total'] = msg.get('total', 0)
                                self._slice_status['images'] = msg.get('current', 0)
                        elif msg_type == 'stage':
                            with self._slice_lock:
                                self._slice_status['stage'] = msg.get('stage', '')
                        elif msg_type == 'done':
                            with self._slice_lock:
                                if msg.get('stage', '') == 'slice':
                                    self._slice_status['state'] = 'done'
                                    self._slice_status['progress'] = msg.get('count', 0)
                                    self._slice_status['total'] = msg.get('count', 0)
                        elif msg_type == 'strip_done':
                            with self._slice_lock:
                                self._slice_status['state'] = 'strips_done'
                                self._slice_status['progress'] = msg.get('layers', 0)
                                self._slice_status['total'] = msg.get('layers', 0)
                        elif msg_type == 'result':
                            with self._slice_lock:
                                self._slice_status['state'] = 'complete'
                                self._slice_status['gcode_path'] = msg.get('gcode_path', '')
                                self._slice_status['images'] = msg.get('total_layers', 0)
                                self._slice_status['stage'] = 'done'
                        elif msg_type == 'cancelled':
                            with self._slice_lock:
                                self._slice_status['state'] = 'cancelled'
                        elif msg_type == 'error':
                            with self._slice_lock:
                                self._slice_status['state'] = 'error'
                                self._slice_status['error'] = msg.get('message', '未知错误')
                except Exception as e:
                    with self._slice_lock:
                        if self._slice_status['state'] not in ('complete', 'cancelled'):
                            self._slice_status['state'] = 'error'
                            self._slice_status['error'] = str(e)
                finally:
                    # 等待子进程退出
                    if self._slice_proc:
                        try:
                            self._slice_proc.wait(timeout=5)
                        except Exception:
                            pass
                        self._slice_proc = None  # 释放引用，允许下次切片启动
                    # 更新实际图片数量
                    try:
                        import glob as _glob
                        png_files = _glob.glob(os.path.join(output_dir, '*.png'))
                        with self._slice_lock:
                            self._slice_status['images'] = len(png_files)
                    except Exception:
                        pass
                    # 切片结束，释放主进程中的大型缓存
                    self._cleanup_slice_memory()

            self._slice_thread = threading.Thread(target=_read_subprocess_output, daemon=True)
            self._slice_thread.start()

            # 后台线程读取子进程 stderr，防止管道缓冲区满导致死锁
            def _read_subprocess_stderr():
                try:
                    for _line in self._slice_proc.stderr:
                        pass  # 静默丢弃，仅防止管道阻塞
                except Exception:
                    pass

            self._stderr_thread = threading.Thread(target=_read_subprocess_stderr, daemon=True)
            self._stderr_thread.start()

            print(f"切片+后处理子进程已启动: obj={obj_path} layer={layer_height} res={resolution} gcode={self._loaded_gcode_path}")
            return {'success': True}

        except Exception as e:
            print(f"切片+后处理启动失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def _compute_focus_guide(self, obj_path, focus_mm, resolution):
        """把前端传来的聚焦矩形（OBJ 空间模型 bbox+padding，mm）换算成预览图归一化矩形。

        复用与 slice_standalone.run_slice 一致的 fit 逻辑：全部顶点（含四角定位面）
        决定渲染 scale/center，再把 focus_mm 经 _w2p 映射到预览图像素并归一化到 0..1。

        返回: {'x','y','w','h'}（0..1）或 None（无法计算）。
        """
        try:
            if not obj_path or not os.path.exists(obj_path):
                return None
            import slice_standalone
            vertices, _, faces_by_material = slice_standalone.parse_obj(obj_path)
            if not vertices:
                return None
            min_x = min(v[0] for v in vertices)
            max_x = max(v[0] for v in vertices)
            min_y = min(v[1] for v in vertices)
            max_y = max(v[1] for v in vertices)
            if max_x <= min_x or max_y <= min_y:
                return None

            img_size = int(resolution) or 4000
            span_x = max_x - min_x
            span_y = max_y - min_y
            scale = min(img_size / span_x, img_size / span_y)
            center_x = (min_x + max_x) / 2.0
            center_y = (min_y + max_y) / 2.0
            half_size = img_size / 2.0

            def w2p(x, y):
                return ((x - center_x) * scale + half_size,
                        half_size - (y - center_y) * scale)

            # Prefer the exported OBJ itself as the source of truth: preview PNGs are
            # rendered from this OBJ, while the four corner planes only define bed fit.
            # Excluding them gives the actual model area even when plate offsets differ.
            model_vertex_idxs = set()
            try:
                for mtl_name, faces in faces_by_material.items():
                    if mtl_name == 'corner_plane_mat':
                        continue
                    for v_idxs, _uv_idxs in faces:
                        model_vertex_idxs.update(v_idxs)
            except Exception:
                model_vertex_idxs = set()

            if model_vertex_idxs:
                xs = [vertices[i][0] for i in model_vertex_idxs if 0 <= i < len(vertices)]
                ys = [vertices[i][1] for i in model_vertex_idxs if 0 <= i < len(vertices)]
                if xs and ys:
                    pad = 12.0
                    fx = min(xs) - pad
                    fy = min(ys) - pad
                    fw = (max(xs) - min(xs)) + pad * 2
                    fh = (max(ys) - min(ys)) + pad * 2
                else:
                    fx = fy = fw = fh = 0
            elif focus_mm:
                fx = float(focus_mm.get('x', 0))
                fy = float(focus_mm.get('y', 0))
                fw = float(focus_mm.get('w', 0))
                fh = float(focus_mm.get('h', 0))
            else:
                return None

            if fw <= 0 or fh <= 0:
                return None

            x0, y_hi = w2p(fx, fy + fh)  # 左下角，像素 y 向下为正
            x1, y_lo = w2p(fx + fw, fy)
            px = min(x0, x1) / img_size
            py = min(y_hi, y_lo) / img_size
            pw = abs(x1 - x0) / img_size
            ph = abs(y_hi - y_lo) / img_size
            px = max(0.0, min(1.0, px))
            py = max(0.0, min(1.0, py))
            pw = max(0.02, min(1.0 - px, pw))
            ph = max(0.02, min(1.0 - py, ph))
            guide = {'x': px, 'y': py, 'w': pw, 'h': ph}
            print(f"[focus] guide={guide} model_mm=({fx:.2f},{fy:.2f},{fw:.2f},{fh:.2f}) obj_bounds=({min_x:.2f},{min_y:.2f},{max_x:.2f},{max_y:.2f})")
            return guide
        except Exception as e:
            print(f"计算聚焦指导失败: {e}")
            traceback.print_exc()
            return None

    def _focus_guide_path(self):
        return os.path.join(os.path.expanduser('~/Documents/MKPSpectrum'), 'slice_focus.json')

    def _save_focus_guide(self, guide):
        """把聚焦指导持久化到 ~/Documents/MKPSpectrum/slice_focus.json，便于重启后仍能读取。"""
        try:
            import json
            path = self._focus_guide_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(guide, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"保存聚焦指导失败: {e}")

    def _load_focus_guide(self):
        """内存无聚焦指导时从磁盘 JSON 读取（切片后重启 / 重新打开预览时兜底）。"""
        try:
            import json
            with open(self._focus_guide_path(), 'r', encoding='utf-8') as f:
                data = json.load(f)
            if data and all(k in data for k in ('x', 'y', 'w', 'h')):
                self._slice_focus_guide = {
                    'x': float(data['x']), 'y': float(data['y']),
                    'w': float(data['w']), 'h': float(data['h']),
                }
                return self._slice_focus_guide
        except Exception:
            pass
        return None

    def texture_slice_get_status(self):
        """获取当前切片进度状态

        返回: {state, progress, total, images, error}
        state: idle/running/done/cancelled/error
        同时检查头样子进程写入的 slice_progress.json，确保 Orca 调起的后处理进度可见。
        """
        with self._slice_lock:
            internal = dict(self._slice_status)
        # 内部切片不在运行中时（idle/complete/error/cancelled），检查头样子进程进度
        if internal.get('state', 'idle') in ('idle', 'complete', 'error', 'cancelled'):
            headless = self._read_headless_progress()
            if headless:
                return headless
        return internal

    def _read_headless_progress(self):
        """读取头样子进程（Orca 调起）写入的 slice_progress.json
        
        不再依赖 mtime 新鲜度判断—write_pending_slice 会在新切片前删除旧文件，
        所以文件存在即表示子进程已启动（或刚完成）。
        前端 _headlessDone 标记负责防止重复处理 complete/error。
        """
        try:
            from pathlib import Path
            progress_path = Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_progress.json'
            if not progress_path.exists():
                return None
            with open(progress_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            headless_state = data.get('state', 'idle')
            # 将 headless 状态映射为 slice status 格式
            if headless_state == 'starting':
                return {'state': 'running', 'progress': 0, 'total': 0, 'stage': 'init'}
            elif headless_state == 'slicing':
                return {
                    'state': 'slicing',
                    'progress': data.get('current', data.get('progress', 0)),
                    'total': data.get('total', 0),
                    'stage': 'texture',
                }
            elif headless_state == 'postprocessing':
                return {
                    'state': 'slicing',
                    'progress': data.get('current', data.get('progress', 0)),
                    'total': data.get('total', 0),
                    'stage': 'postprocess',
                }
            elif headless_state == 'done':
                return {
                    'state': 'complete',
                    'progress': data.get('total_layers', 0),
                    'total': data.get('total_layers', 0),
                    'stage': 'done',
                    'gcode_path': data.get('output', ''),
                }
            elif headless_state == 'cancelled':
                return {'state': 'cancelled'}
            elif headless_state == 'error':
                return {'state': 'error', 'error': data.get('error', '未知错误')}
        except Exception:
            pass
        return None

    def texture_slice_cancel(self):
        """取消当前正在进行的纹理切片"""
        self._kill_slice_proc()
        with self._slice_lock:
            self._slice_status['state'] = 'cancelled'
        # 同步将外部后处理的进度文件标记为已取消，避免前端继续把旧 running 状态当成还在跑
        try:
            from pathlib import Path as _Path
            import json as _json
            _pp = _Path.home() / 'Documents' / 'MKPSpectrum' / 'slice_progress.json'
            if _pp.exists():
                try:
                    # 覆盖为 cancelled，让 _read_headless_progress 能识别
                    with open(_pp, 'w', encoding='utf-8') as _f:
                        _json.dump({'state': 'cancelled', 'progress': 0, 'total': 0, 'stage': ''}, _f, ensure_ascii=False)
                except Exception:
                    # 写失败就直接删掉，也能让轮询回到 idle
                    try:
                        _pp.unlink()
                    except Exception:
                        pass
        except Exception:
            pass
        print("纹理切片已取消")
        return {'success': True}

    def texture_slice_load_images(self):
        """加载切片生成的所有 PNG 图片信息（不含图片数据，仅返回计数和路径）"""
        import glob

        try:
            output_dir = self._slice_output_dir or os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            if not os.path.exists(output_dir):
                return {'success': True, 'count': 0, 'output_dir': output_dir, 'files': [], 'focus_rect': None}

            png_files = sorted(glob.glob(os.path.join(output_dir, '*.png')))
            filenames = [os.path.basename(f) for f in png_files]

            if not self._slice_focus_guide:
                # 切片可能由 Orca 后处理子进程完成，主进程内存态为空时从磁盘兜底读取。
                self._load_focus_guide()

            print(f"切片图片信息: {len(filenames)} 张")
            return {
                'success': True,
                'count': len(filenames),
                'output_dir': output_dir,
                'files': filenames,
                'focus_rect': self._slice_focus_guide,
            }
        except Exception as e:
            print(f"加载切片图片信息失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e), 'count': 0, 'output_dir': '', 'files': []}

    def texture_slice_load_single_image(self, index):
        """按索引懒加载单张切片预览图，返回缩略图 base64 data URL（宽≤1000px）"""
        import base64
        import glob
        import io

        try:
            from PIL import Image
            output_dir = self._slice_output_dir or os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            if not os.path.exists(output_dir):
                return {'success': False, 'error': '预览目录不存在', 'image': None}

            png_files = sorted(glob.glob(os.path.join(output_dir, '*.png')))
            idx = int(index)
            if idx < 0 or idx >= len(png_files):
                return {'success': False, 'error': f'索引 {idx} 超出范围 (0..{len(png_files)-1})', 'image': None}

            # 缩放为缩略图（最大宽度 1000px），大幅减少内存占用
            img = Image.open(png_files[idx])
            w, h = img.size
            if w > 1000:
                ratio = 1000.0 / w
                new_size = (1000, int(h * ratio))
                img = img.resize(new_size, Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format='PNG')
            img.close()
            b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
            buf.close()
            return {'success': True, 'image': f'data:image/png;base64,{b64}', 'index': idx}
        except Exception as e:
            print(f"加载单张切片图片失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e), 'image': None}

    def _ensure_preview_http(self):
        """确保一个只服务切片预览 PNG 目录的本地 HTTP 静态服务在运行。

        返回 (http_root_url, base). http_root_url 如 http://127.0.0.1:8899/，
        base 是 Preview 绝对路径。供前端 <img> 直接 HTTP 加载原图，绕开 bridge 大字符串。
        """
        if self._preview_http is not None and self._preview_http_port:
            return self._preview_http, self._preview_http_base
        with self._preview_http_lock:
            if self._preview_http is not None and self._preview_http_port:
                return self._preview_http, self._preview_http_base
            import http.server
            import socketserver
            import functools
            base = os.path.abspath(
                self._slice_output_dir
                or os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview'))
            os.makedirs(base, exist_ok=True)

            class _PreviewHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *a, **kw):
                    super().__init__(*a, directory=base, **kw)
                def log_message(self, *a):  # 静默，避免刷终端
                    pass

            # 选端口：从 8899 起找空闲
            port = None
            for p in range(8899, 8999):
                try:
                    httpd = socketserver.TCPServer(('127.0.0.1', p), _PreviewHandler)
                    port = p
                    break
                except OSError:
                    continue
            if port is None:
                return None, base
            thr = threading.Thread(target=httpd.serve_forever, daemon=True)
            thr.start()
            self._preview_http = httpd
            self._preview_http_port = port
            self._preview_http_base = base
            return 'http://127.0.0.1:%d/' % port, base

    def texture_slice_load_full_image(self, index):
        """按索引加载单张原图（供缩放查看时替换为清晰图）。

        用 PIL 重新压缩后返回 base64：原始磁盘 PNG 常因未压缩达 ~1MB，直接走
        pywebview bridge 传大字符串不可靠；重压到清晰尺寸后约几十 KB，bridge 稳定。
        用 base64 data URL 而非 http/file URL，避免 <img> 跨源加载导致图片消失。
        """
        import base64
        import glob
        import io

        try:
            from PIL import Image
            output_dir = self._slice_output_dir or os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            if not os.path.exists(output_dir):
                return {'success': False, 'error': '预览目录不存在', 'image': None}

            png_files = sorted(glob.glob(os.path.join(output_dir, '*.png')))
            idx = int(index)
            if idx < 0 or idx >= len(png_files):
                return {'success': False, 'error': f'索引 {idx} 超出范围', 'image': None}

            img = Image.open(png_files[idx])
            img.load()
            # 重压缩：最大宽度 4096 保证清晰度，PNG 重新编码显著缩小体积
            if img.width > 4096:
                ratio = 4096.0 / img.width
                img = img.resize((4096, int(img.height * ratio)), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format='PNG', optimize=True)
            img.close()
            b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
            buf.close()
            return {'success': True, 'image': f'data:image/png;base64,{b64}', 'index': idx}
        except Exception as e:
            print(f"加载原图失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e), 'image': None}

    def report_js_error(self, error_str):
        """接收前端 window.onerror / unhandledrejection 上报的错误，打印到 stdout 便于定位。"""
        try:
            print(f"[JS-ERROR] {error_str}", flush=True)
        except Exception:
            pass
        return {'success': True}

    def _resolve_lnk_target(self, lnk_path):
        """解析 .lnk 快捷方式的目标路径（使用 PowerShell）

        Windows 的 .lnk 文件本质是 Shell Link binary format，
        通过 PowerShell COM 对象 WScript.Shell 可以可靠解析。
        """
        try:
            if not os.path.exists(lnk_path):
                print(f"快捷方式不存在: {lnk_path}")
                return None

            # PowerShell 单引号字面量可以正确处理含空格的路径
            ps_cmd = (
                f'& '
                f'{{(New-Object -ComObject WScript.Shell).CreateShortcut(\'{lnk_path}\').TargetPath}}'
            )
            result = subprocess.run(
                ['powershell', '-NoProfile', '-Command', ps_cmd],
                capture_output=True, text=True, timeout=10
            )

            if result.returncode != 0:
                print(f"PowerShell 解析失败 (exit={result.returncode}): {result.stderr.strip()}")
                return None

            path = result.stdout.strip()
            if not path:
                print(f"PowerShell 返回空结果: {lnk_path}")
                return None
            if not os.path.exists(path):
                print(f"解析出的 exe 不存在: {path}")
                return None

            print(f"快捷方式 -> {path}")
            return path
        except subprocess.TimeoutExpired:
            print(f"PowerShell 超时: {lnk_path}")
            return None
        except Exception as e:
            print(f"_resolve_lnk_target 异常: {e}")
            traceback.print_exc()
            return None

    def open_with_orca_slicer(self, stl_path, slicer_path):
        """用 OrcaSlicer GUI 打开 STL 文件"""
        try:
            if not os.path.exists(stl_path):
                return {'success': False, 'error': f'STL 文件不存在: {stl_path}'}
            if not slicer_path or not os.path.exists(slicer_path):
                return {'success': False, 'error': 'OrcaSlicer 路径无效'}

            # 用 subprocess.Popen 打开 OrcaSlicer（不阻塞）
            import subprocess
            subprocess.Popen([slicer_path, stl_path], shell=False)
            print(f"已打开 OrcaSlicer: {slicer_path} {stl_path}")
            return {'success': True, 'message': 'OrcaSlicer 已启动'}
        except Exception as e:
            print(f"打开 OrcaSlicer 失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def resolve_orca_slicer(self):
        """从开始菜单快捷方式解析 OrcaSlicer 路径"""
        try:
            search_dirs = [
                os.path.expandvars(
                    r'%ProgramData%\Microsoft\Windows\Start Menu\Programs\OrcaSlicer'
                ),
                os.path.expandvars(
                    r'%APPDATA%\Microsoft\Windows\Start Menu\Programs\OrcaSlicer'
                ),
            ]

            for search_dir in search_dirs:
                if not os.path.isdir(search_dir):
                    print(f"目录不存在: {search_dir}")
                    continue

                print(f"搜索目录: {search_dir}")
                for entry in os.listdir(search_dir):
                    if entry.lower().endswith('.lnk'):
                        lnk_path = os.path.join(search_dir, entry)
                        target = self._resolve_lnk_target(lnk_path)
                        if target and 'orca' in target.lower():
                            print(f"从快捷方式解析到 OrcaSlicer: {target}")
                            return {'success': True, 'path': target}

            return {'success': False, 'error': '未找到 OrcaSlicer 快捷方式'}
        except Exception as e:
            print(f"解析 OrcaSlicer 路径失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def resolve_snapmaker_orca(self):
        """从开始菜单快捷方式解析 Snapmaker Orca 路径"""
        try:
            search_dirs = [
                os.path.expandvars(
                    r'%ProgramData%\Microsoft\Windows\Start Menu\Programs\Snapmaker_Orca'
                ),
                os.path.expandvars(
                    r'%APPDATA%\Microsoft\Windows\Start Menu\Programs\Snapmaker_Orca'
                ),
            ]

            for search_dir in search_dirs:
                if not os.path.isdir(search_dir):
                    print(f"目录不存在: {search_dir}")
                    continue

                print(f"搜索目录: {search_dir}")
                for entry in os.listdir(search_dir):
                    if entry.lower().endswith('.lnk'):
                        lnk_path = os.path.join(search_dir, entry)
                        target = self._resolve_lnk_target(lnk_path)
                        if target and ('snapmaker' in target.lower() or 'orca' in target.lower()):
                            print(f"从快捷方式解析到 Snapmaker Orca: {target}")
                            return {'success': True, 'path': target}

            return {'success': False, 'error': '未找到 Snapmaker Orca 快捷方式'}
        except Exception as e:
            print(f"解析 Snapmaker Orca 路径失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def select_orca_slicer(self):
        """打开文件对话框让用户手动选择 orca-slicer.exe"""
        try:
            if self.window is None:
                return {'success': False, 'error': '窗口未初始化'}
            result = self.window.create_file_dialog(
                webview.OPEN_DIALOG,
                file_types=['Executable (*.exe)', 'All files (*.*)']
            )
            if result and len(result) > 0:
                path = result[0]
                return {'success': True, 'path': path}
            return {'success': False, 'error': '未选择文件'}
        except Exception as e:
            print(f"选择 OrcaSlicer 失败: {e}")
            return {'success': False, 'error': str(e)}

    def texture_generate_strips(self, params_str=None):
        """将 Preview 图片切割为打印头条带，生成 G-code 和 ZIP 包。

        接收可选的运动参数字典（JSON字符串），调用 strip_processor 处理。
        输出到 Documents/MKPSpectrum/Temp/Texture/Segment/。

        返回: {success, total_layers, total_blocks, zip_path, gcode_lines_all}
        """
        import strip_processor
        import json
        import threading

        try:
            params = {}
            if params_str:
                params = json.loads(params_str) if isinstance(params_str, str) else params_str

            preview_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            if not os.path.exists(preview_dir):
                return {'success': False, 'error': 'Preview 目录不存在，请先执行纹理切片'}

            output_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture')

            # 提取运动参数
            motion = {}
            for k in ['travel_speed', 'travel_accel', 'print_speed',
                      'head_initial_x', 'head_initial_y']:
                if k in params:
                    motion[k] = float(params[k])

            # 空驶速度/加速度：优先用前端传入的值，否则从 GCode 注释中读取
            if 'travel_speed' not in motion and self._gcode_params:
                motion['travel_speed'] = self._gcode_params.get('travel_speed', 150)
            if 'travel_accel' not in motion and self._gcode_params:
                motion['travel_accel'] = self._gcode_params.get('travel_accel', 500)

            # mBrush 固定通过 U1 的 USB 虚拟网卡访问。
            try:
                ps = self.load_printer_settings()
                motion['head_ip'] = MBRUSH_USB_ADDRESS
                motion['inkjet_range'] = ps.get('settings', {}).get('inkjetRange') or {
                    'xMin': 10, 'xMax': 260, 'yMin': 70, 'yMax': 250}
            except Exception:
                motion['head_ip'] = MBRUSH_USB_ADDRESS

            # 从喷墨配置读取 XY 偏移（喷墨头相对于喷嘴的物理偏移）
            try:
                config_dir = Path.home() / 'Documents' / 'MKPSpectrum' / 'Printsetting'
                cfg_name = (params.get('config_name') if isinstance(params, dict) else None) or getattr(self, '_current_inkjet_config', None) or 'MKP standard'
                cfg_path = config_dir / (str(cfg_name) if str(cfg_name).lower().endswith('.json') else str(cfg_name) + '.json')
                if cfg_path.exists():
                    with open(cfg_path, 'r', encoding='utf-8') as cf:
                        cfg = json.load(cf)
                    ij = cfg.get('inkjet', {})
                    offset = ij.get('offset', {})
                    motion['offset_x'] = float(offset.get('x', 0))
                    motion['offset_y'] = float(offset.get('y', 0))
                    # MBD 喷墨浓度: JSON 存小数 (0.5=50%)，转为 0-100 整数
                    density_val = ij.get('density', 0.5)
                    motion['inkjet_density'] = int(float(density_val) * 100)
                    # 喷墨打印速度 (mm/s)，来自 JSON
                    speed_val = ij.get('speed', 20)
                    motion['print_speed'] = float(speed_val)
                    # CMY 色调调节
                    cmy = ij.get('cmy', {})
                    motion['cmy_c'] = float(cmy.get('c', 1.0))
                    motion['cmy_m'] = float(cmy.get('m', 1.0))
                    motion['cmy_y'] = float(cmy.get('y', 1.0))
                    motion['cmy_saturation'] = float(cmy.get('saturation', 0.0))
                    motion['cmy_brightness'] = float(cmy.get('brightness', 0.0))
                    # 对比度
                    motion['contrast'] = float(ij.get('contrast', 1.0))
                    # 平行四边形剪切补偿（mm），补偿喷头倾斜
                    motion['shear_mm'] = float(ij.get('shear_mm', 0))
            except Exception:
                pass

            # 提取模型区域（仅处理这些 Y 范围内的条带）
            model_regions = params.get('model_regions', None)

            result = strip_processor.process_all_layers(
                preview_dir, output_dir,
                motion_params=motion if motion else None,
                model_regions=model_regions,
            )

            # 只是 PNG 条带：MBD 转换与 _temp.zip 打包不在用户机上做，
            # 交给后端/设备侧统一转换。

            return result

        except Exception as e:
            print(f"条带切割失败: {e}")
            import traceback
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def load_preview_meta(self):
        """3D 喷墨截面的定位信息：每层图的像素尺寸、在床面上的位置、切在哪一层 Z。"""
        try:
            import json as _json
            preview_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            meta_path = os.path.join(preview_dir, 'preview_meta.json')
            if not os.path.exists(meta_path):
                return {'success': True, 'meta': None}
            with open(meta_path, 'r', encoding='utf-8') as f:
                meta = _json.load(f)
            return {'success': True, 'meta': meta}
        except Exception as e:
            print(f"读取截面定位信息失败: {e}")
            return {'success': False, 'meta': None, 'error': str(e)}

    def load_preview_ink_image(self, file_name):
        """按文件名懒加载一张 3D 截面图（base64），给预览视图的叠加层用。"""
        import base64
        import io as _io
        try:
            from PIL import Image
            name = os.path.basename(str(file_name or ''))
            if not name.lower().startswith('layer_') or not name.lower().endswith('.png'):
                return {'success': False, 'error': '文件名不合法', 'image': None}
            preview_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            path = os.path.join(preview_dir, name)
            if not os.path.exists(path):
                return {'success': False, 'error': '图片不存在', 'image': None}
            img = Image.open(path)
            w, h = img.size
            if w > 1200:
                ratio = 1200.0 / w
                img = img.resize((1200, max(1, int(h * ratio))), Image.LANCZOS)
            buf = _io.BytesIO()
            img.save(buf, format='PNG')
            img.close()
            b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
            buf.close()
            return {'success': True, 'image': f'data:image/png;base64,{b64}', 'file': name}
        except Exception as e:
            print(f"加载截面图失败 ({file_name}): {e}")
            return {'success': False, 'error': str(e), 'image': None}

    def load_preview_images(self):
        """从 Temp/Texture/Preview 获取切片预览图片信息（仅计数，不加载图片数据）"""
        try:
            preview_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            if not os.path.exists(preview_dir):
                return {'success': True, 'count': 0, 'image_count': 0}

            png_files = sorted([
                f for f in os.listdir(preview_dir)
                if f.lower().endswith('.png')
            ])

            count = len(png_files)
            print(f"预览图片数量: {count} 张（不加载数据）")
            if not self._slice_focus_guide:
                # 切片内存态已被重置（如重启后），从磁盘 JSON 兜底读取
                self._load_focus_guide()
            return {
                'success': True, 'count': count, 'image_count': count,
                'focus_rect': self._slice_focus_guide,
            }
        except Exception as e:
            print(f"获取预览图片信息失败: {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e), 'count': 0}

    def load_preview_image(self, index=0):
        """按索引加载单张预览缩略图（base64），宽≤1000px"""
        import base64
        import io
        try:
            from PIL import Image
            preview_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
            if not os.path.exists(preview_dir):
                return {'success': False, 'error': '预览目录不存在', 'image': None}

            png_files = sorted([
                f for f in os.listdir(preview_dir)
                if f.lower().endswith('.png')
            ])

            if not png_files or index < 0 or index >= len(png_files):
                return {'success': False, 'error': '索引越界', 'image': None, 'total': len(png_files)}

            fpath = os.path.join(preview_dir, png_files[index])
            img = Image.open(fpath)
            w, h = img.size
            if w > 1600:
                ratio = 1600.0 / w
                img = img.resize((1600, int(h * ratio)), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format='PNG')
            img.close()
            b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
            buf.close()
            return {
                'success': True,
                'image': f'data:image/png;base64,{b64}',
                'index': index,
                'total': len(png_files),
            }
        except Exception as e:
            print(f"加载预览图片失败 (index={index}): {e}")
            traceback.print_exc()
            return {'success': False, 'error': str(e), 'image': None}

    def test_connection(self, address, role='printer'):
        """测试连接：printer=检查Fluidd页面, head=检查Mbrush页面"""
        try:
            if not address or not address.strip():
                return {'success': False, 'message': '地址不能为空'}
            address = address.strip()
            if ':' not in address:
                address = address + ':80'

            url = f'http://{address}/'
            resp = requests.get(url, timeout=5)
            title_match = re.search(r'<title>(.*?)</title>', resp.text, re.IGNORECASE)
            title = title_match.group(1).strip() if title_match else resp.text[:200]

            if role == 'printer':
                if 'fluidd' in title.lower() or 'mainsail' in title.lower():
                    return {'success': True, 'message': 'OK'}
                return {'success': False, 'message': '不是 Fluidd'}
            else:
                if 'mbrush' in title.lower():
                    return {'success': True, 'message': 'OK'}
                return {'success': False, 'message': '不是 Mbrush'}
        except requests.ConnectionError:
            return {'success': False, 'message': '拒绝连接'}
        except requests.Timeout:
            return {'success': False, 'message': '超时'}
        except Exception as e:
            print(f"连接测试异常: {e}")
            return {'success': False, 'message': '失败'}

    def test_printer_fluidd(self, address):
        """测试打印机Fluidd"""
        return self.test_connection(address, role='printer')

    def test_head_mbrush(self, printer_address=None):
        """通过 U1 的 USB 网络测试固定地址的 mBrush。"""
        try:
            address = (printer_address or '').strip()
            if not address:
                settings = self.load_printer_settings()
                address = (settings.get('settings') or {}).get('printerAddress', '').strip()
            if not address:
                return {'success': False, 'message': '请先配置 U1 地址'}
            ip = address.split(':')[0]
            plink = r'C:\Program Files\PuTTY\plink.exe'
            if not os.path.exists(plink):
                return {'success': False, 'message': '未找到 PuTTY plink.exe'}
            remote_command = (
                'if [ -x /usr/local/sbin/mbrush-usb-network ]; then '
                '/usr/local/sbin/mbrush-usb-network usb0; '
                'else ip link set usb0 up && '
                '(ip -4 addr show dev usb0 | grep -q "inet 192.168.88." || '
                'udhcpc -i usb0 -n -q -t 3 -T 2 >/dev/null 2>&1); fi; '
                f'ip route get {MBRUSH_USB_ADDRESS} | grep -q "dev usb0 " && '
                f'wget -qO- -T 5 http://{MBRUSH_USB_ADDRESS}/cgi-bin/cmd?cmd=get_info'
            )
            ssh_args = [
                plink, '-batch', '-no-antispoof', *self._u1_ssh_auth(), '-hostkey',
                self._u1_session_hostkey(ip)
            ]
            result = subprocess.run(
                [*ssh_args, f'root@{ip}', remote_command],
                capture_output=True, text=True, timeout=20)
            if result.returncode == 0 and '"info"' in result.stdout:
                return {'success': True, 'message': 'OK'}
            if 'host key' in result.stderr.lower() or 'FATAL ERROR' in result.stderr:
                return {'success': False, 'message': 'SSH 主机密钥验证失败'}
            if 'Access denied' in result.stderr:
                return {'success': False, 'message': 'U1 SSH 认证失败'}
            if 'Network error' in result.stderr:
                return {'success': False, 'message': '无法连接 U1 SSH'}
            return {'success': False, 'message': 'U1 无法访问 mBrush USB'}
        except subprocess.TimeoutExpired:
            return {'success': False, 'message': '超时'}
        except Exception as e:
            print(f'mBrush USB 连接测试异常: {e}')
            return {'success': False, 'message': str(e)}

    def _u1_ssh_auth(self):
        """plink/pscp 的认证参数：默认 U1 出厂 root 密码，配置页可覆盖。"""
        try:
            result = self.load_printer_settings()
            settings = (result.get('settings') or {}) if result.get('success') else {}
        except Exception:
            settings = {}
        password = str(settings.get('sshPassword') or '').strip() or U1_DEFAULT_SSH_PASSWORD
        return ['-pw', password]

    def _u1_session_hostkey(self, ip):

        """Return only a user-pinned U1 host-key fingerprint; never trust a live probe."""
        import re
        result = self.load_printer_settings()
        settings = (result.get('settings') or {}) if result.get('success') else {}
        fingerprint = str(settings.get('sshHostKeyFingerprint') or '').strip()
        if not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}=?', fingerprint):
            # 出厂 U1 没有预置公钥，用默认 root 密码即可；主机指纹在首次连接时
            # 记录一次并保存，重刷后指纹一变就会拒绝，避免静默连到冒充者。
            fingerprint = self._u1_learn_hostkey(ip)
        return fingerprint

    def _u1_learn_hostkey(self, ip):
        """首次连接记录主机指纹（TOFU），之后同一地址固定使用记录值。"""
        import re as _re
        store_path = Path.home() / 'Documents' / 'MKPSpectrum' / 'u1_hostkeys.json'
        store = {}
        try:
            if store_path.exists():
                store = json.loads(store_path.read_text(encoding='utf-8')) or {}
        except Exception:
            store = {}
        cached = str(store.get(ip) or '').strip()
        if _re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}=?', cached):
            return cached
        try:
            scan = subprocess.run(['ssh-keyscan', '-t', 'ed25519', '-T', '5', ip],
                                  capture_output=True, text=True, timeout=12)
            text = (scan.stdout or '').strip()
            if text:
                tmp = store_path.with_name('u1_hostkey_scan.tmp')
                tmp.write_text(text + '\n', encoding='ascii', errors='ignore')
                fp = subprocess.run(['ssh-keygen', '-lf', str(tmp), '-E', 'sha256'],
                                    capture_output=True, text=True, timeout=10)
                m = _re.search(r'SHA256:[A-Za-z0-9+/]{43}=?', fp.stdout or '')
                try:
                    tmp.unlink()
                except OSError:
                    pass
                if m:
                    store[ip] = m.group(0)
                    store_path.parent.mkdir(parents=True, exist_ok=True)
                    store_path.write_text(
                        json.dumps(store, ensure_ascii=False, indent=2), encoding='utf-8')
                    print(f'[u1] 首次记录主机指纹 {ip} -> {m.group(0)}')
                    return m.group(0)
        except Exception as e:
            print(f'[u1] 读取主机指纹失败: {e}')
        print('[u1] 未能读取主机指纹，回退内置默认值')
        return U1_DEFAULT_SSH_HOSTKEY

    def _paxx12_firmware_config_api(self, ip, method, path, timeout):
        """Use the public Firmware Config route and honor its authentication."""
        allowed = {
            ('GET', '/api/settings'),
            ('POST', '/api/settings/bed_leveling_force/adaptive'),
        }
        if (method.upper(), path) not in allowed:
            return {'success': False, 'message': '不支持的固件配置操作'}
        try:
            response = requests.request(
                method.upper(), f'http://{ip}/firmware-config{path}',
                timeout=(8, timeout), allow_redirects=False,
            )
            if response.status_code in (401, 403):
                return {
                    'success': False,
                    'message': '固件配置要求登录，请先通过 Firmware Config 完成授权；未改动设备。',
                }
            if response.status_code != 200:
                return {
                    'success': False,
                    'message': f'Firmware Config HTTP {response.status_code}',
                }
            if 'text/html' in response.headers.get('Content-Type', '').lower():
                return {
                    'success': False,
                    'message': '设备返回了网页而非 Firmware Config 设置接口。'
                               '当前入口未正确部署或启用，不能通过此入口启用区域调平。',
                }
            return {'success': True, 'output': response.text}
        except requests.RequestException as e:
            return {'success': False, 'message': f'Firmware Config 访问失败: {e}'}

    def _get_paxx12_print_state(self, ip):
        """Read print state using the public Moonraker route."""
        try:
            response = requests.get(
                f'http://{ip}/printer/objects/query?print_stats',
                timeout=8, allow_redirects=False,
            )
            if response.status_code != 200:
                return {'success': False, 'message': f'Moonraker HTTP {response.status_code}'}
            payload = response.json()
            state = payload.get('result', {}).get('status', {}).get('print_stats', {}).get('state')
            if not state:
                return {'success': False, 'message': 'Moonraker 未返回打印状态'}
            return {'success': True, 'state': str(state).strip().lower()}
        except Exception as e:
            return {'success': False, 'message': f'读取打印机状态失败: {e}'}

    def get_regional_mesh_status(self, address):
        """Read status only; never start calibration or change a running job."""
        ip = address.strip().split(':')[0]
        if not ip:
            return {'success': False, 'message': '请先填写打印机地址'}
        state = self._get_paxx12_print_state(ip)
        mesh = self._get_paxx12_bed_level_setting(ip)
        idle = state.get('success') and state.get('state') in (
            'standby', 'complete', 'cancelled')
        profile_ready = self._local_paxx_adaptive_mesh_profile_ready()
        enabled = mesh.get('success') and mesh.get('current') == 'adaptive'
        messages = []
        if state.get('success'):
            messages.append('打印机状态：' + state['state'])
        else:
            messages.append(state.get('message', '无法读取打印机状态'))
        if mesh.get('success'):
            labels = {'adaptive': '区域调平', 'force': '全床调平', 'disabled': '关闭强制调平'}
            messages.append('固件设置：' + labels.get(mesh['current'], mesh['current']))
        else:
            messages.append(mesh.get('message', '无法读取区域调平设置'))
        messages.append('本机切片预设：' + ('已启用' if profile_ready else '尚未启用'))
        if not idle:
            messages.append('当前不允许安装或重启，请等待打印机空闲')
        return {
            'success': True, 'enabled': bool(enabled),
            'profile_ready': profile_ready,
            'can_install': bool(idle and mesh.get('success')),
            'message': '；'.join(messages),
        }

    def _get_paxx12_bed_level_setting(self, ip):
        """Read bed-level preference through Paxx12's supported API."""
        try:
            response = self._paxx12_firmware_config_api(
                ip, 'GET', '/api/settings', timeout=10
            )
            if not response.get('success'):
                return response
            payload = json.loads(response.get('output') or '{}')
            group = payload.get('print_preferences') or {}
            items = group.get('items') or []
            setting = next(
                (item for item in items if item.get('id') == 'bed_leveling_force'),
                None,
            )
            if not setting:
                return {
                    'success': False,
                    'message': '当前固件未提供受支持的 bed_leveling_force 设置'
                }
            options = setting.get('options') or {}
            if 'adaptive' not in options:
                return {
                    'success': False,
                    'message': '当前固件未提供 Force Adaptive Mesh 选项'
                }
            current = str(setting.get('current') or '').strip().lower()
            if current not in ('adaptive', 'force', 'disabled'):
                return {
                    'success': False,
                    'message': f'固件返回了未知调平状态: {current or "empty"}'
                }
            return {'success': True, 'current': current}
        except (ValueError, TypeError, AttributeError) as e:
            return {
                'success': False,
                'message': f'无法解析 Paxx12 Firmware Config 设置: {e}'
            }

    def _set_paxx12_adaptive_bed_level(self, ip):
        """Select adaptive mesh using Paxx12's supported Firmware Config API."""
        try:
            response = self._paxx12_firmware_config_api(
                ip,
                'POST',
                '/api/settings/bed_leveling_force/adaptive',
                timeout=90,
            )
            if not response.get('success'):
                return response
            output = response.get('output') or ''
            if 'SUCCESS: Setting updated successfully' not in output or 'ERROR:' in output:
                detail = output.strip()[-600:]
                return {
                    'success': False,
                    'message': 'Firmware Config 未确认区域调平设置成功'
                               + (f': {detail}' if detail else '')
                }
            return {'success': True, 'message': output.strip()}
        except Exception as e:
            return {'success': False, 'message': str(e)}

    def check_printer_plugin_installed(self, address):
        """SSH 检查打印机上是否已安装插件"""
        try:
            ip = address.strip().split(':')[0] if ':' in address else address.strip()
            plink = r'C:\Program Files\PuTTY\plink.exe'
            if not os.path.exists(plink):
                return {'success': False, 'installed': False, 'message': '未找到 PuTTY plink.exe'}
            cmd = [plink, '-batch', '-no-antispoof', *self._u1_ssh_auth(), '-hostkey',
                   self._u1_session_hostkey(ip),
                   f'root@{ip}',
                   'test -f /home/lava/klipper/klippy/extras/gcode_shell_command.py '
                   '&& test -x /usr/local/sbin/mbrush-usb-network '
                   '&& test -f /etc/init.d/S59mbrush-usb-network '
                   '&& test -f /etc/udev/rules.d/99-mbrush-usb-network.rules '
                   '&& echo INSTALLED || echo NOT_FOUND']
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if result.returncode != 0:
                msg = (result.stderr or result.stdout or '').strip()
                return {'success': False, 'installed': False, 'message': msg or 'SSH 检查失败'}
            installed = 'INSTALLED' in result.stdout
            if not installed:
                return {'success': True, 'installed': False, 'message': '未安装'}
            mesh_status = self._get_paxx12_bed_level_setting(ip)
            if not mesh_status.get('success'):
                return {
                    'success': False,
                    'installed': False,
                    'message': '插件文件已安装，但无法确认固件区域调平状态：'
                               + mesh_status.get('message', '未知错误')
                }
            if mesh_status.get('current') != 'adaptive':
                return {
                    'success': True,
                    'installed': False,
                    'message': '插件文件已安装，但 Paxx12 区域调平尚未启用'
                }
            if not self._local_paxx_adaptive_mesh_profile_ready():
                return {
                    'success': True,
                    'installed': False,
                    'message': '打印机已安装；本机 MKPSpectrum U1 切片预设尚未启用区域调平'
                }
            return {'success': True, 'installed': installed,
                    'message': '已安装' if installed else '未安装'}
        except Exception as e:
            print(f"检查插件异常: {e}")
            return {'success': False, 'installed': False, 'message': str(e)}

    # ------------------------------------------------------------------
    # 设备页悬浮窗：只读检查 shell 插件 + 不规则网床是否已注入
    # ------------------------------------------------------------------
    @staticmethod
    def _mesh_bundle_dir():
        base_dir = sys._MEIPASS if getattr(sys, 'frozen', False) else os.path.dirname(__file__)
        return os.path.join(base_dir, 'klipper_mesh')

    def _load_mesh_bundle(self):
        """读取随程序发布的不规则网床固件包，返回 (manifest, 带本地哈希的文件列表)。"""
        import hashlib
        bundle_dir = self._mesh_bundle_dir()
        manifest_path = os.path.join(bundle_dir, 'MANIFEST.json')
        if not os.path.isfile(manifest_path):
            return None, []
        with open(manifest_path, 'r', encoding='utf-8') as fh:
            manifest = json.load(fh)
        files = []
        for entry in manifest.get('files') or []:
            name = str(entry.get('name') or '')
            path = os.path.join(bundle_dir, name)
            if not name or not os.path.isfile(path):
                continue
            with open(path, 'rb') as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            item = dict(entry)
            item['path'] = path
            item['local_sha256'] = digest
            files.append(item)
        return manifest, files

    MKP_FEATURE_VERSION = '2026.12.25.2'

    @staticmethod
    def _mkp_feature_files(base_dir):
        """MKPSpectrum touchscreen and safety modules shipped to U1."""
        import hashlib
        files = []
        for name in ('mkp_ink_guard.py', 'mkp_flat_height.py', 'mkp_flat_panel.py'):
            path = os.path.join(base_dir, name)
            if not os.path.isfile(path):
                raise FileNotFoundError('MKP U1 feature file missing: ' + name)
            with open(path, 'rb') as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            files.append({'name': name, 'path': path, 'local_sha256': digest})
        return files

    def check_printer_injection_status(self, address=None):
        """只读检查：shell 插件与不规则网床固件包是否已注入。

        不写设备、不重启 Klipper。返回的 items 供设备页悬浮窗逐项展示。
        """
        import hashlib
        empty = {'success': True, 'ssh_ready': False, 'injected': False,
                 'items': [], 'message': ''}
        try:
            addr = (address or '').strip()
            if not addr:
                settings = self.load_printer_settings()
                addr = ((settings.get('settings') or {}).get('printerAddress') or '').strip()
            if not addr:
                empty['message'] = '未配置打印机地址'
                return empty
            ip = addr.split(':')[0] if ':' in addr else addr

            manifest, bundle = self._load_mesh_bundle()
            if not bundle:
                empty['success'] = False
                empty['message'] = '未找到随程序发布的不规则网床固件包（klipper_mesh）'
                return empty

            try:
                hostkey = self._u1_session_hostkey(ip)
            except Exception as exc:
                empty['message'] = f'SSH 未就绪：{exc}'
                return empty

            plink = r'C:\Program Files\PuTTY\plink.exe'
            if not os.path.exists(plink):
                empty['message'] = '未找到 PuTTY plink.exe'
                return empty

            base_dir = sys._MEIPASS if getattr(sys, 'frozen', False) else os.path.dirname(__file__)
            shell_path = os.path.join(base_dir, 'gcode_shell_command.py')
            shell_sha = ''
            if os.path.isfile(shell_path):
                with open(shell_path, 'rb') as fh:
                    shell_sha = hashlib.sha256(fh.read()).hexdigest()

            feature_files = self._mkp_feature_files(base_dir)
            feature_version = self.MKP_FEATURE_VERSION
            klipper_dir = '/home/lava/klipper/klippy/extras'
            persist_dir = '/oem/printer_data/klippy/extras'
            targets = []
            version_path = f'{persist_dir}/mkpspectrum-feature-manifest.txt'
            targets.append({'path': version_path})
            for entry in bundle:
                for directory in (klipper_dir, persist_dir):
                    targets.append({'path': f"{directory}/{entry['name']}"})
            for directory in (klipper_dir, persist_dir):
                targets.append({'path': f'{directory}/gcode_shell_command.py'})
                for entry in feature_files:
                    targets.append({'path': f"{directory}/{entry['name']}"})
            usb_paths = ['/usr/local/sbin/mbrush-usb-network',
                         '/etc/init.d/S59mbrush-usb-network',
                         '/etc/udev/rules.d/99-mbrush-usb-network.rules']
            targets.extend({'path': p} for p in usb_paths)
            camera_paths = ['/usr/local/sbin/mkp-camera-stream',
                            '/etc/init.d/S58mkp-camera']
            targets.extend({'path': p} for p in camera_paths)

            target_paths = json.dumps([t['path'] for t in targets])
            remote_script = (
                'import hashlib, json, os\n'
                'targets = json.loads(' + repr(target_paths) + ')\n'
                'try:\n'
                '    installed_version = open("/oem/printer_data/klippy/extras/mkpspectrum-feature-manifest.txt").read().strip()\n'
                'except Exception:\n'
                '    installed_version = \"\"\n'
                'out = {}\n'
                'for path in targets:\n'
                '    try:\n'
                '        data = open(path, "rb").read()\n'
                '        out[path] = [True, hashlib.sha256(data).hexdigest(), len(data)]\n'
                '    except OSError:\n'
                '        out[path] = [False, "", 0]\n'
                'macros = ["MBRUSH_UPLOAD", "MBRUSH_FLUSH", "MBRUSH_ENCODER", "UNZIP_TEMP",\n'
                '          "CLEAN_GCODE", "CHECK_MOTORS_AND_HOME"]\n'
                'cfg = "/home/lava/printer_data/config/printer.cfg"\n'
                'try:\n'
                '    text = open(cfg, encoding="utf-8", errors="replace").read()\n'
                '    cut = text.find("#*#")\n'
                '    head = text[:cut] if cut >= 0 else text\n'
                '    present = {m: ("[gcode_macro %s]" % m) in head for m in macros}\n'
                '    present["MKP_INK_GUARD"] = "[mkp_ink_guard]" in head\n'
                '    present["MKP_FLAT_HEIGHT"] = "[mkp_flat_height]" in head\n'
                'except OSError:\n'
                '    present = {m: False for m in macros}\n'
                'moon = "/oem/printer_data/config/moonraker.conf"\n'
                'try:\n'
                '    webcam = "[webcam" in open(moon, encoding="utf-8", errors="replace").read()\n'
                'except OSError:\n'
                '    webcam = False\n'
                'print("MKPJSON" + json.dumps({"files": out, "macros": present, "webcam": webcam, "feature_version": installed_version}))\n'
            )
            encoded = base64.b64encode(remote_script.encode('utf-8')).decode('ascii')
            cmd = [
                plink, '-batch', '-no-antispoof', *self._u1_ssh_auth(), '-hostkey', hostkey,
                f'root@{ip}',
                f"python3 -c \"import base64; exec(base64.b64decode('{encoded}').decode('utf-8'))\"",
            ]
            completed = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            stdout = completed.stdout or ''
            payload_line = next(
                (line for line in stdout.splitlines() if line.startswith('MKPJSON')), '')
            if completed.returncode != 0 or not payload_line:
                detail = (completed.stderr or stdout or '').strip()
                empty['message'] = 'SSH 检查失败：' + (detail[-300:] or '无输出')
                return empty
            payload = json.loads(payload_line[len('MKPJSON'):])
            files = payload.get('files') or {}
            macros = payload.get('macros') or {}

            def state_of(path, expected_sha):
                info = files.get(path)
                if not info or not info[0]:
                    return 'missing'
                if expected_sha and info[1] != expected_sha:
                    return 'stale'
                return 'ok'

            items = []
            ok_count = 0
            for entry in bundle:
                states = [state_of(f"{d}/{entry['name']}", entry['local_sha256'])
                          for d in (klipper_dir, persist_dir)]
                state = 'ok' if all(s == 'ok' for s in states) else (
                    'missing' if 'missing' in states else 'stale')
                ok_count += 1 if state == 'ok' else 0
                items.append({
                    'key': entry['name'],
                    'label': entry.get('label') or entry['name'],
                    'state': state,
                    'detail': '主目录与持久目录一致' if state == 'ok' else (
                        '设备缺少文件' if state == 'missing' else '设备版本与内置包不一致'),
                })
            installed_feature_version = str(payload.get('feature_version') or '')
            feature_states = []
            for entry in feature_files:
                states = [state_of(f"{d}/{entry['name']}", entry['local_sha256'])
                          for d in (klipper_dir, persist_dir)]
                state = 'ok' if all(s == 'ok' for s in states) else (
                    'missing' if 'missing' in states else 'stale')
                if state != 'ok' and installed_feature_version and installed_feature_version > feature_version:
                    state = 'stale'
                feature_states.append(state)
                items.append({
                    'key': entry['name'], 'label': entry['name'], 'state': state,
                    'detail': '运行目录与持久目录校验通过' if state == 'ok' else (
                        '设备缺少文件' if state == 'missing' else '设备文件与当前安装包不一致'),
                })
            shell_states = [state_of(f'{d}/gcode_shell_command.py', shell_sha)
                            for d in (klipper_dir, persist_dir)]
            shell_state = 'ok' if all(s == 'ok' for s in shell_states) else (
                'missing' if 'missing' in shell_states else 'stale')
            ok_count += 1 if shell_state == 'ok' else 0
            items.append({
                'key': 'gcode_shell_command.py',
                'label': 'shell 命令插件',
                'state': shell_state,
                'detail': '主目录与持久目录一致' if shell_state == 'ok' else (
                    '设备缺少文件' if shell_state == 'missing' else '设备版本与内置包不一致'),
            })
            usb_ok = all((files.get(p) or [False])[0] for p in usb_paths)
            ok_count += 1 if usb_ok else 0
            items.append({
                'key': 'mbrush-usb-network',
                'label': 'mBrush USB 网卡初始化',
                'state': 'ok' if usb_ok else 'missing',
                'detail': '脚本、启动项与 udev 规则齐全' if usb_ok else '缺少脚本/启动项/udev 规则',
            })
            camera_ok = all((files.get(p) or [False])[0] for p in camera_paths)
            ok_count += 1 if camera_ok else 0
            items.append({
                'key': 'mkp-camera',
                'label': '摄像头推流服务',
                'state': 'ok' if camera_ok else 'missing',
                'detail': 'MJPEG 服务已就绪' if camera_ok else '缺少推流脚本或启动项',
            })
            webcam_ok = bool(payload.get('webcam'))
            ok_count += 1 if webcam_ok else 0
            items.append({
                'key': 'moonraker-webcam',
                'label': 'Klipper 页面摄像头',
                'state': 'ok' if webcam_ok else 'missing',
                'detail': 'moonraker.conf 已声明 webcam' if webcam_ok else 'moonraker.conf 没有 webcam 段',
            })
            missing_macros = [m for m, present in macros.items() if not present]
            ok_count += 0 if missing_macros else 1
            items.append({
                'key': 'cfg-macros',
                'label': 'printer.cfg 宏',
                'state': 'ok' if not missing_macros else 'missing',
                'detail': '宏齐全' if not missing_macros else '缺少：' + ', '.join(missing_macros),
            })

            # A hash mismatch means an installed version differs from this bundle,
            # not that injection failed. In particular, newer printer-side fixes
            # must not cause the device page to automatically reinstall an older bundle.
            missing = [i['label'] for i in items if i['state'] == 'missing']
            different = [i['label'] for i in items if i['state'] == 'stale']
            repair_features = (not installed_feature_version or installed_feature_version <= feature_version)
            feature_repair_needed = repair_features and any(s != 'ok' for s in feature_states)
            injected = not missing and not feature_repair_needed
            up_to_date = ok_count == len(items)
            if injected and different:
                message = '已注入；以下文件与内置包版本不同：' + '、'.join(different)
            elif injected:
                message = f'已注入：{manifest.get("name", "不规则网床")} {manifest.get("version", "")}'.strip()
            else:
                message = '未注入完成，待补齐：' + '、'.join(missing)
                if different:
                    message += '；另有版本差异：' + '、'.join(different)
            return {
                'success': True,
                'ssh_ready': True,
                'injected': injected,
                'up_to_date': up_to_date,
                'items': items,
                'bundle': {
                    'name': manifest.get('name') or '',
                    'version': manifest.get('version') or '',
                    'file_count': len(bundle),
                },
                'message': message,
            }
        except subprocess.TimeoutExpired:
            empty['message'] = 'SSH 检查超时'
            return empty
        except Exception as e:
            print(f'检查注入状态异常: {e}')
            empty['success'] = False
            empty['message'] = str(e)
            return empty

    @staticmethod
    def _local_paxx_adaptive_mesh_paths():
        """Return this user's MKPSpectrum OrcaSlicer U1 presets, if present."""
        appdata = os.environ.get('APPDATA')
        if not appdata:
            return None, None
        root = Path(appdata) / 'OrcaSlicer' / 'user' / 'default'
        return (
            root / 'machine' / 'MKPSpectrumMachine U1.json',
            root / 'process' / 'MKPSpectrum U1.json',
        )

    def _local_paxx_adaptive_mesh_profile_ready(self):
        """Check the user-owned presets without modifying OrcaSlicer system files."""
        try:
            machine_path, process_path = self._local_paxx_adaptive_mesh_paths()
            if not machine_path or not process_path:
                return False
            if not machine_path.is_file() or not process_path.is_file():
                return False
            machine = json.loads(machine_path.read_text(encoding='utf-8'))
            process = json.loads(process_path.read_text(encoding='utf-8'))
            start_gcode = machine.get('machine_start_gcode')
            if not start_gcode:
                parent_name = machine.get('inherits')
                if not parent_name:
                    return False
                parent_path = (
                    Path(os.environ['APPDATA']) / 'OrcaSlicer' / 'system'
                    / 'Snapmaker' / 'machine' / f'{parent_name}.json'
                )
                parent = json.loads(parent_path.read_text(encoding='utf-8'))
                start_gcode = parent.get('machine_start_gcode', '')
            mesh_lines = re.findall(
                r'(?im)^\s*BED_MESH_CALIBRATE\b[^\r\n]*', start_gcode or ''
            )
            return (
                len(mesh_lines) > 0
                and all(re.search(r'\bADAPTIVE\s*=\s*1\b', line, re.I)
                        for line in mesh_lines)
                and all(re.search(r'\bIRREGULAR\s*=\s*1\b', line, re.I)
                        for line in mesh_lines)
                and str(process.get('exclude_object', '0')) == '1'
                and str(process.get('gcode_label_objects', '0')) == '1'
            )
        except Exception:
            return False

    def _validate_local_paxx_adaptive_mesh_profile(self):
        """Read-only prerequisite check before changing the printer."""
        try:
            machine_path, process_path = self._local_paxx_adaptive_mesh_paths()
            if not machine_path or not process_path:
                return {'success': False, 'message': '未找到 OrcaSlicer 用户配置目录'}
            if not machine_path.is_file() or not process_path.is_file():
                return {
                    'success': False,
                    'message': '未找到 MKPSpectrum U1 OrcaSlicer 用户预设'
                }
            machine = json.loads(machine_path.read_text(encoding='utf-8'))
            process = json.loads(process_path.read_text(encoding='utf-8'))
            if not isinstance(machine, dict) or not isinstance(process, dict):
                return {'success': False, 'message': 'OrcaSlicer 用户预设格式无效'}

            start_gcode = machine.get('machine_start_gcode')
            if not start_gcode:
                parent_name = machine.get('inherits')
                if not parent_name:
                    return {'success': False, 'message': 'MKPSpectrum U1 预设缺少继承来源'}
                parent_path = (
                    Path(os.environ['APPDATA']) / 'OrcaSlicer' / 'system'
                    / 'Snapmaker' / 'machine' / f'{parent_name}.json'
                )
                if not parent_path.is_file():
                    return {
                        'success': False,
                        'message': f'未找到继承的 U1 系统预设: {parent_name}'
                    }
                parent = json.loads(parent_path.read_text(encoding='utf-8'))
                start_gcode = parent.get('machine_start_gcode', '')

            if not re.search(
                r'(?im)^[ \t]*BED_MESH_CALIBRATE\b[^\r\n]*',
                start_gcode or '',
            ):
                return {
                    'success': False,
                    'message': 'U1 起始 G-code 中未找到 BED_MESH_CALIBRATE'
                }
            return {'success': True}
        except Exception as e:
            return {'success': False, 'message': f'OrcaSlicer 预设检查失败: {e}'}

    def _enable_local_paxx_adaptive_mesh_profile(self):
        """Back up and update only MKPSpectrum's user presets, never system presets."""
        import shutil
        backup_dir = None
        temp_paths = {}
        replaced_paths = []
        try:
            machine_path, process_path = self._local_paxx_adaptive_mesh_paths()
            if not machine_path or not process_path:
                return {'success': False, 'message': '未找到 OrcaSlicer 用户配置目录'}
            if not machine_path.is_file() or not process_path.is_file():
                return {
                    'success': False,
                    'message': '未找到 MKPSpectrum U1 用户预设；未修改 OrcaSlicer 系统预设'
                }

            machine = json.loads(machine_path.read_text(encoding='utf-8'))
            process = json.loads(process_path.read_text(encoding='utf-8'))
            start_gcode = machine.get('machine_start_gcode')
            if not start_gcode:
                parent_name = machine.get('inherits')
                if not parent_name:
                    return {'success': False, 'message': 'MKPSpectrum U1 预设缺少继承来源'}
                parent_path = (
                    Path(os.environ['APPDATA']) / 'OrcaSlicer' / 'system'
                    / 'Snapmaker' / 'machine' / f'{parent_name}.json'
                )
                if not parent_path.is_file():
                    return {
                        'success': False,
                        'message': f'未找到继承的 U1 系统预设: {parent_name}'
                    }
                parent = json.loads(parent_path.read_text(encoding='utf-8'))
                start_gcode = parent.get('machine_start_gcode', '')

            mesh_pattern = re.compile(
                r'(?im)^([ \t]*)(BED_MESH_CALIBRATE\b[^\r\n]*)'
            )
            mesh_matches = list(mesh_pattern.finditer(start_gcode or ''))
            if not mesh_matches:
                return {'success': False, 'message': 'U1 起始 G-code 中未找到 BED_MESH_CALIBRATE'}

            def _make_adaptive_mesh_line(match):
                line = match.group(2)
                command, separator, comment = line.partition(';')
                adaptive_param = re.compile(r'(\bADAPTIVE\s*=\s*)[^\s]+', re.I)
                if adaptive_param.search(command):
                    command = adaptive_param.sub(r'\g<1>1', command)
                else:
                    command = command.rstrip() + ' ADAPTIVE=1'
                irregular_param = re.compile(r'(\bIRREGULAR\s*=\s*)[^\s]+', re.I)
                if irregular_param.search(command):
                    command = irregular_param.sub(r'\g<1>1', command)
                else:
                    command = command.rstrip() + ' IRREGULAR=1'
                return match.group(1) + command + separator + comment

            adaptive_start_gcode = mesh_pattern.sub(
                _make_adaptive_mesh_line,
                start_gcode,
            )

            machine_changed = adaptive_start_gcode != machine.get('machine_start_gcode')
            process_changed = (
                str(process.get('exclude_object', '0')) != '1'
                or str(process.get('gcode_label_objects', '0')) != '1'
            )
            if not machine_changed and not process_changed:
                return {'success': True, 'changed': [], 'backup_dir': ''}

            backup_dir = (
                Path.home() / 'Documents' / 'MKPSpectrum' / 'backups'
                / f'paxx12_adaptive_mesh_{datetime.now().strftime("%Y%m%d_%H%M%S_%f")}'
            )
            backup_dir.mkdir(parents=True, exist_ok=False)
            changed = []
            payloads = {}
            if machine_changed:
                shutil.copy2(machine_path, backup_dir / machine_path.name)
                machine['machine_start_gcode'] = adaptive_start_gcode
                payloads[machine_path] = (
                    json.dumps(machine, ensure_ascii=False, indent='\t') + '\n'
                ).encode('utf-8')
                changed.append(str(machine_path))
            if process_changed:
                shutil.copy2(process_path, backup_dir / process_path.name)
                process['exclude_object'] = '1'
                process['gcode_label_objects'] = '1'
                payloads[process_path] = (
                    json.dumps(process, ensure_ascii=False, indent='\t') + '\n'
                ).encode('utf-8')
                changed.append(str(process_path))

            # Stage every replacement first. If any commit fails, restore files
            # already replaced from the same pre-change backup directory.
            for path, payload in payloads.items():
                with tempfile.NamedTemporaryFile(
                    mode='wb',
                    dir=str(path.parent),
                    prefix=f'.{path.name}.',
                    suffix='.tmp',
                    delete=False,
                ) as temp_file:
                    temp_file.write(payload)
                    temp_file.flush()
                    os.fsync(temp_file.fileno())
                    temp_paths[path] = Path(temp_file.name)
                shutil.copystat(path, temp_paths[path])

            for path, temp_path in temp_paths.items():
                os.replace(temp_path, path)
                replaced_paths.append(path)

            return {
                'success': True,
                'changed': changed,
                'backup_dir': str(backup_dir),
            }
        except Exception as e:
            rollback_errors = []
            for path in reversed(replaced_paths):
                try:
                    backup_path = backup_dir / path.name
                    with tempfile.NamedTemporaryFile(
                        mode='wb',
                        dir=str(path.parent),
                        prefix=f'.{path.name}.rollback.',
                        suffix='.tmp',
                        delete=False,
                    ) as rollback_file:
                        rollback_file.write(backup_path.read_bytes())
                        rollback_file.flush()
                        os.fsync(rollback_file.fileno())
                        rollback_path = Path(rollback_file.name)
                    shutil.copystat(backup_path, rollback_path)
                    os.replace(rollback_path, path)
                except Exception as rollback_error:
                    rollback_errors.append(f'{path}: {rollback_error}')
            for temp_path in temp_paths.values():
                try:
                    temp_path.unlink(missing_ok=True)
                except Exception:
                    pass
            print(f'启用 OrcaSlicer 区域调平预设异常: {e}')
            message = str(e)
            if backup_dir:
                message += f'；原始预设备份：{backup_dir}'
            if rollback_errors:
                message += '；自动回滚失败，请按备份人工恢复：' + ' | '.join(rollback_errors)
            return {'success': False, 'message': message}

    def install_printer_plugin(self, address, confirmed=False):
        """SSH 安装 Klipper 插件、宏及 mBrush USB 网络初始化。"""
        import time
        try:
            if not confirmed:
                return {
                    'success': False,
                    'message': '请先在安装确认框中确认设备空闲，并同意启用区域调平和重启 Klipper。'
                }
            ip = address.strip().split(':')[0] if ':' in address else address.strip()

            profile_check = self._validate_local_paxx_adaptive_mesh_profile()
            if not profile_check.get('success'):
                return {
                    'success': False,
                    'message': '未开始安装：' + profile_check.get('message', '本机 OrcaSlicer 预设不满足条件')
                }

            # Klipper will restart while applying Force Adaptive Mesh. Fail
            # closed unless Moonraker confirms the printer is safely idle.
            print_status = self._get_paxx12_print_state(ip)
            if not print_status.get('success'):
                return {
                    'success': False,
                    'message': '无法确认打印机状态，未开始安装：'
                               + print_status.get('message', 'Moonraker 状态不可用')
                }
            printer_state = str(print_status.get('state') or '').strip().lower()
            if printer_state not in ('standby', 'complete', 'cancelled'):
                return {
                    'success': False,
                    'message': f'打印机当前状态为 {printer_state or "unknown"}；'
                               '请先确保没有打印、暂停或错误任务，再安装。'
                }

            mesh_status = self._get_paxx12_bed_level_setting(ip)
            if not mesh_status.get('success'):
                return {
                    'success': False,
                    'message': '未开始安装：' + mesh_status.get('message', '无法读取固件调平设置')
                }
            mesh_setting_before = mesh_status['current']

            # 定位插件文件（兼容开发环境和 PyInstaller 打包）
            if getattr(sys, 'frozen', False):
                base_dir = sys._MEIPASS
            else:
                base_dir = os.path.dirname(__file__)
            plugin_path = os.path.join(base_dir, 'gcode_shell_command.py')
            feature_files = self._mkp_feature_files(base_dir)
            feature_version = self.MKP_FEATURE_VERSION
            if not os.path.exists(plugin_path):
                return {'success': False, 'message': '插件文件未找到: gcode_shell_command.py'}
            mesh_manifest, mesh_files = self._load_mesh_bundle()
            if not mesh_files:
                return {'success': False,
                        'message': '不规则网床固件包未找到（klipper_mesh/MANIFEST.json）'}

            pscp = r'C:\Program Files\PuTTY\pscp.exe'
            plink = r'C:\Program Files\PuTTY\plink.exe'
            if not os.path.exists(plink):
                return {'success': False, 'message': '未找到 PuTTY plink.exe'}
            if not os.path.exists(pscp):
                return {'success': False, 'message': '未找到 PuTTY pscp.exe'}
            hostkey = self._u1_session_hostkey(ip)
            plink_args = [
                plink, '-batch', '-no-antispoof', *self._u1_ssh_auth(), '-hostkey', hostkey
            ]
            pscp_args = [pscp, '-batch', *self._u1_ssh_auth(), '-hostkey', hostkey]

            def _run_step(name, cmd, timeout):
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=timeout)
                if result.returncode != 0:
                    detail = (result.stderr or result.stdout or '').strip()
                    return None, (f'{name}失败: {detail or "无输出"}'
                                  + (f'；设备备份目录：{backup_dir}' if backup_dir else ''))
                return result, None

            # Step 1: 先为所有可能被更改的设备文件建立同批次备份。
            # 主机配置与功能文件都保留原路径结构，便于人工核对和恢复。
            backup_dir = (
                '/oem/printer_data/mkpspectrum-backups/mkpspectrum_'
                + datetime.now().strftime('%Y%m%d_%H%M%S_%f')
            )
            backup_paths = (
                '/home/lava/klipper/klippy/extras/gcode_shell_command.py '
                '/oem/printer_data/klippy/extras/gcode_shell_command.py '
                '/oem/printer_data/klippy/extras/mkp_ink_guard.py '
                '/oem/printer_data/klippy/extras/mkp_flat_height.py '
                '/oem/printer_data/klippy/extras/mkp_flat_panel.py '
                '/oem/printer_data/klippy/extras/mkpspectrum-feature-manifest.txt '
                '/home/lava/klipper/klippy/extras/mkp_ink_guard.py '
                '/home/lava/klipper/klippy/extras/mkp_flat_height.py '
                '/home/lava/klipper/klippy/extras/mkp_flat_panel.py '
                '/usr/local/sbin/mbrush-usb-network '
                '/etc/init.d/S59mbrush-usb-network '
                '/etc/udev/rules.d/99-mbrush-usb-network.rules '
                '/oem/printer_data/config/extended/klipper/bed_leveling_force.cfg '
                '/oem/printer_data/config/extended/klipper/bed_leveling_adaptive_force.cfg '
                '/home/lava/printer_data/config/printer.cfg '
                '/home/lava/klipper/klippy/extras/bed_mesh.py '
                '/oem/printer_data/klippy/extras/bed_mesh.py '
                '/home/lava/klipper/klippy/extras/bed_mesh_irregular.py '
                '/oem/printer_data/klippy/extras/bed_mesh_irregular.py '
                '/home/lava/klipper/klippy/extras/bed_mesh_footprint.py '
                '/oem/printer_data/klippy/extras/bed_mesh_footprint.py '
                '/home/lava/klipper/klippy/extras/bed_mesh_grid_cover.py '
                '/oem/printer_data/klippy/extras/bed_mesh_grid_cover.py '
                '/home/lava/klipper/klippy/extras/bed_mesh_outline.py '
                '/oem/printer_data/klippy/extras/bed_mesh_outline.py '
                '/oem/.debug'
            )
            backup_cmd = (
                'set -e; '
                f'BACKUP_DIR={shlex.quote(backup_dir)}; '
                'mkdir -p "$BACKUP_DIR"; '
                'MANIFEST="$BACKUP_DIR/manifest.txt"; '
                ': > "$MANIFEST"; '
                'for path in ' + backup_paths + '; do '
                'if [ -e "$path" ] || [ -L "$path" ]; then '
                'printf "present %s\\n" "$path" >> "$MANIFEST"; '
                'mkdir -p "$BACKUP_DIR$(dirname "$path")"; '
                'cp -a "$path" "$BACKUP_DIR$path"; '
                'else '
                'printf "absent %s\\n" "$path" >> "$MANIFEST"; '
                'fi; '
                'done; '
                'sync; '
                'if [ ! -e /oem/.debug ]; then touch /oem/.debug; fi; '
                'sync; '
                'echo BACKUP_DIR="$BACKUP_DIR"'
            )
            _, err = _run_step(
                '备份现有设备文件并启用持久化',
                [*plink_args, f'root@{ip}', backup_cmd],
                20)
            if err:
                return {'success': False, 'message': err}

            # Step 4: 传送 Klipper shell 插件。
            _, err = _run_step(
                '传送插件文件',
                [*pscp_args, plugin_path,
                 f'root@{ip}:/home/lava/klipper/klippy/extras/gcode_shell_command.py'],
                15)
            if err:
                return {'success': False, 'message': err}

            # Step 4a: install MKPSpectrum touch/guard modules through the existing Device-tab flow.
            feature_stage = '/tmp/mkpspectrum_features'
            _, err = _run_step('创建 MKP 功能暂存目录',
                               [*plink_args, f'root@{ip}', f'mkdir -p {feature_stage}'], 15)
            if err:
                return {'success': False, 'message': err}
            for entry in feature_files:
                _, err = _run_step(
                    f"传送 {entry['name']}",
                    [*pscp_args, entry['path'], f'root@{ip}:{feature_stage}/{entry["name"]}'], 20)
                if err:
                    return {'success': False, 'message': err}
            feature_expected = ' '.join(
                f"{entry['name']}={entry['local_sha256']}" for entry in feature_files)
            feature_install = (
                'set -e; cd ' + feature_stage + '; '
                + 'python3 -m py_compile ' + ' '.join(e['name'] for e in feature_files) + '; '
                + 'for item in ' + feature_expected + '; do '
                + 'name=${item%%=*}; want=${item#*=}; '
                + '[ "$(sha256sum "$name" | cut -d" " -f1)" = "$want" ] || exit 21; '
                + 'for base in /home/lava/klipper/klippy/extras /oem/printer_data/klippy/extras; do '
                + 'mkdir -p "$base"; cp -f "$name" "$base/.$name.new"; '
                + 'chown lava:lava "$base/.$name.new"; chmod 644 "$base/.$name.new"; '
                + 'mv -f "$base/.$name.new" "$base/$name"; done; done; '
                + 'echo ' + feature_version + ' > /oem/printer_data/klippy/extras/.mkpspectrum-feature-manifest.txt.new; '
                + 'chown lava:lava /oem/printer_data/klippy/extras/.mkpspectrum-feature-manifest.txt.new; chmod 644 /oem/printer_data/klippy/extras/.mkpspectrum-feature-manifest.txt.new; '
                + 'mv -f /oem/printer_data/klippy/extras/.mkpspectrum-feature-manifest.txt.new /oem/printer_data/klippy/extras/mkpspectrum-feature-manifest.txt; sync'
            )
            _, err = _run_step('校验并安装触屏/安全模块',
                               [*plink_args, f'root@{ip}', feature_install], 30)
            if err:
                return {'success': False, 'message': err + f'；设备原文件备份目录：{backup_dir}'}
            # Step 4b: 传送不规则网床固件包，先在设备上编译校验，再原子替换。
            staging = '/tmp/mkpspectrum_mesh'
            _, err = _run_step(
                '创建固件包暂存目录',
                [*plink_args, f'root@{ip}', f'rm -rf {staging}; mkdir -p {staging}'],
                15)
            if err:
                return {'success': False, 'message': err}
            for entry in mesh_files:
                _, err = _run_step(
                    f"传送固件包 {entry['name']}",
                    [*pscp_args, entry['path'], f'root@{ip}:{staging}/{entry["name"]}'],
                    30)
                if err:
                    return {'success': False, 'message': err}
            expected = ' '.join(f"{e['name']}={e['local_sha256']}" for e in mesh_files)
            install_mesh = (
                'set -e; cd ' + staging + '; '
                'python3 -m py_compile ' + ' '.join(e['name'] for e in mesh_files) + '; '
                'echo MESH_COMPILE_OK; '
                'for item in ' + expected + '; do '
                'name=${item%%=*}; want=${item#*=}; '
                'got=$(sha256sum "$name" | cut -d" " -f1); '
                '[ "$got" = "$want" ] || { echo "HASH_MISMATCH $name"; exit 1; }; '
                'cp -f "$name" /home/lava/klipper/klippy/extras/.$name.new; '
                'mv -f /home/lava/klipper/klippy/extras/.$name.new /home/lava/klipper/klippy/extras/$name; '
                'chown lava:lava /home/lava/klipper/klippy/extras/$name; '
                'chmod 644 /home/lava/klipper/klippy/extras/$name; '
                'mkdir -p /oem/printer_data/klippy/extras; '
                'cp -f /home/lava/klipper/klippy/extras/$name /oem/printer_data/klippy/extras/$name; '
                'done; sync; '
                'for item in ' + expected + '; do '
                'name=${item%%=*}; want=${item#*=}; '
                'for base in /home/lava/klipper/klippy/extras /oem/printer_data/klippy/extras; do '
                '[ "$(sha256sum "$base/$name" | cut -d" " -f1)" = "$want" ] || '
                '{ echo "VERIFY_FAILED $base/$name"; exit 1; }; '
                'done; done; echo MESH_INSTALLED'
            )
            mesh_result, err = _run_step(
                '编译并安装不规则网床固件包',
                [*plink_args, f'root@{ip}', install_mesh],
                90)
            if err:
                return {'success': False,
                        'message': err + (f'；设备备份目录：{backup_dir}' if backup_dir else '')}
            print(f"[install_plugin] mesh: {mesh_result.stdout.strip()[-400:]}")

            # Step 5: 配置 mBrush USB 网络。
            # mBrush 通过 RNDIS/CDC-ECM 提供 usb0；启动项覆盖开机已连接，
            # udev 规则覆盖系统启动后的热插入。
            _MBRUSH_USB_NETWORK_SCRIPT = """#!/bin/sh
# Bring up the mBrush RNDIS/CDC-ECM link without touching the main network.
iface="${1:-usb0}"
[ "$iface" = "usb0" ] || exit 0
ip link show dev "$iface" >/dev/null 2>&1 || exit 0
ip link set dev "$iface" up || exit 0

# The mBrush USB DHCP server assigns an address in 192.168.88.0/24.
if ip -4 addr show dev "$iface" | grep -q 'inet 192\\.168\\.88\\.'; then
    exit 0
fi

if command -v udhcpc >/dev/null 2>&1; then
    # udev may run before the mBrush DHCP server is ready; retry briefly.
    i=0
    while [ "$i" -lt 8 ]; do
        ip -4 addr show dev "$iface" | grep -q 'inet 192\\.168\\.88\\.' && exit 0
        udhcpc -i "$iface" -n -q -t 3 -T 2 >/dev/null 2>&1 || true
        ip -4 addr show dev "$iface" | grep -q 'inet 192\\.168\\.88\\.' && exit 0
        i=$((i + 1))
        sleep 1
    done
fi
"""
            _MBRUSH_USB_INIT_SCRIPT = """#!/bin/sh
case "$1" in
    start|restart)
        /usr/local/sbin/mbrush-usb-network usb0
        ;;
    stop)
        ;;
esac
"""
            _MBRUSH_USB_UDEV_RULE = (
                'ACTION=="add|change", SUBSYSTEM=="net", KERNEL=="usb0", '
                'RUN+="/usr/local/sbin/mbrush-usb-network usb0"\n'
            )

            def _remote_write_text(path, content):
                encoded_content = base64.b64encode(content.encode('utf-8')).decode('ascii')
                return (
                    'python3 -c "import base64; '
                    f'open(\'{path}\', \'wb\').write('
                    f'base64.b64decode(\'{encoded_content}\'))"'
                )

            usb_setup_cmd = 'set -e; ' + '; '.join([
                'mkdir -p /usr/local/sbin /etc/init.d /etc/udev/rules.d',
                _remote_write_text('/usr/local/sbin/mbrush-usb-network',
                                   _MBRUSH_USB_NETWORK_SCRIPT),
                _remote_write_text('/etc/init.d/S59mbrush-usb-network',
                                   _MBRUSH_USB_INIT_SCRIPT),
                _remote_write_text('/etc/udev/rules.d/99-mbrush-usb-network.rules',
                                   _MBRUSH_USB_UDEV_RULE),
                'chmod 755 /usr/local/sbin/mbrush-usb-network '
                '/etc/init.d/S59mbrush-usb-network',
                'udevadm control --reload-rules 2>/dev/null || true',
                '/etc/init.d/S59mbrush-usb-network start',
                'sync',
            ])
            _, err = _run_step(
                '配置 mBrush USB 网络',
                [*plink_args, f'root@{ip}', usb_setup_cmd],
                20)
            if err:
                return {'success': False, 'message': err}

            # Step 5.5: 摄像头。U1 固件一直在把快照写到 /tmp/.monitor.jpg，nginx 期待
            # loopback:8080 上有个 mjpg-streamer，但原厂从不启动它；补上推流服务和
            # moonraker 的 [webcam] 段，Klipper 页面（Fluidd）才会出现画面。
            camera_script = os.path.join(base_dir, 'mkp_camera_stream.py')
            if os.path.isfile(camera_script):
                _, err = _run_step(
                    '上传摄像头推流脚本',
                    [*pscp_args, camera_script, f'root@{ip}:/usr/local/sbin/mkp-camera-stream'],
                    20)
                if err:
                    return {'success': False, 'message': err}

                _MKP_CAMERA_INIT = (
                    "#!/bin/sh\n"
                    "case \"$1\" in\n"
                    "    start|restart)\n"
                    "        killall mkp-camera-stream 2>/dev/null\n"
                    "        /usr/local/sbin/mkp-camera-stream >/dev/null 2>&1 &\n"
                    "        ;;\n"
                    "    stop)\n"
                    "        killall mkp-camera-stream 2>/dev/null\n"
                    "        ;;\n"
                    "esac\n"
                )
                camera_cmd = 'set -e; ' + '; '.join([
                    _remote_write_text('/etc/init.d/S58mkp-camera', _MKP_CAMERA_INIT),
                    'chmod 755 /usr/local/sbin/mkp-camera-stream /etc/init.d/S58mkp-camera',
                    '/etc/init.d/S58mkp-camera start',
                ])
                _, err = _run_step('启动摄像头推流服务',
                                   [*plink_args, f'root@{ip}', camera_cmd], 20)
                if err:
                    return {'success': False, 'message': err}

                _WEBCAM_SCRIPT = (
                    "import io, shutil\n"
                    "c = '/oem/printer_data/config/moonraker.conf'\n"
                    "t = io.open(c, encoding='utf-8').read()\n"
                    "if '[webcam' in t:\n"
                    "    print('CAM_EXISTS')\n"
                    "else:\n"
                    "    shutil.copyfile(c, c + '.mkp-bak')\n"
                    "    block = ('\\n[webcam Snapmaker U1]\\nenabled: True\\n'\n"
                    "             'service: mjpegstreamer\\n'\n"
                    "             'stream_url: /webcam/?action=stream\\n'\n"
                    "             'snapshot_url: /webcam/?action=snapshot\\n'\n"
                    "             'aspect_ratio: 16:9\\n')\n"
                    "    io.open(c, 'w', encoding='utf-8').write(t.rstrip('\\n') + '\\n' + block)\n"
                    "    print('CAM_OK')\n"
                )
                _wenc = base64.b64encode(_WEBCAM_SCRIPT.encode()).decode()
                _, err = _run_step(
                    '声明 moonraker 摄像头',
                    [*plink_args, f'root@{ip}',
                     f'python3 -c "import base64;exec(base64.b64decode(\'{_wenc}\').decode())"'],
                    20)
                if err:
                    return {'success': False, 'message': err}

                _, err = _run_step('重启 Moonraker 以加载摄像头',
                                   [*plink_args, f'root@{ip}', '/etc/init.d/S61moonraker restart'],
                    40)
                if err:
                    return {'success': False, 'message': err}

            # Step 6: 注入 cfg 宏（base64 避免 shell 转义问题）
            _CFG_INJECT_SCRIPT = (
                "import sys\n"
                "c = '/home/lava/printer_data/config/printer.cfg'\n"
                "t = open(c, 'r', newline='').read()\n"
                "i = t.find('#*#')\n"
                "before = t[:i] if i >= 0 else t\n"
                "after = t[i:] if i >= 0 else ''\n"
                "# 只检查 SAVE_CONFIG 之前的部分，独立判断每个宏\n"
                "b = ''\n"
                "if '[gcode_macro MBRUSH_UPLOAD]' not in before:\n"
                "    b += (\n"
                "        '\\n'"
                "        '[gcode_macro MBRUSH_UPLOAD]\\n'\n"
                "        'gcode:\\n'\n"
                "        '    {% set ip = params.IP %}\\n'\n"
                "        '    {% set file = params.FILE|default(\"\"\"\") %}\\n'\n"
                "        '    RUN_SHELL_COMMAND CMD=mbrush_upload PARAMS=\"{ip} {file}\"\\n'\n"
                "        '    M400\\n'\n"
                "        '\\n'\n"
                "        '[gcode_shell_command mbrush_upload]\\n'\n"
                "        'timeout: 30\\n'\n"
                "    )\n"
                "if '[gcode_macro MBRUSH_FLUSH]' not in before:\n"
                "    b += (\n"
                "        '\\n'"
                "        '[gcode_macro MBRUSH_FLUSH]\\n'\n"
                "        'gcode:\\n'\n"
                "        '    {% set ip = params.IP %}\\n'\n"
                "        '    {% set speed = params.SPEED|default(50)|int %}\\n'\n"
                "        '    RUN_SHELL_COMMAND CMD=mbrush_flush PARAMS=\"{ip} {speed}\"\\n'\n"
                "        '\\n'\n"
                "        '[gcode_shell_command mbrush_flush]\\n'\n"
                "        'timeout: 5\\n'\n"
                "    )\n"
                "if '[gcode_macro MBRUSH_ENCODER]' not in before:\n"
                "    b += (\n"
                "        '\\n'"
                "        '[gcode_macro MBRUSH_ENCODER]\\n'\n"
                "        'gcode:\\n'\n"
                "        '    {% set ip = params.IP %}\\n'\n"
                "        '    RUN_SHELL_COMMAND CMD=mbrush_encoder PARAMS=\"{ip}\"\\n'\n"
                "        '\\n'"
                "        '[gcode_shell_command mbrush_encoder]\\n'\n"
                "        'timeout: 5\\n'\n"
                "    )\n"
                'if \'[gcode_macro UNZIP_TEMP]\' not in before:\n    b += \'\\n[gcode_macro UNZIP_TEMP]\\ngcode:\\n    RUN_SHELL_COMMAND CMD=unzip_temp\\n\\n[gcode_shell_command unzip_temp]\\ncommand: /bin/sh -c \\\'if [ -f /home/lava/printer_data/gcodes/_temp.zip ]; then rm -rf /home/lava/printer_data/gcodes/_temp; python3 -c "import zipfile,sys;zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" /home/lava/printer_data/gcodes/_temp.zip /home/lava/printer_data/gcodes/_temp; rm /home/lava/printer_data/gcodes/_temp.zip; fi\\\'\\ntimeout: 300\\n\'\n'
                "# CLEAN_GCODE\n"
                "if '[gcode_macro CLEAN_GCODE]' not in before:\n"
                "    b += (\n"
                "        '\\n'"
                "        '[gcode_macro CLEAN_GCODE]\\n'\n"
                "        'gcode:\\n'\n"
                "        '    RUN_SHELL_COMMAND CMD=clean_gcode\\n'\n"
                "        '\\n'\n"
                "        '[gcode_shell_command clean_gcode]\\n'\n"
                "        'timeout: 10\\n'\n"
                "    )\n"
                "# IDLE_TIMEOUT\n"
                "if '[idle_timeout]' not in before:\n"
                "    b += (\n"
                "        '\\n'"
                "        '[idle_timeout]\\n'\n"
                "        'timeout: 300\\n'\n"
                "        'timeout_on_pause: 9999999999\\n'\n"
                "    )\n"
                "# MKPSpectrum touchscreen/safety sections\n"
                "if '[mkp_ink_guard]' not in before:\n"
                "    b += '\\n[mkp_ink_guard]\\nstate_file: /oem/printer_data/config/mkp_ink_guard.json\\n'\n"
                "if '[mkp_flat_height]' not in before:\n"
                "    b += '\\n[mkp_flat_height]\\n'\n"
                "# CHECK_MOTORS_AND_HOME\n"
                "if '[gcode_macro CHECK_MOTORS_AND_HOME]' not in before:\n"
                "    b += (\n"
                "        '\\n'"
                "        '[gcode_macro CHECK_MOTORS_AND_HOME]\\n'\n"
                "        'gcode:\\n'\n"
                "        '    {% if \\'z\\' not in printer.toolhead.homed_axes %}\\n'\n"
                "        '        RESPOND MSG=\\\"Motors off, running G28\\\"\\n'\n"
                "        '        G28\\n'\n"
                "        '    {% else %}\\n'\n"
                "        '        RESPOND MSG=\\\"no need for G28\\\"\\n'\n"
                "        '    {% endif %}\\n'\n"
                "    )\n"
                "if not b:\n"
                "    print('CFG_EXISTS')\n"
                "    sys.exit(0)\n"
                "r = before + b + after\n"
                "open(c, 'w', newline='').write(r)\n"
                "print('CFG_OK')\n"
            )
            encoded = base64.b64encode(_CFG_INJECT_SCRIPT.encode()).decode()
            inject_cmd = (
                f'python3 -c "import base64, sys; '
                f'exec(base64.b64decode(\'{encoded}\').decode())"'
            )
            cfg_result, err = _run_step(
                '注入 cfg 宏',
                [*plink_args, f'root@{ip}', inject_cmd],
                15)
            if err:
                return {'success': False, 'message': err}

            print(f"[install_plugin] cfg inject: {cfg_result.stdout.strip()}")

            # Step 7: 将插件持久化；Firmware Config 的设置会负责后续 Klipper 重启。
            setup_result, err = _run_step(
                '修正权限并持久化插件',
                [*plink_args, f'root@{ip}',
                 'set -e; chown lava:lava /home/lava/klipper/klippy/extras/gcode_shell_command.py; '
                 'chmod 644 /home/lava/klipper/klippy/extras/gcode_shell_command.py; '
                 'mkdir -p /oem/printer_data/klippy/extras; '
                 'cp /home/lava/klipper/klippy/extras/gcode_shell_command.py /oem/printer_data/klippy/extras/gcode_shell_command.py; '
                 'sync'],
                15)
            if err:
                return {
                    'success': False,
                    'message': f'{err}；设备原文件备份目录：{backup_dir}'
                }

            if mesh_setting_before != 'adaptive':
                mesh_result = self._set_paxx12_adaptive_bed_level(ip)
                if not mesh_result.get('success'):
                    return {
                        'success': False,
                        'message': '插件和 mBrush 文件已部署，但 Paxx12 区域调平设置失败；'
                                   + mesh_result.get('message', '未知错误')
                                   + f'；设备原文件备份目录：{backup_dir}'
                    }

                # The API restarts Klipper as part of applying the setting.
                # Read back the setting to avoid reporting success on an
                # interrupted or rejected Firmware Config operation.
                mesh_verified = False
                for attempt in range(5):
                    time.sleep(2 if attempt else 1)
                    verify_status = self._get_paxx12_bed_level_setting(ip)
                    if verify_status.get('success') and verify_status.get('current') == 'adaptive':
                        mesh_verified = True
                        break
                if not mesh_verified:
                    return {
                        'success': False,
                        'message': '插件文件已部署，但 Firmware Config 未能确认区域调平已启用；'
                                   f'请检查设备设置。设备原文件备份目录：{backup_dir}'
                    }
            else:
                # If the Paxx12 setting was already active, its API has no
                # reason to restart Klipper; restart once for the new plugin.
                restart_result, err = _run_step(
                    '重启 Klipper 以加载插件',
                    [*plink_args, f'root@{ip}', '/etc/init.d/S60klipper restart'],
                    30)
                if err:
                    return {
                        'success': False,
                        'message': f'{err}；设备原文件备份目录：{backup_dir}'
                    }
                setup_result = restart_result

            profile_result = self._enable_local_paxx_adaptive_mesh_profile()
            if not profile_result.get('success'):
                return {
                    'success': False,
                    'message': '设备插件与 Paxx12 区域调平已配置，但本机 OrcaSlicer 预设更新失败：'
                               + profile_result.get('message', '未知错误')
                               + f'；设备原文件备份目录：{backup_dir}'
                }

            mesh_label = str((mesh_manifest or {}).get('name') or '不规则网床')
            return {
                'success': True,
                'message': f'插件、{mesh_label}、Paxx12 区域调平与本机 OrcaSlicer 切片预设已配置。'
                           f'设备原文件备份：{backup_dir}'
                           + (f'；本机预设备份：{profile_result["backup_dir"]}'
                              if profile_result.get('backup_dir') else '')
            }
        except Exception as e:
            print(f"安装插件异常: {e}")
            return {'success': False, 'message': str(e)}

    def check_printer_printing(self, printer_addr=None):
        """查询 3D 打印机是否正在打印。

        通过 Moonraker API 查询 print_stats 状态。
        返回: {success, printing (bool), state (str), filename (str|null)}
        """
        import requests
        try:
            if not printer_addr:
                settings = self.load_printer_settings()
                if settings.get('success'):
                    s = settings.get('settings', {})
                    printer_addr = (s.get('printerAddress') or '').strip()
            if not printer_addr:
                return {'success': False, 'printing': False, 'state': 'unknown',
                        'error': '未配置打印机地址'}

            url = f'http://{printer_addr}:7125/printer/objects/query?print_stats'
            print(f'[PrintStatus] 查询 Moonraker: {url}')
            resp = requests.get(url, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                print(f'[PrintStatus] Moonraker 返回: {json.dumps(data, ensure_ascii=False, indent=2)[:500]}')
                stats = (data.get('result', {})
                              .get('status', {})
                              .get('print_stats', {}))
                state = stats.get('state', 'unknown')
                filename = stats.get('filename', None)
                printing = state == 'printing'
                print(f'[PrintStatus] state={state}, printing={printing}, filename={filename}')
                return {
                    'success': True,
                    'printing': printing,
                    'state': state,
                    'filename': filename,
                }
            return {'success': False, 'printing': False, 'state': 'error',
                    'error': f'HTTP {resp.status_code}'}
        except Exception as e:
            print(f'[PrintStatus] 查询异常: {e}')
            return {'success': False, 'printing': False, 'state': 'error',
                    'error': str(e)}

    # [已移除] 不再需要后台常驻监控 (fluidd_tray_monitor)
    # def launch_tray_monitor(self):
    #     """启动托盘监听进程（供前端调用）。
    #
    #     返回: {success, error}
    #     """
    #     try:
    #         settings = self.load_printer_settings()
    #         s = {}
    #         if settings.get('success'):
    #             s = settings.get('settings', {})
    #         printer_addr = (s.get('printerAddress') or '127.0.0.1').strip()
    #         head_addr = (s.get('headAddress') or '').strip()
    #
    #         err = self._launch_tray_monitor(printer_addr, head_addr)
    #         if err:
    #             return {'success': False, 'error': err}
    #         return {'success': True}
    #     except Exception as e:
    #         return {'success': False, 'error': str(e)}

    def _postprocess_gcode_memory(self, gcode_text, inkjet_layers_data, gcode_name, params=None,
                                   grab_macro=None, release_macro=None):
        """将内存中的 GCode 后处理（喷墨命令 + 擦嘴塔）写入临时文件并返回路径。

        统一走 GCodeGenerator.process_gcode 主流程（含 Orca 参数化擦嘴塔管线），
        替代旧的、导入已失效符号的重复实现，避免 ImportError 导致拖拽 GCode 后处理失败。
        """
        import tempfile
        try:
            from GCodeGenerator import process_gcode, extract_gcode_params
            # 写临时源文件
            tmp_fd, tmp_path = tempfile.mkstemp(suffix='.gcode')
            with os.fdopen(tmp_fd, 'w', encoding='utf-8') as f:
                f.write(gcode_text)
            # 结构化 inkjet 层数据
            inkjet_dict = {}
            if isinstance(inkjet_layers_data, list):
                for i, layer_lines in enumerate(inkjet_layers_data):
                    if layer_lines:
                        inkjet_dict[i + 1] = layer_lines
            elif isinstance(inkjet_layers_data, dict):
                inkjet_dict = inkjet_layers_data
            if params is None:
                params = extract_gcode_params(tmp_path)
            out_dir = tempfile.mkdtemp(prefix='mkp_gcode_')
            output_path = os.path.join(out_dir, gcode_name.replace('.gcode', '') + '_post.gcode')
            process_gcode(tmp_path, output_path=output_path, params=params,
                          inkjet_layers=inkjet_dict, debug_mode=False)
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            print('[后处理] 完成! 输出: {}'.format(output_path))
            return {'success': True, 'output_path': output_path}
        except Exception as e:
            print('[后处理] 失败: {}'.format(e))
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    # [已移除] 不再需要后台常驻监控 (fluidd_tray_monitor)
    # def _start_tray_if_configured(self):
    #     """软件启动时直接启动托盘监控，无需检查地址配置。"""
    #     s = {}
    #     try:
    #         settings = self.load_printer_settings()
    #         if settings.get('success'):
    #             s = settings.get('settings', {})
    #     except Exception:
    #         pass
    #     printer_addr = (s.get('printerAddress') or '127.0.0.1').strip()
    #     head_addr = (s.get('headAddress') or '').strip()
    #     err = self._launch_tray_monitor(printer_addr, head_addr)
    #     if err:
    #         print(f'[托盘] 启动失败: {err}')
    #     else:
    #         print('[托盘] 已随软件启动')
    
    # [已移除] 不再需要后台常驻监控 (fluidd_tray_monitor)
    # def _launch_tray_monitor(self, printer_addr, head_addr):
    #     """启动 Fluidd 控制台托盘（在主进程中以线程方式运行）。
    #
    #     返回 None 表示成功，否则返回错误信息字符串。
    #     """
    #     if not head_addr or not head_addr.strip():
    #         return '未配置打印头地址 (headAddress)，请在打印机设置中填写 mBrush IP'
    #     if not printer_addr or not printer_addr.strip():
    #         return '未配置打印机地址 (printerAddress)，请在打印机设置中填写 Moonraker IP'
    #
    #     try:
    #         # 防重复
    #         if hasattr(self, '_tray_thread') and self._tray_thread and self._tray_thread.is_alive():
    #             print('[托盘] 已在运行，跳过启动')
    #             return None
    #
    #         moonraker_arg = printer_addr
    #         if ':' not in moonraker_arg:
    #             moonraker_arg = f'{printer_addr}:7125'
    #
    #         try:
    #             from fluidd_tray_monitor import TrayApp
    #         except ImportError as e:
    #             return f'无法导入 fluidd_tray_monitor: {e}'
    #
    #         class _Args:
    #             pass
    #         args = _Args()
    #         args.moonraker = moonraker_arg
    #         args.mbrush = head_addr
    #         args.segments_dir = None
    #         args.work_dir = None
    #         args.respond_delay = 0
    #
    #         # 恢复主窗口的回调
    #         def _restore_window():
    #             if self.window:
    #                 try:
    #                     self.window.show()
    #                 except Exception:
    #                     pass
    #
    #         tray_app = TrayApp(args, restore_callback=_restore_window)
    #
    #         def _run_tray():
    #             try:
    #                 tray_app.run()
    #             except Exception as e:
    #                 print(f'[托盘] 线程异常退出: {e}')
    #
    #         t = threading.Thread(target=_run_tray, daemon=True, name='fluidd-tray')
    #         t.start()
    #         self._tray_app = tray_app
    #         self._tray_thread = t
    #         print('[托盘] 已在主进程中启动')
    #         return None
    #
    #     except Exception as e:
    #         _log(f'[LAUNCH] FATAL: {e}\n{traceback.format_exc()}')
    #         return str(e)
    #
    # def _stop_tray_monitor(self):
    #     """停止托盘监控"""
    #     try:
    #         app = getattr(self, '_tray_app', None)
    #         if app and app.icon:
    #             app._exit(app.icon)
    #     except Exception:
    #         pass
    #     self._tray_app = None
    #     self._tray_thread = None

    def _moonraker_base_url(self):
        """从 printer_settings.json 读 U1 地址（不写死 IP）。"""
        import json as _json
        from pathlib import Path as _Path
        settings_path = _Path.home() / 'Documents' / 'MKPSpectrum' / 'printer_settings.json'
        with open(settings_path, 'r', encoding='utf-8') as f:
            data = _json.load(f)
        addr = (data.get('printerAddress') or '').strip()
        # 地址可能带端口（192.168.2.113:80），Moonraker 固定走 7125
        if addr.count(':') == 1:
            addr = addr.split(':', 1)[0]
        if not addr:
            raise RuntimeError('未配置打印机地址')
        return f'http://{addr}:7125'

    def upload_slice_files(self, gcode_path=None):
        """把一份切好的 GCode 和同目录的 _temp.zip 都上传到 U1（Moonraker），不启动打印。

        这是 OrcaSlicer 内嵌页「切片完成后自动上传」的入口，也供 GUI 复用：
          * gcode_path 为空时先取内部切片状态里的 gcode_path，
            再退回到 Temp/Gcode 下最新的 MKPS_*.gcode。
          * _temp.zip 必须与 GCode 同目录（run_slice 的 zip_dir 就是 Gcode 目录）。
        返回 {success, error, gcode_name, gcode_uploaded, zip_uploaded, base_url}。
        """
        import json as _json  # noqa: F401  (保持与其余方法一致的 import 习惯)
        import requests
        from pathlib import Path as _Path

        result = {'success': False, 'error': '', 'gcode_name': '',
                  'gcode_uploaded': False, 'zip_uploaded': False, 'base_url': ''}

        try:
            path = (gcode_path or '').strip()
            if not path:
                with self._slice_lock:
                    path = self._slice_status.get('gcode_path', '') or ''
            if not path or not os.path.exists(path):
                gcode_dir = _Path.home() / 'Documents' / 'MKPSpectrum' / 'Temp' / 'Gcode'
                candidates = sorted(gcode_dir.glob('MKPS_*.gcode'),
                                    key=lambda p: p.stat().st_mtime, reverse=True)
                path = str(candidates[0]) if candidates else ''
            if not path or not os.path.exists(path):
                result['error'] = '没有可上传的 GCode，请先完成切片'
                return result

            base = self._moonraker_base_url()
            result['base_url'] = base
            upload_url = base + '/server/files/upload'
            name = os.path.basename(path)
            result['gcode_name'] = name

            with open(path, 'rb') as fh:
                resp = requests.post(upload_url,
                                     files={'file': (name, fh, 'application/octet-stream')},
                                     timeout=120)
            if resp.status_code not in (200, 201, 202):
                result['error'] = 'GCode 上传失败: Moonraker 返回 %s: %s' % (
                    resp.status_code, resp.text[:200])
                return result
            result['gcode_uploaded'] = True

            zip_path = os.path.join(os.path.dirname(path), '_temp.zip')
            if os.path.exists(zip_path):
                with open(zip_path, 'rb') as fh:
                    zresp = requests.post(upload_url,
                                          files={'file': ('_temp.zip', fh, 'application/zip')},
                                          timeout=300)
                if zresp.status_code in (200, 201, 202):
                    result['zip_uploaded'] = True
                else:
                    result['error'] = '_temp.zip 上传失败: Moonraker 返回 %s: %s' % (
                        zresp.status_code, zresp.text[:200])
                    return result
            else:
                result['error'] = '_temp.zip 不存在: %s' % zip_path
                return result

            result['success'] = True
            print('[上传] 已上传 %s + _temp.zip → %s' % (name, base))
            return result
        except Exception as exc:
            result['error'] = '%s: %s' % (type(exc).__name__, exc)
            print('[上传] 上传异常: %s' % result['error'])
            return result

    def upload_gcode_to_printer(self):
        """仅上传后处理 GCode 到 3D 打印机（Klipper/Moonraker），不启动打印。

        同时上传 _temp.zip（同行路径），供打印机端 unzip_temp 宏解压。
        返回 {success, error, gcode_name}。
        """
        import requests

        try:
            settings = self.load_printer_settings()
            if not settings.get('success'):
                return {'success': False, 'error': '无法读取打印机设置'}
            s = settings.get('settings', {})
            printer_addr = (s.get('printerAddress') or '').strip()

            if not printer_addr:
                return {'success': False, 'error': '未配置打印机地址'}

            # 优先：切片+后处理子进程已生成最终 GCode
            gcode_path = self._slice_status.get('gcode_path', '')
            gcode_name = ''
            if gcode_path and os.path.exists(gcode_path):
                gcode_name = os.path.basename(gcode_path)
                print('[上传] 使用一体化子进程生成的后处理 GCode: {}'.format(gcode_path))
            else:
                return {'success': False, 'error': '没有可上传的 GCode，请先完成纹理切片'}

            # Moonraker base URL
            moonraker_base = f'http://{printer_addr}:7125'

            # 上传 GCode
            moonraker_url = f'{moonraker_base}/server/files/upload'
            print(f'[上传] 上传 GCode 到 Moonraker: {moonraker_url}')
            print(f'[上传] 文件: {gcode_path}')

            with open(gcode_path, 'rb') as f:
                resp = requests.post(
                    moonraker_url,
                    files={'file': (gcode_name, f, 'application/octet-stream')},
                    timeout=30
                )

            if resp.status_code not in (200, 201, 202):
                err_msg = f'Moonraker 返回 {resp.status_code}'
                try:
                    err_detail = resp.json()
                    if isinstance(err_detail, dict):
                        err_msg += f': {err_detail.get("error", resp.text[:200])}'
                except Exception:
                    err_msg += f': {resp.text[:200]}'
                print(f'[上传] GCode 上传失败: {err_msg}')
                return {'success': False, 'error': err_msg}

            print(f'[上传] GCode 上传成功: {resp.status_code}')

            # 上传 _temp.zip（与 final.gcode 同级）
            gcode_dir = os.path.dirname(gcode_path)
            zip_path = os.path.join(gcode_dir, '_temp.zip')
            zip_uploaded = False
            if os.path.exists(zip_path):
                zip_name = '_temp.zip'
                print(f'[上传] 上传 _temp.zip 到 Moonraker: {zip_path}')
                try:
                    with open(zip_path, 'rb') as f:
                        resp = requests.post(
                            moonraker_url,
                            files={'file': (zip_name, f, 'application/zip')},
                            timeout=60
                        )
                    if resp.status_code in (200, 201, 202):
                        zip_uploaded = True
                        print(f'[上传] _temp.zip 上传成功: {resp.status_code}')
                    else:
                        print(f'[上传] _temp.zip 上传失败: {resp.status_code}')
                except Exception as e:
                    print(f'[上传] _temp.zip 上传异常: {e}')
            else:
                print('[上传] _temp.zip 不存在，仅上传 GCode')

            return {
                'success': True,
                'gcode_name': gcode_name,
                'zip_uploaded': zip_uploaded,
            }

        except requests.exceptions.ConnectionError:
            msg = f'无法连接到打印机 ({printer_addr}:7125)'
            print(f'[上传] {msg}')
            return {'success': False, 'error': msg}
        except Exception as e:
            print(f'[上传] 上传异常: {e}')
            return {'success': False, 'error': str(e)}

    def start_print(self):
        """开始打印：上传 GCode 到 3D 打印机（Klipper/Moonraker），上传 ZIP 到喷墨打印机。
        
        返回 {success, printer_result, inkjet_result, detail}。
        """
        import requests

        result = {
            'success': False,
            'printer_result': None,
            'inkjet_result': None,
            'detail': ''
        }
        errors = []

        # ---- 1. 读取打印机配置 ----
        try:
            settings = self.load_printer_settings()
            if not settings.get('success'):
                return {'success': False, 'error': '无法读取打印机设置', 'detail': ''}
            s = settings.get('settings', {})
            printer_addr = (s.get('printerAddress') or '').strip()
        except Exception as e:
            return {'success': False, 'error': f'读取设置失败: {e}', 'detail': ''}

        if not printer_addr:
            return {
                'success': False,
                'error': '未配置打印机地址',
                'detail': '请点击打印机选择旁的编辑按钮配置 U1 地址'
            }

        # ---- 2. 准备 GCode 文件 ----
        gcode_path = None
        gcode_name = ''

        # 优先：切片+后处理子进程已生成最终 GCode
        final_gcode = self._slice_status.get('gcode_path', '')
        if final_gcode and os.path.exists(final_gcode):
            gcode_path = final_gcode
            gcode_name = os.path.basename(final_gcode)
            print('[打印] 使用一体化子进程生成的后处理 GCode: {}'.format(gcode_path))
        elif self._loaded_gcode_text:
            # 兼容旧流程：用户拖拽的 GCode → 后处理 → 临时文件
            print('[打印] 使用拖拽的 GCode 进行后处理...')
            inkjet_layers = self._slice_status.get('gcode_lines_all', [])
            gcode_name = (os.path.basename(self._loaded_gcode_path)
                          if self._loaded_gcode_path else 'loaded.gcode')
            pp = self._postprocess_gcode_memory(
                self._loaded_gcode_text,
                inkjet_layers,
                gcode_name,
                self._gcode_params
            )
            if pp.get('success'):
                gcode_path = pp['output_path']
                print('[打印] 后处理完成: {}'.format(gcode_path))
            else:
                errors.append('打印机: 后处理失败: {}'.format(pp.get('error', '未知')))
                # 回退：上传原始拖拽 GCode
                import tempfile
                temp_dir = tempfile.mkdtemp(prefix='mkp_gcode_')
                gcode_path = os.path.join(temp_dir, gcode_name)
                with open(gcode_path, 'w', encoding='utf-8') as f:
                    f.write(self._loaded_gcode_text)
                print('[打印] 后处理失败，回退到原始 GCode: {}'.format(gcode_path))

        # 次选：切片输出的 GCode
        if not gcode_path:
            output_gcode = getattr(self, '_last_slice_output', None)
            if output_gcode and os.path.exists(output_gcode):
                gcode_path = output_gcode
                gcode_name = os.path.basename(output_gcode)

        # 回退：yangli.gcode
        if not gcode_path:
            if getattr(sys, 'frozen', False):
                exe_dir = os.path.dirname(sys.executable)
            else:
                exe_dir = os.path.dirname(os.path.abspath(__file__))
            yangli_path = os.path.join(exe_dir, 'yangli.gcode')
            if os.path.exists(yangli_path):
                gcode_path = yangli_path
                gcode_name = 'yangli.gcode'
                print(f'[start_print] 使用样例 gcode: {yangli_path}')
        elif not gcode_name:
            gcode_name = os.path.basename(gcode_path)

        # ---- 3. 查找 _temp.zip（与 final.gcode 同级） ----
        zip_path = None
        if gcode_path:
            gcode_dir = os.path.dirname(gcode_path)
            candidate = os.path.join(gcode_dir, '_temp.zip')
            if os.path.exists(candidate):
                zip_path = candidate

        if not gcode_path and not os.path.exists(zip_path):
            return {
                'success': False,
                'error': '未找到可上传的 GCode 或 ZIP 文件',
                'detail': '请先执行模型切片和纹理切片'
            }

        # ---- 4. 上传 GCode 到 3D 打印机 (Moonraker) ----
        if printer_addr:
            if not gcode_path:
                errors.append('打印机: 未找到 GCode 文件')
            else:
                try:
                    # Moonraker API: upload file
                    moonraker_url = f'http://{printer_addr}:7125/server/files/upload'
                    print(f'[打印] 上传 GCode 到 Moonraker: {moonraker_url}')
                    print(f'[打印] 文件: {gcode_path}')

                    with open(gcode_path, 'rb') as f:
                        resp = requests.post(
                            moonraker_url,
                            files={'file': (gcode_name, f, 'application/octet-stream')},
                            timeout=30
                        )

                    if resp.status_code in (200, 201, 202):
                        # 解析 Moonraker 返回的文件路径
                        uploaded_path = gcode_name
                        try:
                            resp_json = resp.json()
                            if isinstance(resp_json, dict):
                                item = resp_json.get('item') or resp_json.get('result') or {}
                                uploaded_path = item.get('path', gcode_name)
                                print(f'[打印] Moonraker 返回路径: {uploaded_path}')
                        except Exception:
                            pass

                        result['printer_result'] = {
                            'success': True,
                            'message': f'GCode 已上传至打印机 ({gcode_name})'
                        }
                        print(f'[打印] GCode 上传成功: {resp.status_code}')

                        # 发送开始打印命令
                        try:
                            start_url = f'http://{printer_addr}:7125/printer/print/start'
                            start_resp = requests.post(
                                start_url,
                                json={'filename': uploaded_path},
                                timeout=15
                            )
                            if start_resp.status_code in (200, 201, 202):
                                result['printer_result']['message'] += '，打印机已开始运行'
                                print(f'[打印] 打印机启动命令发送成功')

                                # [已移除] 不再需要后台常驻监控 (fluidd_tray_monitor)
                                # tray_err = self._launch_tray_monitor(printer_addr, head_addr)
                                # if tray_err:
                                #     print(f'[打印] 托盘进程启动失败: {tray_err}')
                                # else:
                                #     print(f'[打印] 托盘监听进程已启动')
                            else:
                                err = f'启动打印失败: Moonraker返回{start_resp.status_code}'
                                result['printer_result']['message'] += f'，但{err}'
                                errors.append(f'打印机: {err}')
                                print(f'[打印] {err}: {start_resp.text[:200]}')
                        except requests.exceptions.ConnectionError:
                            err = '启动打印失败: 无法连接(启动命令)'
                            result['printer_result']['message'] += f'，但{err}'
                            errors.append(f'打印机: {err}')
                        except Exception as e:
                            result['printer_result']['message'] += f'，但启动命令异常: {e}'
                            errors.append(f'打印机: 启动打印异常: {e}')
                            print(f'[打印] 启动打印异常: {e}')
                    else:
                        err_msg = f'Moonraker 返回 {resp.status_code}'
                        try:
                            err_detail = resp.json()
                            if isinstance(err_detail, dict):
                                err_msg += f': {err_detail.get("error", resp.text[:200])}'
                        except Exception:
                            err_msg += f': {resp.text[:200]}'
                        result['printer_result'] = {'success': False, 'message': err_msg}
                        errors.append(f'打印机: {err_msg}')
                        print(f'[打印] GCode 上传失败: {err_msg}')
                except requests.exceptions.ConnectionError:
                    msg = f'无法连接到打印机 ({printer_addr}:7125)'
                    result['printer_result'] = {'success': False, 'message': msg}
                    errors.append(f'打印机: {msg}')
                    print(f'[打印] {msg}')
                except requests.exceptions.Timeout:
                    msg = f'连接打印机超时 ({printer_addr}:7125)'
                    result['printer_result'] = {'success': False, 'message': msg}
                    errors.append(f'打印机: {msg}')
                    print(f'[打印] {msg}')
                except Exception as e:
                    msg = f'上传 GCode 异常: {e}'
                    result['printer_result'] = {'success': False, 'message': msg}
                    errors.append(f'打印机: {msg}')
                    print(f'[打印] {msg}')
                    traceback.print_exc()
        else:
            errors.append('打印机: 未配置地址')

        # ---- 5. 上传 _temp.zip 到 3D 打印机 (Moonraker) ----
        if printer_addr and zip_path:
            try:
                moonraker_url = f'http://{printer_addr}:7125/server/files/upload'
                print(f'[打印] 上传 _temp.zip 到 Moonraker: {moonraker_url}')
                print(f'[打印] 文件: {zip_path}')

                with open(zip_path, 'rb') as f:
                    resp = requests.post(
                        moonraker_url,
                        files={'file': ('_temp.zip', f, 'application/zip')},
                        timeout=60
                    )

                if resp.status_code in (200, 201, 202):
                    print(f'[打印] _temp.zip 上传成功: {resp.status_code}')
                else:
                    err_msg = f'Moonraker 返回 {resp.status_code}'
                    try:
                        err_msg += f': {resp.text[:200]}'
                    except Exception:
                        pass
                    errors.append(f'_temp.zip: {err_msg}')
                    print(f'[打印] _temp.zip 上传失败: {err_msg}')
            except requests.exceptions.ConnectionError:
                print(f'[打印] 无法连接 Moonraker 上传 _temp.zip')
                errors.append('_temp.zip: 无法连接 Moonraker')
            except Exception as e:
                print(f'[打印] _temp.zip 上传异常: {e}')
                errors.append(f'_temp.zip: {e}')

        # ---- 6. 汇总结果 ----
        result['detail'] = '；'.join(errors) if errors else '全部上传成功'
        result['success'] = len(errors) == 0

        if not result['success']:
            result['error'] = result['detail']

        print(f'[打印] 完成. success={result["success"]}, detail={result["detail"]}')
        return result

    def planar_gcode_upload(self, gcode_content):
        """上传平面打印 GCode 到 3D 打印机（Klipper/Moonraker）。

        以 '2D_' 前缀命名 GCode 文件，用于区分 2D 平面打印。

        参数:
            gcode_content: str，GCode 文本内容

        返回 {success, error, gcode_name}。
        """
        import requests
        import uuid

        try:
            settings = self.load_printer_settings()
            if not settings.get('success'):
                return {'success': False, 'error': '无法读取打印机设置'}
            s = settings.get('settings', {})
            printer_addr = (s.get('printerAddress') or '').strip()

            if not printer_addr:
                return {'success': False, 'error': '未配置打印机地址'}

            # 以 2D_ 前缀命名 GCode 文件
            unique_id = str(uuid.uuid4())[:8]
            gcode_name = f'2D_FLAT_PRINT_{unique_id}.gcode'

            # 写入临时文件
            tmp_dir = self.project_dir if hasattr(self, 'project_dir') and self.project_dir else os.path.expanduser('~')
            tmp_path = os.path.join(tmp_dir, gcode_name)
            with open(tmp_path, 'w', encoding='utf-8') as f:
                f.write(gcode_content)

            # 上传到 Moonraker
            moonraker_url = f'http://{printer_addr}:7125/server/files/upload'
            print(f'[平面打印] 上传 GCode 到 Moonraker: {moonraker_url}')
            print(f'[平面打印] 文件: {tmp_path}')

            with open(tmp_path, 'rb') as f:
                resp = requests.post(
                    moonraker_url,
                    files={'file': (gcode_name, f, 'application/octet-stream')},
                    timeout=30
                )

            # 清理临时文件
            try:
                os.remove(tmp_path)
            except Exception:
                pass

            if resp.status_code in (200, 201, 202):
                print(f'[平面打印] GCode 上传成功: {resp.status_code}')
                return {
                    'success': True,
                    'gcode_name': gcode_name,
                }
            else:
                err_msg = f'Moonraker 返回 {resp.status_code}'
                try:
                    err_detail = resp.json()
                    if isinstance(err_detail, dict):
                        err_msg += f': {err_detail.get("error", resp.text[:200])}'
                except Exception:
                    err_msg += f': {resp.text[:200]}'
                print(f'[平面打印] GCode 上传失败: {err_msg}')
                return {'success': False, 'error': err_msg}

        except requests.exceptions.ConnectionError:
            msg = f'无法连接到打印机 ({printer_addr}:7125)'
            print(f'[平面打印] {msg}')
            return {'success': False, 'error': msg}
        except Exception as e:
            print(f'[平面打印] 上传异常: {e}')
            import traceback
            traceback.print_exc()
            return {'success': False, 'error': str(e)}

    def _resolve_inkjet_config_name(self, config_name=None):
        """当前喷墨配置名：显式参数 > 最近一次加载/保存的配置 > MKP standard。"""
        name = (config_name or '').strip() if isinstance(config_name, str) else ''
        if not name:
            name = getattr(self, '_current_inkjet_config', None) or 'MKP standard'
        return name

    def _read_inkjet_config(self, config_name=None, inkjet=None):
        """Read inkjet settings. An inline dict (the Orca preset values) wins over the
        legacy Printsetting/*.json file, which is only kept as a fallback."""
        import json as _json
        import time as _time
        if isinstance(inkjet, dict) and inkjet:
            if float(inkjet.get('density') or 1.0) > 1.0:
                print('[inkjet-config] 浓度超上限(>1.0)，内核已饱和，按 1.0 处理', flush=True)
            print('[inkjet-config] inline Orca preset: density=%s speed=%s cmy=%s'
                  % (inkjet.get('density'), inkjet.get('speed'), inkjet.get('cmy')), flush=True)
            return '<orca-preset>', {'inkjet': dict(inkjet)}
        name = self._resolve_inkjet_config_name(config_name)
        cfg = {}
        try:
            from pathlib import Path
            cfg_path = Path.home() / 'Documents' / 'MKPSpectrum' / 'Printsetting' / (name + '.json')
            if cfg_path.exists():
                with open(str(cfg_path), 'r', encoding='utf-8') as cf:
                    cfg = _json.load(cf) or {}
                mtime = _time.strftime('%H:%M:%S', _time.localtime(cfg_path.stat().st_mtime))
            else:
                mtime = '缺失'
        except Exception as e:
            print(f'[喷墨配置] 读取失败（{name}）: {e}')
            mtime = '读取异常'
        _ij = (cfg or {}).get('inkjet', {}) or {}
        print(f'[喷墨配置] 使用 {name}.json (磁盘 mtime {mtime}) '
              f'density={_ij.get("density")} speed={_ij.get("speed")} '
              f'cmy={_ij.get("cmy")}')
        return name, cfg

    def _inkjet_motion_params(self, inkjet_range, config_name=None, inkjet=None):
        """把喷墨配置翻译成 strip_processor 需要的运动参数；预览和打印共用同一份。"""
        _name, cfg = self._read_inkjet_config(config_name, inkjet)
        ij = cfg.get('inkjet', {}) or {}
        off = ij.get('offset', {}) or {}
        cmy = ij.get('cmy', {}) or {}
        density_val = ij.get('density', 0.5)
        return {
            'inkjet_range': inkjet_range,
            'offset_x': float(off.get('x', 0) or 0),
            'offset_y': float(off.get('y', 0) or 0),
            'shear_mm': float(ij.get('shear_mm', 0) or 0),
            'inkjet_density': int(round(min(1.0, max(0.05, float(density_val))) * 100)),  # 内核 blend=100-density，>=1.0 已饱和
            'cmy_c': float(cmy.get('c', 1.0)),
            'cmy_m': float(cmy.get('m', 1.0)),
            'cmy_y': float(cmy.get('y', 1.0)),
            'cmy_saturation': float(cmy.get('saturation', 0.0)),
            'cmy_brightness': float(cmy.get('brightness', 0.0)),
            'contrast': float(ij.get('contrast', 1.0)),
        }

    def planar_strip_preview(self, png_base64, config_name=None, inkjet=None):
        """保存平面预览和按发送路径生成的满幅 MBD 文件。

        返回 {success, blocks, strips}。
        """
        import base64
        import io
        import os
        import shutil
        from PIL import Image

        from flat_preset import prepare_planar_macros
        try:
            prepare_planar_macros(inkjet)
        except ValueError as e:
            return {'success': False, 'error': str(e)}

        # ---- 目录准备 ----
        preview_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Preview')
        segment_temp = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Texture/Segment/_temp')
        for d in [preview_dir, segment_temp]:
            if os.path.exists(d):
                shutil.rmtree(d, ignore_errors=True)
        os.makedirs(preview_dir, exist_ok=True)

        # ---- 解码 + 保存 layer_0000.png ----
        try:
            if ',' in png_base64:
                png_base64 = png_base64.split(',', 1)[1]
            img_data = base64.b64decode(png_base64)
            img = Image.open(io.BytesIO(img_data)).convert('RGBA')
            w, h = img.size
            if w != h:
                return {'success': False, 'error': f'图像必须为正方形，当前 {w}x{h}'}
        except Exception as e:
            return {'success': False, 'error': f'图像解码失败: {e}'}

        layer_path = os.path.join(preview_dir, 'layer_0000.png')
        img.save(layer_path, compress_level=1)

        layer_dir = os.path.join(segment_temp, '0000')
        os.makedirs(layer_dir, exist_ok=True)
        printer_result = self.load_printer_settings()
        printer_settings = printer_result.get('settings', {}) if printer_result.get('success') else {}
        inkjet_range = printer_settings.get('inkjetRange') or {
            'xMin': 10, 'xMax': 260, 'yMin': 70, 'yMax': 250
        }
        # 预览必须和真正打印用同一份配置，否则浓度/剪切/CMY 全是默认值，看着像“配置没生效”。
        motion = self._inkjet_motion_params(inkjet_range, config_name, inkjet)
        from flat_dot_plate import write_blocks
        from strip_processor import BED_SIZE_MM, BLOCK_LEADIN_MM, apply_cmy_adjustment
        import numpy as np
        arr = apply_cmy_adjustment(np.array(img), motion['cmy_c'], motion['cmy_m'], motion['cmy_y'],
                                   motion['cmy_saturation'], motion['cmy_brightness'], motion['contrast'])
        try:
            blocks, strips = write_blocks(arr, layer_dir, BED_SIZE_MM, BLOCK_LEADIN_MM,
                                          motion['inkjet_density'], motion['shear_mm'],
                                          motion['offset_x'], motion['offset_y'], inkjet_range)
        except (ValueError, RuntimeError, OSError) as exc:
            return {'success': False, 'error': str(exc)}
        if not blocks:
            return {'success': False, 'error': '画布无可打印内容'}
        total_blocks = len(blocks)

        print(f'[平面预览] Preview: {layer_path}')
        print(f'[平面预览] Segment: {layer_dir} ({total_blocks} MBD blocks)')
        return {
            'success': True,
            'blocks': total_blocks,
            'strips': strips,
            'preview_dir': preview_dir,
            'segment_dir': layer_dir,
        }

    @staticmethod
    def _planar_orca_host(expected_machine):
        """Use the selected Orca machine for each job, never a cached device address."""
        import json
        import os
        from pathlib import Path
        from urllib.parse import urlsplit

        root = Path(os.environ['APPDATA']) / 'OrcaSlicer'
        # Orca appends a checksum after the JSON document.
        text = (root / 'OrcaSlicer.conf').read_text(encoding='utf-8-sig')
        config, _ = json.JSONDecoder().raw_decode(text.lstrip())
        name = config.get('presets', {}).get('machine', '')
        if not name or Path(name).name != name:
            raise ValueError('Orca 当前没有有效的打印机预设')
        if name != expected_machine:
            raise ValueError('当前打印机与 Orca 发送目标不一致，请确认打印机预设后重试。')
        matches = [folder / 'machine' / (name + '.json')
                   for folder in (root / 'user').iterdir()
                   if (folder / 'machine' / (name + '.json')).is_file()]
        if len(matches) != 1:
            raise ValueError(f'Orca 打印机预设 {name} 匹配到 {len(matches)} 份 JSON，请检查配置')
        preset = json.loads(matches[0].read_text(encoding='utf-8-sig'))
        if preset.get('name') != name:
            raise ValueError('Orca 打印机预设名称与文件不一致')
        raw = (preset.get('print_host') or '').strip()
        url = urlsplit(raw if '://' in raw else 'http://' + raw)
        if (not url.hostname or url.scheme != 'http' or url.username is not None
                or url.port not in (None, 80, 7125) or url.path not in ('', '/')
                or url.query or url.fragment or any(c.isspace() for c in raw)):
            raise ValueError(f'Orca 预设 {name} 的 print_host 不是有效的 Moonraker 主机')
        return f'[{url.hostname}]' if ':' in url.hostname else url.hostname

    def planar_strip_slice(self, png_base64, z_height=0.0, substrate='paper', config_name=None, inkjet=None,
                           adjust_on_printer=False):
        """平面打印条带切割（整层量化、满幅分带、块合并、
        MBRUSH_UPLOAD、MBD转换、_temp.zip打包），作为单层"0000"处理，无擦塔。

        参数:
            png_base64: str, canvas 导出的 base64 PNG 数据（含 data:image/png;base64 前缀）
            z_height: legacy numeric offset; never combine with touchscreen positioning.
            adjust_on_printer: only for flat paper-mode jobs on an equipped U1.

        返回 {success, error, gcode_name, blocks, strips}。
        """
        substrate = 'plastic' if str(substrate).lower() == 'plastic' else 'paper'
        import base64
        import glob
        import io
        import os
        import uuid
        import math
        import zipfile
        import tempfile
        import shutil
        import numpy as np
        from PIL import Image
        from flat_dot_plate import HEAD_WIDTH_MM, STEP_MM, OVERLAP_MM, TAIL_MM, write_blocks
        from strip_processor import (
            BED_SIZE_MM, TRAVEL_SPEED_MM_S, TRAVEL_ACCEL_MM_S2, PRINT_SPEED_MM_S,
            HEAD_INITIAL_X_MM, HEAD_INITIAL_Y_MM, BLOCK_LEADIN_MM, _calculate_travel_time,
        )

        from flat_preset import prepare_planar_macros, height_ready, height_plan
        if type(adjust_on_printer) is not bool or (
                adjust_on_printer and (substrate != 'paper' or z_height != 0)):
            return {'success': False, 'height_error': 'mkpweb.thick_path'}
        try:
            expanded_grab, expanded_release = prepare_planar_macros(
                inkjet, z_height, plastic=(substrate == 'plastic'))
        except ValueError as e:
            return {'success': False, 'error': str(e)}

        if adjust_on_printer:
            try:
                expanded_grab, expanded_release = height_plan(expanded_grab, expanded_release)
            except ValueError:
                return {'success': False, 'height_error': 'mkpweb.thick_path'}

        LAYER_NAME = 'layer_0000'
        flat_tail_mm = TAIL_MM

        # ---- 1. 解码图像 ----
        try:
            if ',' in png_base64:
                png_base64 = png_base64.split(',', 1)[1]
            img_data = base64.b64decode(png_base64)
            img = Image.open(io.BytesIO(img_data)).convert('RGBA')
            full_arr = np.array(img).astype(np.uint8)
        except Exception as e:
            return {'success': False, 'error': f'图像解码失败: {e}'}

        h, w = full_arr.shape[:2]
        if w != h:
            return {'success': False, 'error': f'图像必须为正方形，当前 {w}x{h}'}
        img_size = w

        # ---- 2. 读取打印机配置 ----
        import requests
        try:
            settings = self.load_printer_settings()
            if not settings.get('success'):
                return {'success': False, 'error': '无法读取打印机设置'}
            s = settings.get('settings', {})
            printer_addr = self._planar_orca_host(inkjet['machine_name'])
            inkjet_range = s.get('inkjetRange') or {
                'xMin': 10, 'xMax': 260, 'yMin': 70, 'yMax': 250
            }
            range_x_min = float(inkjet_range['xMin'])
            range_x_max = float(inkjet_range['xMax'])
            range_y_min = float(inkjet_range['yMin'])
            range_y_max = float(inkjet_range['yMax'])
        except Exception as e:
            return {'success': False, 'error': f'读取设置失败: {e}'}

        if not printer_addr:
            return {'success': False, 'error': '未配置打印机地址'}

        if adjust_on_printer and not height_ready(requests, printer_addr):
            return {'success': False, 'height_error': 'mkpweb.thick_unavailable'}

        # ---- 3. 读取喷墨配置（XY偏移、浓度、打印速度，与 texture_generate_strips 一致）----
        head_ip = MBRUSH_USB_ADDRESS
        offset_x = 0.0
        offset_y = 0.0
        shear_mm = 0.0
        inkjet_density = 50
        print_speed = PRINT_SPEED_MM_S
        travel_speed = TRAVEL_SPEED_MM_S
        cmy_c = 1.0
        cmy_m = 1.0
        cmy_y = 1.0
        cmy_saturation = 0.0
        cmy_brightness = 0.0
        cmy_contrast = 1.0
        repeat_count = 1
        dry_time = 3
        drying_speed = 20.0
        drying_distance = 1.0
        drying_line_spacing = 0.3
        drying_pattern = 'grid'
        drying_wave_radius = 3.0
        drying_wave_segment = 5.0
        drying_partition_repeats = 10
        drying_partition_length = 10.0
        drying_partition_width = 5.0
        drying_tool = 0
        drying_temperature = 300
        _steelbrush_grab = 'GRAB_STEELBRUSH'
        _steelbrush_release = 'RELEASE_STEELBRUSH'
        try:
            # 必须读“当前配置”，不能再写死 MKP standard：用户保存/切换的配置名可能不是它。
            _cfg_name, cfg = self._read_inkjet_config(config_name, inkjet)
            if cfg:
                ij = cfg.get('inkjet', {})
                _steelbrush_grab = ij.get('steelbrush_grab_macro', _steelbrush_grab) or _steelbrush_grab
                _steelbrush_release = ij.get('steelbrush_release_macro', _steelbrush_release) or _steelbrush_release
                off = ij.get('offset', {})
                offset_x = float(off.get('x', 0))
                offset_y = float(off.get('y', 0))
                density_val = ij.get('density', 0.5)
                inkjet_density = int(round(min(1.0, max(0.05, float(density_val))) * 100))
                speed_val = ij.get('speed', 20)
                print_speed = float(speed_val)
                # 平行四边形剪切补偿（mm），补偿喷头倾斜
                shear_mm = float(ij.get('shear_mm', 0))
                # CMY 色调调节
                cmy = ij.get('cmy', {})
                cmy_c = float(cmy.get('c', 1.0))
                cmy_m = float(cmy.get('m', 1.0))
                cmy_y = float(cmy.get('y', 1.0))
                cmy_saturation = float(cmy.get('saturation', 0.0))
                cmy_brightness = float(cmy.get('brightness', 0.0))
                cmy_contrast = float(ij.get('contrast', 1.0))
                repeat_count = int(ij.get('repeat_count', 1))
                dry_time = int(ij.get('dry_time', 3))
                drying = ij.get('drying', {})
                drying_speed = max(0.1, float(drying.get('speed', 20)))
                drying_distance = max(0.0, float(drying.get('distance', 1)))
                drying_line_spacing = max(0.05, min(10.0, float(drying.get('line_spacing', 0.3))))
                drying_pattern = str(drying.get('pattern', 'grid') or 'grid').lower()
                drying_wave_radius = max(0.1, min(100.0, float(drying.get('wave_radius', 3.0))))
                drying_wave_segment = max(0.5, min(100.0, float(drying.get('wave_segment', 5.0))))
                drying_partition_repeats = max(1, min(1000, int(drying.get('partition_repeats', 10))))
                drying_partition_length = max(0.5, min(500.0, float(drying.get('partition_length', 10.0))))
                drying_partition_width = max(0.5, min(500.0, float(drying.get('partition_width', 5.0))))
                drying_tool = max(0, min(3, int(drying.get('tool', 0))))
                drying_temperature = max(0, min(500, int(drying.get('temperature', 300))))
                print(f'[平面打印] 喷墨配置: offset=({offset_x},{offset_y}), '
                      f'shear={shear_mm}mm, density={inkjet_density}%, speed={print_speed}mm/s, repeat={repeat_count}')
        except Exception as e:
            return {'success': False, 'error': f'读取 Orca 喷墨预设失败: {e}'}

        # ---- 4. CMY 色调调节 ----
        from strip_processor import apply_cmy_adjustment
        full_arr = apply_cmy_adjustment(full_arr, cmy_c, cmy_m, cmy_y,
                                         cmy_saturation, cmy_brightness, cmy_contrast)
        print(f'[平面打印] CMY 调节: C={cmy_c:.2f}, M={cmy_m:.2f}, Y={cmy_y:.2f}, '
              f'Sat={cmy_saturation:+.2f}, Bri={cmy_brightness:+.2f}, Contrast={cmy_contrast:.2f}')

        # ---- 5. 条带参数 ----
        scale = img_size / BED_SIZE_MM

        # 平面打印没有模型 G-code；塑料干燥路径由图片实际内容包围框拟合。
        _a16 = full_arr[:, :, 3:4].astype(np.uint16)
        _rgb_blended = (full_arr[:, :, :3].astype(np.uint16) * _a16 + 255 * (255 - _a16)) // 255
        content_mask = (full_arr[:, :, 3] > 0) & np.any(_rgb_blended < 255, axis=2)
        content_rows, content_cols = np.nonzero(content_mask)
        drying_bbox = None
        if content_cols.size and content_rows.size:
            drying_bbox = (
                max(0.0, float(content_cols.min()) / scale - 2.0),
                max(0.0, BED_SIZE_MM - float(content_rows.max() + 1) / scale - 2.0),
                min(BED_SIZE_MM, float(content_cols.max() + 1) / scale + 2.0),
                min(BED_SIZE_MM, BED_SIZE_MM - float(content_rows.min()) / scale + 2.0),
            )

        # ---- 5. 临时目录（MBD输出 + GCode临时文件）----
        tmp_dir = tempfile.mkdtemp(prefix='mkp_flat_')
        mbd_dir = os.path.join(tmp_dir, LAYER_NAME)
        # png_dir = os.path.join(tmp_dir, 'PNG')
        os.makedirs(mbd_dir, exist_ok=True)
        # os.makedirs(png_dir, exist_ok=True)

        try:
            all_blocks, active_strips = write_blocks(
                full_arr, mbd_dir, BED_SIZE_MM, BLOCK_LEADIN_MM,
                inkjet_density, shear_mm, offset_x, offset_y, inkjet_range)
        except (ValueError, RuntimeError, OSError) as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {'success': False, 'error': str(exc)}
        block_counter = len(all_blocks)
        # 逐块墨量统计：一眼看出 MBD 是否随「浓度/CMY」变化（排查“改了参数结果一样”）。
        try:
            _bits = 0; _total = 0
            for _f in glob.glob(os.path.join(mbd_dir, '*.mbd')):
                with open(_f, 'rb') as _fh:
                    _payload = np.frombuffer(_fh.read()[16:], np.uint8)
                _bits += int(np.unpackbits(_payload).sum())
                _total += _payload.size * 8
            if _total:
                print(f'[平面打印] MBD 墨量: {_bits / _total * 100:.2f}% ' 
                      f'(density={inkjet_density}, C={cmy_c:.2f} M={cmy_m:.2f} Y={cmy_y:.2f}, blocks={block_counter})')
        except Exception as _e:
            print(f'[平面打印] MBD 墨量统计失败: {_e}')

        if not all_blocks:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return {'success': False, 'error': '画布无可打印内容'}

        # ---- 7. 计算 block timing（与 _process_layer_core 一致）----
        prev_end_x = HEAD_INITIAL_X_MM
        prev_end_y = HEAD_INITIAL_Y_MM
        block_timings = []

        for blk in all_blocks:
            dx = blk['x_mm'] - prev_end_x
            dy = blk['y_mm'] - prev_end_y
            dist = math.sqrt(dx * dx + dy * dy)
            travel_time = _calculate_travel_time(dist)

            block_timings.append({
                'travel_s': round(travel_time, 4),
                'x_mm': blk['x_mm'],
                'y_mm': blk['y_mm'],
                'w_mm': blk['w_mm'],
                'file': blk['file'],
            })

            prev_end_x = blk['x_mm'] + blk['w_mm']
            prev_end_y = blk['y_mm']

        # ---- 8. 喷墨取放已在切片前按当前 Orca 预设展开并校验。----
        from flat_preset import without_extrusion
        from GCodeGenerator import _expand_macro
        current_z = z_height if z_height > 0.001 else 0.0
        expanded_steelbrush_grab = without_extrusion(_expand_macro(_steelbrush_grab, current_z))
        expanded_steelbrush_release = without_extrusion(_expand_macro(_steelbrush_release, current_z))

        # ---- 9. 生成 GCode（完全对齐 GCodeGenerator.process_gcode 第 1593-1616 行）----
        travel_feedrate = int(travel_speed * 60)
        print_feedrate = int(print_speed * 60)

        inkjet_speed_int = int(print_speed)

        gcode_lines = ['MKP_FLAT_CLEAR', 'G90'] if adjust_on_printer else []
        gcode_lines.append('CHECK_MOTORS_AND_HOME')
        if z_height != 0:
            gcode_lines.append(f'G1 Z{z_height + 62.9:.3f} F3000 ; 移动到 Z 高度（本底62.9 + 用户设置{z_height}）')
            gcode_lines.append('PAUSE ; 暂停，确认高度后继续')
        gcode_lines.extend([
            'UNZIP_TEMP',
        ])
        gcode_lines.extend([
            f'; Layer: {LAYER_NAME}',
            f'; Strips: {active_strips}, Blocks: {len(all_blocks)}',
            f'; Head: {HEAD_WIDTH_MM:.3f}mm, Step: {STEP_MM:.4f}mm, Overlap: {OVERLAP_MM:.4f}mm',
            f'; Travel speed: {travel_speed}mm/s, Print speed: {print_speed}mm/s',
            '; ---',
        ])

        gcode_lines.append('')
        gcode_lines.append(f'MBRUSH_FLUSH IP={head_ip} SPEED={inkjet_speed_int}  ; ensure constant-speed mode before grab')
        gcode_lines.append(';=== GRAB INKJET HEAD ===')
        gcode_lines.append(';=== NOZZLE CLEAN ===')
        gcode_lines.append('G4 P2000  ; 等待喷嘴冲洗 2 秒')
        gcode_lines.append('')
        if adjust_on_printer:
            gcode_lines.extend(['G90', 'MKP_INK_BEGIN'])
        gcode_lines.append(expanded_grab)
        if adjust_on_printer:
            start_x = all_blocks[0]['x_mm'] + offset_x
            start_y = all_blocks[0]['y_mm'] + offset_y
            gcode_lines.append(
                f'MKP_FLAT_ADJUST X={start_x:.3f} Y={start_y:.3f} '
                f'XMIN={range_x_min:.3f} XMAX={range_x_max:.3f} '
                f'YMIN={range_y_min:.3f} YMAX={range_y_max:.3f}')
        if z_height != 0:
            gcode_lines.append(f'G1 Z{z_height + 62.9:.3f} F3000 ; 确保 Z 高度（宏后）')

        gcode_lines.append(f';=== TEXTURE INKJET LAYER {LAYER_NAME} ===')

        for blk, tmg in zip(all_blocks, block_timings):
            x_start = blk['x_mm'] + offset_x
            x_end = blk['x_mm'] + blk['w_mm'] + offset_x
            y_pos = blk['y_mm'] + offset_y

            # Extra blank runout keeps deceleration away from the final firing rows.
            if not (x_end <= BED_SIZE_MM < x_end + flat_tail_mm):
                x_end += flat_tail_mm

            if adjust_on_printer and not (
                    max(10, range_x_min) <= x_start < x_end <= min(260, range_x_max)
                    and max(70, range_y_min) <= y_pos <= min(250, range_y_max)):
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return {'success': False, 'height_error': 'mkpweb.thick_path'}
            if (x_start < range_x_min or x_end > range_x_max or
                    y_pos < range_y_min or y_pos > range_y_max):
                print(f'[喷墨范围] 阻止平面打印GCode: '
                      f'X={x_start:.3f}-{x_end:.3f}, Y={y_pos:.3f}')
                continue

            gcode_lines.append(
                f'G1 X{x_start:.3f} Y{y_pos:.3f} F{travel_feedrate}'
                f'  ; travel {tmg["travel_s"]:.4f}s (block: {blk["file"]})'
            )
            gcode_lines.append('M400  ; 等待所有动作完成')
            gcode_lines.append(
                f'MBRUSH_UPLOAD IP={head_ip} FILE="{LAYER_NAME}/{blk["file"]}"'
            )
            gcode_lines.append(
                f'G1 X{x_end:.3f} Y{y_pos:.3f} F{print_feedrate}'
                f'  ; print {blk["w_mm"]:.3f}mm'
            )
            gcode_lines.append('M400  ; 等待所有动作完成')
            gcode_lines.append(f'G1 F{travel_feedrate}  ; 空驶速度')

        steelbrush_offset = (drying.get('steelbrush_offset') or {})
        steelbrush_dx = float(steelbrush_offset.get('x', 20) or 0)
        steelbrush_dy = float(steelbrush_offset.get('y', -10) or 0)
        # 塑料基材始终执行钢刷表面处理；不再受旧的 drying_enabled 开关影响。
        if substrate == 'plastic':
            # 塑料基材：钢刷沿内容区域执行表面处理路径。
            inkjet_start = next((i for i, line in enumerate(gcode_lines)
                                 if line.startswith(';=== TEXTURE INKJET')), None)
            inkjet_only = gcode_lines[inkjet_start:] if inkjet_start is not None else []
            gcode_lines.append(expanded_release)
            gcode_lines.append(';=== RELEASE INKJET HEAD CONFIRMED ===')
            gcode_lines.append(f'MBRUSH_ENCODER IP={head_ip}  ; restore encoder mode after head release')
            def _append_flat_drying_path(pass_no, path_dx=0.0, path_dy=0.0, path_dz=0.0):
                gcode_lines.append(f';=== SURFACE TREATMENT PATH PASS {pass_no} ===')
                gcode_lines.append(';TYPE:Surface treatment')
                if not drying_bbox:
                    gcode_lines.append('; no printable image bounds found')
                    return
                x_min, y_min, x_max, y_max = drying_bbox
                x_min = max(0.0, min(BED_SIZE_MM, x_min))
                x_max = max(0.0, min(BED_SIZE_MM, x_max))
                y_min = max(0.0, min(BED_SIZE_MM, y_min))
                y_max = max(0.0, min(BED_SIZE_MM, y_max))
                target_z = z_height + drying_distance + path_dz
                inkjet_clearance_z = z_height + 62.9
                dry_feedrate = int(round(drying_speed * 60.0))
                gcode_lines.append('G90  ; drying path uses absolute XYZ')
                gcode_lines.append(
                    f'G1 Z{target_z:.3f} F600  ; drying clearance above flat substrate')
                def emit_path(points):
                    if len(points) < 2:
                        return
                    for i, (px, py) in enumerate(points):
                        gcode_lines.append(f'G0 X{px + path_dx:.3f} Y{py + path_dy:.3f} F{travel_feedrate}' if i == 0 else
                                           f'G1 X{px + path_dx:.3f} Y{py + path_dy:.3f} F{dry_feedrate}')

                if drying_pattern == 'ring':
                    cx, cy = (x_min + x_max) * 0.5, (y_min + y_max) * 0.5
                    radius = min(x_max - x_min, y_max - y_min) * 0.5
                    r = radius
                    while r > 0.05:
                        n = max(32, int(2 * math.pi * r / 0.5))
                        emit_path([(cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n)) for i in range(n + 1)])
                        r -= drying_line_spacing
                elif drying_pattern == 'wave':
                    row = y_min
                    while row <= y_max + 1e-6:
                        length = x_max - x_min
                        n = max(2, int(math.ceil(length / 0.5)))
                        emit_path([(x_min + length * i / n, row + drying_wave_radius * math.sin(2 * math.pi * (x_min + length * i / n - x_min) / max(0.1, length))) for i in range(n + 1)])
                        row += drying_line_spacing
                elif drying_pattern == 'rect_wave':
                    # 45-degree staircase; each segment is at least 0.5 mm.
                    seg = max(0.5, drying_wave_segment)
                    x, y, direction = x_min, y_min, 1
                    points = [(x, y)]
                    while x < x_max - 1e-6 and y < y_max - 1e-6:
                        nx = min(x_max, x + seg)
                        points.append((nx, y)); x = nx
                        ny = min(y_max, y + seg)
                        points.append((x, ny)); y = ny
                    emit_path(points)
                elif drying_pattern == 'partition':
                    cell_w, cell_h = drying_partition_length, drying_partition_width
                    y_cell = y_min
                    row_idx = 0
                    while y_cell < y_max - 1e-6:
                        y_next = min(y_max, y_cell + cell_h)
                        x_positions = []
                        x_cell = x_min
                        while x_cell < x_max - 1e-6:
                            x_next = min(x_max, x_cell + cell_w)
                            x_positions.append((x_cell, x_next))
                            x_cell = x_next
                        if row_idx % 2:
                            x_positions.reverse()
                        for cell_x0, cell_x1 in x_positions:
                            yy = (y_cell + y_next) * 0.5
                            for pass_idx in range(drying_partition_repeats):
                                emit_path([(cell_x0, yy), (cell_x1, yy)] if pass_idx % 2 == 0 else [(cell_x1, yy), (cell_x0, yy)])
                        y_cell = y_next
                        row_idx += 1
                else:
                    # x+y=c and x-y=c form perpendicular 45-degree hatch passes.
                    # For a 45-degree line family, delta-c is normal spacing * sqrt(2).
                    for slope, lower, upper in (
                        (-1, x_min + y_min, x_max + y_max),
                        (1, x_min - y_max, x_max - y_min),
                    ):
                        step = drying_line_spacing * math.sqrt(2.0)
                        offsets = [lower + i * step for i in range(int((upper - lower) / step) + 1)]
                        if upper - offsets[-1] > 1e-6:
                            offsets.append(upper)
                        for index, offset in enumerate(offsets):
                            if slope == -1:
                                start_x = max(x_min, offset - y_max)
                                end_x = min(x_max, offset - y_min)
                                start_y, end_y = offset - start_x, offset - end_x
                            else:
                                start_x = max(x_min, offset + y_min)
                                end_x = min(x_max, offset + y_max)
                                start_y, end_y = start_x - offset, end_x - offset
                            if end_x - start_x < 1e-6:
                                continue
                            if index % 2:
                                start_x, end_x = end_x, start_x
                                start_y, end_y = end_y, start_y
                            emit_path([(start_x, start_y), (end_x, end_y)])
                gcode_lines.append(
                    f'G1 Z{inkjet_clearance_z:.3f} F600  ; restore inkjet-head clearance')
                gcode_lines.append(f';=== SURFACE TREATMENT PATH PASS {pass_no} END ===')

            # 先暂存钢刷段；此函数位于喷墨段生成之后，稍后整体移动到喷墨头取得之前。
            steelbrush_block_start = len(gcode_lines)
            gcode_lines.append(';=== GRAB STEELBRUSH ===')
            gcode_lines.append(expanded_steelbrush_grab)
            gcode_lines.append('SET_VELOCITY_LIMIT ACCEL=20000  ; surface treatment acceleration 20k')
            gcode_lines.append(f';=== STEELBRUSH DRYING PATH OFFSET X{steelbrush_dx:g} Y{steelbrush_dy:g} ===')
            steelbrush_dz = float(steelbrush_offset.get('z', 0) or 0)
            _append_flat_drying_path('STEELBRUSH', steelbrush_dx, steelbrush_dy, steelbrush_dz)
            gcode_lines.append(';=== RELEASE STEELBRUSH ===')
            gcode_lines.append(expanded_steelbrush_release)
            steelbrush_block = gcode_lines[steelbrush_block_start:]
            del gcode_lines[steelbrush_block_start:]
            inkjet_marker = next((i for i, line in enumerate(gcode_lines)
                                  if line.startswith(';=== GRAB INKJET HEAD ===')), len(gcode_lines))
            gcode_lines[inkjet_marker:inkjet_marker] = steelbrush_block
            for pass_idx in range(1, repeat_count):
                gcode_lines.append(f';=== INKJET PASS {pass_idx + 1}/{repeat_count} ===')
                gcode_lines.append(f'MBRUSH_FLUSH IP={head_ip} SPEED={inkjet_speed_int}  ; ensure constant-speed mode before grab')
                gcode_lines.append(';=== GRAB INKJET HEAD ===')
                gcode_lines.append(expanded_grab)
                if z_height != 0:
                    gcode_lines.append(
                        f'G1 Z{z_height + 62.9:.3f} F3000 ; ensure flat print Z height')
                gcode_lines.extend(inkjet_only)
                gcode_lines.append(expanded_release)
                gcode_lines.append(';=== RELEASE INKJET HEAD CONFIRMED ===')
                gcode_lines.append(f'MBRUSH_ENCODER IP={head_ip}  ; restore encoder mode after head release')
            # 表面处理只执行钢刷段；不再生成旧的喷墨干燥路径或加热头指令。
            gcode_lines.append(f';=== END INKJET {repeat_count} PASSES ===')

        # 纸质基材：第 2+ 次喷墨前继续使用辅助风扇吹干。
        elif repeat_count > 1:
            # 提取纯喷墨移动行（不含取放宏）
            inkjet_start = None
            for i, line in enumerate(gcode_lines):
                if line.startswith(';=== TEXTURE INKJET'):
                    inkjet_start = i
                    break
            if inkjet_start is not None:
                inkjet_only = gcode_lines[inkjet_start:]
                for pass_idx in range(1, repeat_count):
                    gcode_lines.append('')
                    gcode_lines.append(f';=== REPEAT INKJET PASS {pass_idx + 1}/{repeat_count} ===')
                    if adjust_on_printer:
                        gcode_lines.append('MKP_FLAT_LIFT')
                    gcode_lines.append('M106 P2 S255  ; 风扇全开（吹干墨水）')
                    gcode_lines.append('G1 X251 F3000  ; 去躲风位X251')
                    gcode_lines.append('G1 Y150 F3000  ; 中间安全位Y150')
                    gcode_lines.append('G1 Y20 F3000  ; 去躲风位Y20')
                    gcode_lines.append('G4 P{}  ; 等待 {} 秒'.format(dry_time * 1000, dry_time))
                    gcode_lines.append('M106 P2 S0  ; 关闭风扇')
                    gcode_lines.append('G1 Y150 F3000  ; 退出躲风位')
                    if adjust_on_printer:
                        gcode_lines.append('MKP_FLAT_RESTORE')
                    gcode_lines.extend(inkjet_only)
            gcode_lines.append(f';=== END INKJET {repeat_count} PASSES ===')

        # 塑料路径已在每遍末尾放回；纸质路径在所有重复结束后只放回一次。
        if substrate != 'plastic':
            if adjust_on_printer:
                gcode_lines.append('MKP_FLAT_REMOVE')
            gcode_lines.append(expanded_release)
            if adjust_on_printer:
                gcode_lines.extend(['M400', 'MKP_INK_END', 'MKP_FLAT_DONE'])
            gcode_lines.append(';=== RELEASE INKJET HEAD ===')

        gcode_lines.append('G1 Y135 F3000  ; 先Y向上退离喷墨头底座安全位')
        gcode_lines.append('G1 X2 F3000  ; 再X归零（向左）')
        gcode_lines.append('G1 Y2 F3000  ; 最后Y归零（向下）')
        gcode_lines.append('CLEAN_GCODE  ; clean old 2D flat print files on printer')
        gcode_lines.append('SET_IDLE_TIMEOUT TIMEOUT=2147483647  ; 闲置超时设极大值，保持电机使能，免去下次G28')
        # M84 removed: CHECK_MOTORS_AND_HOME 会自动判断电机状态

        gcode = '\n'.join(gcode_lines)

        # ---- 9. 保存 GCode 到 Gcode 目录（与纹理切片一致）----
        unique_id = uuid.uuid4().hex[:8]
        gcode_name = f'2D_flat_print_{unique_id}.gcode'
        gcode_dir = os.path.expanduser('~/Documents/MKPSpectrum/Temp/Gcode')
        os.makedirs(gcode_dir, exist_ok=True)

        # 清理旧的 2D 平面打印 GCode
        for _old in glob.glob(os.path.join(gcode_dir, '2D_FLAT_PRINT_*.gcode')):
            try:
                os.remove(_old)
                print(f'[平面打印] 清理旧 GCode: {os.path.basename(_old)}')
            except Exception:
                pass

        gcode_path = os.path.join(gcode_dir, gcode_name)
        with open(gcode_path, 'w', encoding='utf-8') as f:
            f.write(gcode)
        print(f'[平面打印] GCode 已保存: {gcode_path}')

        # ---- 10. 打包 _temp.zip（与 texture_generate_strips 一致）----
        zip_path = os.path.join(gcode_dir, '_temp.zip')
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(tmp_dir):
                for fn in files:
                    fp = os.path.join(root, fn)
                    zf.write(fp, os.path.relpath(fp, tmp_dir))
        print(f'[平面打印] _temp.zip 打包完成: {zip_path} ({len(all_blocks)} blocks)')

        # ---- 11. 先上传 _temp.zip（喷墨头需要先拿到 MBD 数据）----
        result = {
            'success': False,
            'printer_result': None,
            'inkjet_result': None,
            'detail': ''
        }
        errors = []
        zip_ok = True

        if printer_addr and os.path.exists(zip_path):
            try:
                moonraker_url = f'http://{printer_addr}:7125/server/files/upload'
                print(f'[平面打印] 上传 _temp.zip 到 Moonraker: {moonraker_url}')

                with open(zip_path, 'rb') as f:
                    resp = requests.post(
                        moonraker_url,
                        files={'file': ('_temp.zip', f, 'application/zip')},
                        timeout=60
                    )

                if resp.status_code in (200, 201, 202):
                    result['inkjet_result'] = {
                        'success': True,
                        'message': f'MBD 块已打包上传 (_temp.zip, {len(all_blocks)} blocks)'
                    }
                    print(f'[平面打印] _temp.zip 上传成功')
                else:
                    err_msg = f'Moonraker 返回 {resp.status_code}'
                    try:
                        err_msg += f': {resp.text[:200]}'
                    except Exception:
                        pass
                    result['inkjet_result'] = {'success': False, 'message': err_msg}
                    errors.append(f'_temp.zip: {err_msg}')
                    zip_ok = False
                    print(f'[平面打印] _temp.zip 上传失败: {err_msg}')
            except requests.exceptions.ConnectionError:
                print(f'[平面打印] 无法连接 Moonraker 上传 _temp.zip')
                errors.append('_temp.zip: 无法连接 Moonraker')
                result['inkjet_result'] = {'success': False, 'message': '无法连接 Moonraker'}
                zip_ok = False
            except Exception as e:
                print(f'[平面打印] _temp.zip 上传异常: {e}')
                errors.append(f'_temp.zip: {e}')
                result['inkjet_result'] = {'success': False, 'message': str(e)}
                zip_ok = False
        else:
            result['inkjet_result'] = {
                'success': True,
                'message': f'MBD 块已打包 (_temp.zip, {len(all_blocks)} blocks)'
            }

        # ---- 12. 上传 GCode + 启动打印（zip 成功后执行）----
        if zip_ok and printer_addr:
            try:
                moonraker_url = f'http://{printer_addr}:7125/server/files/upload'
                print(f'[平面打印] 上传 GCode 到 Moonraker: {moonraker_url}')

                with open(gcode_path, 'rb') as f:
                    resp = requests.post(
                        moonraker_url,
                        files={'file': (gcode_name, f, 'application/octet-stream')},
                        timeout=30
                    )

                if resp.status_code in (200, 201, 202):
                    uploaded_path = gcode_name
                    try:
                        resp_json = resp.json()
                        if isinstance(resp_json, dict):
                            item = resp_json.get('item') or resp_json.get('result') or {}
                            uploaded_path = item.get('path', gcode_name)
                            print(f'[平面打印] Moonraker 返回路径: {uploaded_path}')
                    except Exception:
                        pass

                    result['printer_result'] = {
                        'success': True,
                        'message': f'GCode 已上传至打印机 ({gcode_name})'
                    }
                    print(f'[平面打印] GCode 上传成功: {resp.status_code}')

                    # 发送开始打印命令
                    try:
                        start_url = f'http://{printer_addr}:7125/printer/print/start'
                        start_resp = requests.post(
                            start_url,
                            json={'filename': uploaded_path},
                            timeout=15
                        )
                        if start_resp.status_code in (200, 201, 202):
                            result['printer_result']['message'] += '，打印机已开始运行'
                            print(f'[平面打印] 打印机启动命令发送成功')
                        else:
                            err = f'启动打印失败: Moonraker返回{start_resp.status_code}'
                            result['printer_result']['message'] += f'，但{err}'
                            errors.append(f'打印机: {err}')
                            print(f'[平面打印] {err}: {start_resp.text[:200]}')
                    except requests.exceptions.ConnectionError:
                        err = '启动打印失败: 无法连接(启动命令)'
                        result['printer_result']['message'] += f'，但{err}'
                        errors.append(f'打印机: {err}')
                    except Exception as e:
                        result['printer_result']['message'] += f'，但启动命令异常: {e}'
                        errors.append(f'打印机: 启动打印异常: {e}')
                        print(f'[平面打印] 启动打印异常: {e}')
                else:
                    err_msg = f'Moonraker 返回 {resp.status_code}'
                    try:
                        err_detail = resp.json()
                        if isinstance(err_detail, dict):
                            err_msg += f': {err_detail.get("error", resp.text[:200])}'
                    except Exception:
                        err_msg += f': {resp.text[:200]}'
                    result['printer_result'] = {'success': False, 'message': err_msg}
                    errors.append(f'打印机: {err_msg}')
                    print(f'[平面打印] GCode 上传失败: {err_msg}')
            except requests.exceptions.ConnectionError:
                msg = f'无法连接到打印机 ({printer_addr}:7125)'
                result['printer_result'] = {'success': False, 'message': msg}
                errors.append(f'打印机: {msg}')
                print(f'[平面打印] {msg}')
            except requests.exceptions.Timeout:
                msg = f'连接打印机超时 ({printer_addr}:7125)'
                result['printer_result'] = {'success': False, 'message': msg}
                errors.append(f'打印机: {msg}')
                print(f'[平面打印] {msg}')
            except Exception as e:
                msg = f'上传 GCode 异常: {e}'
                result['printer_result'] = {'success': False, 'message': msg}
                errors.append(f'打印机: {msg}')
                print(f'[平面打印] {msg}')
                import traceback
                traceback.print_exc()
        elif not zip_ok:
            result['printer_result'] = {
                'success': False,
                'message': '因 _temp.zip 上传失败，跳过 GCode 上传和打印'
            }
            errors.append('打印机: 因 _temp.zip 上传失败，未执行 GCode 上传')
        elif not printer_addr:
            errors.append('打印机: 未配置地址')
        # try:
        #     # 导出 PNG 到项目 PNG 目录供检查
        #     debug_png_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'PNG', 'strips')
        #     if os.path.exists(debug_png_dir):
        #         shutil.rmtree(debug_png_dir, ignore_errors=True)
        #     os.makedirs(os.path.dirname(debug_png_dir), exist_ok=True)
        #     shutil.copytree(png_dir, debug_png_dir)
        #     print(f'[平面打印] 条带 PNG 已导出: {debug_png_dir}')
        # except Exception as e:
        #     print(f'[平面打印] PNG 导出失败: {e}')
        try:
            shutil.rmtree(tmp_dir)
        except Exception:
            pass

        # ---- 12. 汇总 ----
        result['detail'] = '；'.join(errors) if errors else '全部上传成功'
        result['success'] = len(errors) == 0
        if not result['success']:
            result['error'] = result['detail']

        result['blocks'] = len(all_blocks)
        result['strips'] = active_strips
        print(f'[平面打印] 完成. success={result["success"]}, '
              f'blocks={len(all_blocks)}, strips={active_strips}, detail={result["detail"]}')
        return result


def get_frontend_path(startup_mkp=None):
    if getattr(sys, 'frozen', False):
        base_path = sys._MEIPASS
    else:
        base_path = os.path.dirname(os.path.abspath(__file__))
    frontend_dir = os.path.join(base_path, 'frontend')
    html_path = os.path.join(frontend_dir, 'index.html')
    return html_path


def on_loaded(api, window, pending_mkp=None):
    """窗口加载完成时触发"""
    print('[事件] 窗口加载完成，设置API窗口引用')
    api.set_window(window)
    # 确保默认配置存在
    api.ensure_default_config()
    # [已移除] 不再需要后台常驻监控 (fluidd_tray_monitor)
    # api._start_tray_if_configured()

    # 双击 .mkp 文件关联打开：前端就绪后注入加载逻辑
    if pending_mkp:
        escaped_path = pending_mkp.replace('\\', '\\\\').replace("'", "\\'")
        js = (
            "setTimeout(async function(){"
            "try{"
            "var r=await pywebview.api.load_mkp_project('" + escaped_path + "');"
            "if(r&&r.success){"
            "var app=window._app||window.bp||null;"
            "if(!app){console.error('MKP app instance not ready');return;}"
            "app.switchToPrepare();"
            "app.loadProject(r.project);"
            "app._currentMkpPath='" + escaped_path + "';"
            "pywebview.api.add_recent_project('" + escaped_path + "').catch(function(){});"
            "}"
            "}catch(e){console.error('MKP load error:',e);}"
            "},500);"
        )
        try:
            window.evaluate_js(js)
        except Exception as e:
            print(f'[启动] 注入MKP加载脚本失败: {e}')


def _get_config_dir():
    """获取 Documents\\MKPSpectrum 目录，不存在则创建。"""
    docs = os.path.join(os.path.expanduser('~'), 'Documents', 'MKPSpectrum')
    os.makedirs(docs, exist_ok=True)
    return docs

def _get_config():
    """读取 Documents\\MKPSpectrum\\config.json。"""
    config_path = os.path.join(_get_config_dir(), 'config.json')
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def _save_config(config):
    """写回 config.json。"""
    config_path = os.path.join(_get_config_dir(), 'config.json')
    with open(config_path, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=2, ensure_ascii=False)

def _get_mkp_progids():
    """找出所有与 .mkp 关联的 ProgID。

    覆盖三条路径：
    1. HKCR\\.mkp / HKCU\\Software\\Classes\\.mkp 的默认值
    2. HKCR\\.mkp\\OpenWithProgids / HKCU 对应路径
    3. FileExts\\.mkp\\UserChoice 的 ProgId（打开方式）
    4. FileExts\\.mkp\\OpenWithProgids
    """
    progids = set()

    # 1. 标准关联：.mkp 默认值 及 OpenWithProgids
    for hkey in (winreg.HKEY_CURRENT_USER, winreg.HKEY_CLASSES_ROOT):
        try:
            with winreg.OpenKey(hkey, r'.mkp') as key:
                progid, _ = winreg.QueryValueEx(key, '')
                if progid:
                    progids.add(progid)
        except (FileNotFoundError, OSError):
            pass
        try:
            with winreg.OpenKey(hkey, r'.mkp\OpenWithProgids') as key:
                for i in range(winreg.QueryInfoKey(key)[1]):
                    name, value, _ = winreg.EnumValue(key, i)
                    if value or name:
                        progids.add(name)
        except (FileNotFoundError, OSError):
            pass

    # 2. 用户通过"打开方式"设置的关联（优先级最高）
    cu_base = r'Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.mkp'
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cu_base + r'\UserChoice') as key:
            progid, _ = winreg.QueryValueEx(key, 'ProgId')
            if progid:
                progids.add(progid)
    except (FileNotFoundError, OSError):
        pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cu_base + r'\OpenWithProgids') as key:
            for i in range(winreg.QueryInfoKey(key)[1]):
                name, value, _ = winreg.EnumValue(key, i)
                if value or name:
                    progids.add(name)
    except (FileNotFoundError, OSError):
        pass

    # 兜底
    if not progids:
        progids.add('MKPSpectrum.mkp')
    return progids

def ensure_mkp_file_icon():
    """启动时确保 .mkp 文件图标正确（即使之前已标记过也会校验修复）。"""
    try:
        # 解析图标路径：兼容 onedir / onefile / 源码运行
        ico_path = None
        candidates = []
        if getattr(sys, 'frozen', False):
            meipass = getattr(sys, '_MEIPASS', None)
            if meipass:
                candidates.append(os.path.join(meipass, 'MKPProgram.ico'))
            candidates.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'MKPProgram.ico'))
            # onedir 模式下 _internal 子目录
            candidates.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), '_internal', 'MKPProgram.ico'))
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'MKPProgram.ico'))
        for c in candidates:
            if c and os.path.exists(c):
                ico_path = os.path.abspath(c)
                break
        if not ico_path:
            return

        # Explorer 要求 DefaultIcon 值为 "路径,0"
        ico_value = f'{ico_path},0'

        # 即使 config 已标记，也要校验注册表是否真的正确；不正确则修复
        config = _get_config()
        already_flag = bool(config.get('icon_registered'))

        # 先检查是否已全部正确，若正确则直接补标记后返回
        def _is_correct(key_path):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as k:
                    cur, _ = winreg.QueryValueEx(k, '')
                    return cur == ico_value or cur == ico_path
            except FileNotFoundError:
                return False
            except OSError:
                return False

        progids = _get_mkp_progids()
        # 确保核心 ProgID 也在集合中，保证新安装时图标能写到正确位置
        progids.add('MKPSpectrum.Project')
        all_correct = all(_is_correct(rf'Software\Classes\{pid}\DefaultIcon') for pid in progids)
        all_correct = all_correct and _is_correct(r'Software\Classes\.mkp\DefaultIcon')
        all_correct = all_correct and _is_correct(r'Software\Classes\MKPSpectrum.Project\DefaultIcon')
        if all_correct and already_flag:
            return

        print(f'[icon] 找到 ProgID: {progids}  图标: {ico_value}')
        need_refresh = False

        for progid in progids:
            key_path = rf'Software\Classes\{progid}\DefaultIcon'
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                try:
                    current, _ = winreg.QueryValueEx(key, '')
                except FileNotFoundError:
                    current = None
                if current != ico_value and current != ico_path:
                    print(f'[icon] 写入 {key_path} = {ico_value}')
                    winreg.SetValueEx(key, '', 0, winreg.REG_SZ, ico_value)
                    need_refresh = True
                else:
                    if current == ico_path:
                        # 修正为带 ,0 的规范写法
                        winreg.SetValueEx(key, '', 0, winreg.REG_SZ, ico_value)
                        need_refresh = True
                    else:
                        print(f'[icon] 跳过 {key_path} (已正确)')

        # 显式保证 MKPSpectrum.Project
        for extra_key in [r'Software\Classes\MKPSpectrum.Project\DefaultIcon',
                          r'Software\Classes\.mkp\DefaultIcon']:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, extra_key) as key:
                try:
                    current, _ = winreg.QueryValueEx(key, '')
                except FileNotFoundError:
                    current = None
                if current != ico_value and current != ico_path:
                    print(f'[icon] 写入 {extra_key} = {ico_value}')
                    winreg.SetValueEx(key, '', 0, winreg.REG_SZ, ico_value)
                    need_refresh = True
                else:
                    if current == ico_path:
                        winreg.SetValueEx(key, '', 0, winreg.REG_SZ, ico_value)
                        need_refresh = True
                    else:
                        print(f'[icon] 跳过 {extra_key} (已正确)')

        if need_refresh:
            try:
                import ctypes
                ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
            except Exception:
                pass

        config['icon_registered'] = True
        _save_config(config)
    except Exception as e:
        print(f'[icon] 设置图标异常: {e}')


def main():
    ensure_mkp_file_icon()
    api = ModelAPI()

    # 检查命令行参数中是否有 .mkp 文件路径（双击文件关联打开）
    _pending_mkp = None
    for arg in sys.argv[1:]:
        if arg.lower().endswith('.mkp') and os.path.exists(arg):
            _pending_mkp = os.path.abspath(arg)
            print(f'[启动] 检测到 MKP 文件: {_pending_mkp}')
            break
    html_path = get_frontend_path(_pending_mkp)

    window = webview.create_window(
        title='MKPSpectrum - 3D热床预览',
        url=html_path,
        width=1400,
        height=900,
        min_size=(800, 600),
        text_select=False,
        js_api=api,
        frameless=True,
        easy_drag=False,
    )

    # 延迟到窗口加载完成后再设置窗口引用，避免 AccessibilityObject 递归错误
    window.events.loaded += lambda: on_loaded(api, window, None)

    # 窗口关闭前清理子进程（覆盖前端按钮和系统关闭按钮）
    def _on_closing():
        api._kill_slice_proc()
    window.events.closing += _on_closing

    # 使用 single_thread 模式避免 COM 线程问题
    webview.start(debug=os.environ.get('MKP_DEBUG', '') == '1')


if __name__ == '__main__':
    main()
