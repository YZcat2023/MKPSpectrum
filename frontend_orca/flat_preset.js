// Orca replies with the integer request ID. A push (ID 0) updates the sidebar
// but can never satisfy a print request, even if it has the right kind.
export function createPresetChannel(post, update, timeoutMs = 4000) {
  let sequence = 0;
  const pending = new Map();
  const last = { machine: 0, process: 0 };

  function request(kind) {
    const req = ++sequence;
    return new Promise(resolve => {
      function finish(data) {
        clearTimeout(timer);
        pending.delete(req);
        resolve(data);
      }
      const timer = setTimeout(() => finish(null), timeoutMs);
      pending.set(req, { kind, finish });
      if (!post({ mkp: 'preset_query', req, kind })) finish(null);
    });
  }

  function receive(req, data) {
    const entry = pending.get(req);
    if (!entry && req !== 0) return;
    const kind = data?.kind;
    if ((kind !== 'machine' && kind !== 'process') ||
        (entry && (entry.kind !== kind || req <= last[kind]))) {
      entry?.finish(null);
      return;
    }
    // A selection change invalidates outstanding replies for that preset.
    last[kind] = req || sequence;
    if (entry) entry.finish({ current: data.current, values: { ...data.values } });
    update(kind, data);
  }

  // A background refresh must not supersede a live print query for that kind.
  function refresh(kind) {
    for (const entry of pending.values())
      if (entry.kind === kind) return Promise.resolve(null);
    return request(kind);
  }

  // Preserve the preset validation contract even when called without the page translator.
  function message(key, english, chinese, ...args) {
    if (typeof globalThis.T === 'function') return globalThis.T(key, english, ...args);
    let i = 0;
    return chinese.replace(/%s/g, () => String(args[i++]));
  }

  async function inkjetParams() {
    const [machine, process] = await Promise.all([request('machine'), request('process')]);
    if (!machine?.current?.trim() || !process?.current?.trim())
      throw new Error(message('mkpweb.missing_presets',
        'OrcaSlicer did not return both presets. Check the printer and process presets and try again.',
        '未收到完整的 Orca 打印机和工艺预设，请确认预设后重试。'));
    const mm = machine.values, pm = process.values;
    function number(values, key) {
      const raw = values['mkp_inkjet_' + key];
      if ((typeof raw !== 'string' && typeof raw !== 'number') ||
          !String(raw).trim() || !Number.isFinite(Number(raw)))
        throw new Error(message('mkpweb.need_preset',
          'Missing or invalid inkjet setting in the OrcaSlicer preset: %s',
          'Orca 喷墨预设缺少有效参数：%s', key));
      return Number(raw);
    }
    function macro(key, action) {
      const raw = mm[key];
      if (typeof raw !== 'string' || !raw.trim()) {
        const label = action === 'grab' ? message('Pick up', 'Pick up', '取头') :
          message('Put back', 'Put back', '放回');
        throw new Error(message('mkpweb.set_macro',
          'Set the inkjet head %s macro in printer preset “%s” first.',
          '打印机预设缺少喷墨头%s宏（%s），请先配置。', label, machine.current));
      }
      return raw;
    }
    return {
      machine_name: machine.current, process_name: process.current,
      grab_macro: macro('mkp_grab_inkjet_gcode', 'grab'),
      release_macro: macro('mkp_release_inkjet_gcode', 'release'),
      offset: { x: number(mm, 'offset_x'), y: number(mm, 'offset_y') },
      density: number(pm, 'density'), speed: number(pm, 'speed'),
      repeat_count: number(pm, 'repeat'), dry_time: number(pm, 'dry_time'),
      contrast: number(pm, 'contrast'), shear_mm: number(pm, 'shear'),
      cmy: {
        c: number(pm, 'c'), m: number(pm, 'm'), y: number(pm, 'y'),
        saturation: number(pm, 'saturation'), brightness: number(pm, 'brightness')
      }
    };
  }

  return { request, refresh, receive, inkjetParams };
}
