import { createPresetChannel } from './flat_preset.js';

(function () {
  'use strict';

  // ---------------------------------------------------------------------------
  // MKPSpectrum 制造页侧栏：机器预设 / 工艺预设 + 少量快捷项。
  // 这些快捷项就是 Orca 预设里的普通选项（机器预设的偏移、工艺预设的喷墨参数），
  // 通过 MkpWebPage 的 chrome.webview 通道读写，不再走 Printsetting/*.json。
  // ---------------------------------------------------------------------------
  // The native labels come from the same Orca catalog as the rest of the application.
  // Preset names and keys are data, never translated.
  function tr(key, en, zh) {
    const locale = window.__MKP_LANGUAGE || document.documentElement.lang;
    const source = /^zh/i.test(locale) ? zh : en;
    return T('mkpweb.side_' + key, T(en, source));
  }
  function setLabel(node,key,en,zh) {
    node.dataset.mkpLabel=key;
    node.dataset.mkpEnglish=en;
    node.dataset.mkpChinese=zh;
    node.textContent=tr(key,en,zh);
  }
  var SCHEMA = {
    flat: {
      machine: [
        { key: 'mkp_inkjet_offset_x', label: 'Inkjet X offset', zhLabel: '喷墨偏移 X', unit: 'mm', step: 0.1, def: 0 },
        { key: 'mkp_inkjet_offset_y', label: 'Inkjet Y offset', zhLabel: '喷墨偏移 Y', unit: 'mm', step: 0.1, def: 0 }
      ],
      process: [
        { key: 'mkp_inkjet_density', label: 'Inkjet density', zhLabel: '喷墨浓度', unit: '', step: 0.05, min: 0.05, max: 3, def: 1 },
        { key: 'mkp_inkjet_speed', label: 'Inkjet speed', zhLabel: '喷墨速度', unit: 'mm/s', step: 1, min: 1, max: 400, def: 50 },
        { key: 'mkp_inkjet_dry_time', label: 'Drying time', zhLabel: '干燥时间', unit: 's', step: 1, min: 0, max: 60, def: 3 }
      ]
    },
    plotter: {
      machine: [
        { key: 'mkp_pen_offset_x', label: 'Plotter pen X offset', zhLabel: '绘图笔偏移 X', unit: 'mm', step: 0.1, def: 0 },
        { key: 'mkp_pen_offset_y', label: 'Plotter pen Y offset', zhLabel: '绘图笔偏移 Y', unit: 'mm', step: 0.1, def: 0 },
        { key: 'mkp_pen_offset_z', label: 'Plotter pen Z offset', zhLabel: '绘图笔偏移 Z', unit: 'mm', step: 0.1, def: 0 }
      ],
      process: []
    },
    laser: {
      machine: [
        { key: 'mkp_laser_offset_x', label: 'Laser X offset', zhLabel: '激光偏移 X', unit: 'mm', step: 0.1, def: 0 },
        { key: 'mkp_laser_offset_y', label: 'Laser Y offset', zhLabel: '激光偏移 Y', unit: 'mm', step: 0.1, def: 0 },
        { key: 'mkp_laser_offset_z', label: 'Laser Z offset', zhLabel: '激光偏移 Z', unit: 'mm', step: 0.1, def: 0 }
      ],
      process: []
    },
    knife: {
      machine: [
        { key: 'mkp_knife_offset_x', label: 'Drag knife X offset', zhLabel: '拖刀偏移 X', unit: 'mm', step: 0.1, def: 0 },
        { key: 'mkp_knife_offset_y', label: 'Drag knife Y offset', zhLabel: '拖刀偏移 Y', unit: 'mm', step: 0.1, def: 0 },
        { key: 'mkp_knife_offset_z', label: 'Drag knife Z offset', zhLabel: '拖刀偏移 Z', unit: 'mm', step: 0.1, def: 0 }
      ],
      process: []
    }
  };

  // 工具页的速度还没有对应的 Orca 预设项：左侧栏直接和页面工具栏里的输入框联动，
  // 两边改的是同一个值，导出 G-code 也读这个值。
  var LOCAL_GROUPS = {
    plotter: [{ target: 'plotter-speed', label: 'Speed', zhLabel: '速度', unit: 'mm/s', step: 1, min: 1, max: 400, def: 30 }],
    laser:   [{ target: 'laser-speed', label: 'Speed', zhLabel: '速度', unit: 'mm/s', step: 1, min: 1, max: 400, def: 30 }],
    knife:   [{ target: 'knife-speed', label: 'Speed', zhLabel: '速度', unit: 'mm/s', step: 1, min: 1, max: 400, def: 30 }]
  };

  var PAGE_OF_ELEMENT = { 'flat-page': 'flat', 'plotter-page': 'plotter', 'laser-page': 'laser', 'knife-page': 'knife' };

  var state = {
    machine: { current: '', names: [], values: {}, canSave: true },
    process: { current: '', names: [], values: {}, canSave: true }
  };
  // 已改但还没写进预设的项（键为 kind + '|' + key），切预设时据此询问是否迁移。
  var pending = {};

  // Orca 侧的 wxWebView 只认 window.wx.postMessage(...)（C++ 里 AddScriptMessageHandler("wx")），
  // chrome.webview 是裸 WebView2 的通道，消息根本到不了 MkpWebPage::on_script_message。
  function post(obj) {
    var text = JSON.stringify(obj);
    try {
      if (window.wx && typeof window.wx.postMessage === 'function') {
        window.wx.postMessage(text);
        return true;
      }
    } catch (e) { /* fall through */ }
    try {
      if (window.chrome && window.chrome.webview) {
        window.chrome.webview.postMessage(text);
        return true;
      }
    } catch (e) { /* fall through */ }
    return false;
  }
  window.__mkpPost = post;

  const channel = createPresetChannel(post, function (kind, data) {
    state[kind].current = data.current || '';
    state[kind].names = data.names || [];
    state[kind].values = data.values || {};
    state[kind].canSave = data.can_save !== false;
    render(kind);
    applyLanguage();
    // 其他模块（切片参数、校准页）也要用预设值，这里广播一份只读快照。
    try {
      document.dispatchEvent(new CustomEvent('mkp-preset-state', { detail: { kind: kind, state: state[kind] } }));
    } catch (e) { /* 老浏览器忽略 */ }
  });
  const request = channel.request;
  window.__mkpPreset = channel.receive;
  window.__mkpInkjetParams = channel.inkjetParams;

  // Saving is confirmed by Orca's own notification; only errors surface here.
  window.__mkpPresetSaved = function (data) {
    if (!data) return;
    if (data.error) {
      toast(data.error, false);
    } else {
      pending = {};
      document.querySelectorAll('.mkp-side-row-dirty').forEach(function (r) { r.classList.remove('mkp-side-row-dirty'); });
    }
    request(data.kind || 'process');
  };

  // ------------------------------------------------------------------ 渲染
  function presetBoxes(kind) {
    return document.querySelectorAll('.mkp-side .mkp-side-preset[data-mkp-kind="' + kind + '"]');
  }

  function render(kind) {
    var st = state[kind];
    if (!st) return;
    var boxes = presetBoxes(kind);
    Array.prototype.forEach.call(boxes, function (box) {
      var value = box.querySelector('.mkp-side-preset-value');
      if (value) value.textContent = st.current || tr('none', 'No preset selected', '（未选择）');
      var list = box.querySelector('.mkp-side-preset-options');
      if (!list) return;
      list.innerHTML = '';
      (st.names || []).forEach(function (name) {
        var d = document.createElement('div');
        d.className = 'select-option' + (name === st.current ? ' selected' : '');
        d.dataset.value = name;
        d.textContent = name;
        list.appendChild(d);
      });
      // 预设很多，把当前项滚进视野，省得每次手动找
      var cur = list.querySelector('.select-option.selected');
      if (cur && !list.classList.contains('hidden')) list.scrollTop = Math.max(0, cur.offsetTop - 90);
    });
    var rows = document.querySelectorAll('.mkp-side-row[data-kind="' + kind + '"]');
    Array.prototype.forEach.call(rows, function (row) {
      var key = row.dataset.key;
      var input = row.querySelector('input');
      if (!input || document.activeElement === input) return;
      // 用户改过但还没保存的行不要被 10 秒轮询拉回旧值。
      if (row.classList.contains('mkp-side-row-dirty')) return;
      var v = st.values ? st.values[key] : undefined;
      if (v === undefined || v === null) { input.value = ''; return; }
      // 枚举值存的是下标，只有数字才直接放进框里。
      input.value = v;
      row.dataset.orig = String(v);
      syncResetVisibility(row);
    });
  }

  function toast(text, ok) {
    var el = document.createElement('div');
    el.className = 'mkp-side-toast' + (ok ? ' ok' : ' bad');
    el.textContent = text;
    document.body.appendChild(el);
    setTimeout(function () { el.classList.add('show'); }, 10);
    setTimeout(function () {
      el.classList.remove('show');
      setTimeout(function () { el.remove(); }, 220);
    }, 2000);
  }

  // ------------------------------------------------------------------ 面板构建
  function buildSelect(label, kind) {
    var wrap = document.createElement('div');
    wrap.className = 'mkp-side-field';
    wrap.innerHTML = '<label class="mkp-side-label"></label>' +
      '<div class="custom-select mkp-side-preset" data-mkp-kind="' + kind + '">' +
      '  <div class="select-trigger"><span class="select-value mkp-side-preset-value">（未选择）</span>' +
      '    <svg class="select-arrow" viewBox="0 0 24 24" width="14" height="14"><path fill="currentColor" d="M7 10l5 5 5-5z"/></svg></div>' +
      '  <div class="select-options hidden mkp-side-preset-options"></div>' +
      '</div>';
    setLabel(wrap.querySelector('.mkp-side-label'), kind,
      kind === 'machine' ? 'Printer preset' : 'Process preset', label);
    return wrap;
  }

  function applyLanguage() {
    for (const el of document.querySelectorAll('.mkp-side [data-mkp-label]')) {
      const { mkpLabel, mkpEnglish, mkpChinese } = el.dataset;
      el.textContent = tr(mkpLabel, mkpEnglish, mkpChinese);
    }
    for (const button of document.querySelectorAll('.mkp-side .mkp-side-reset')) {
      button.title = tr('reset', 'Restore defaults', '恢复默认值');
    }
    for (const el of document.querySelectorAll('.mkp-side .mkp-side-preset-value')) {
      const kind=el.closest('[data-mkp-kind]')?.dataset.mkpKind;
      if(kind) el.textContent=state[kind].current || tr('none', 'No preset selected', '（未选择）');
    }
    for (const el of document.querySelectorAll('.mkp-side [data-i18n]')) {
      const el2=el; const node=el2.childNodes[0]; if(node?.nodeType===3)node.nodeValue=T(el2.dataset.i18n,node.nodeValue);
    }
  }
  window.__mkpSideRenderLanguage=applyLanguage;
  function buildRow(kind, spec) {
    var row = document.createElement('div');
    row.className = 'mkp-side-row';
    row.dataset.key = spec.key;
    row.dataset.kind = kind;
    row.dataset.def = String(spec.def === undefined ? '' : spec.def);
    row.innerHTML =
      '<label class="mkp-side-row-label" title="' + spec.key + '">' + spec.label + '</label>' +
      '<input type="number" step="' + (spec.step || 0.1) + '"' +
      (spec.min !== undefined ? ' min="' + spec.min + '"' : '') +
      (spec.max !== undefined ? ' max="' + spec.max + '"' : '') + '>' +
      (spec.unit ? '<span class="mkp-side-unit">' + spec.unit + '</span>' : '') +
      '<button class="mkp-side-reset" title="恢复默认值" type="button">' +
      '  <svg viewBox="0 0 24 24" width="13" height="13"><path fill="currentColor" d="M12 5V1L7 6l5 5V7a5 5 0 1 1-5 5H5a7 7 0 1 0 7-7z"/></svg>' +
      '</button>';
    var label = row.querySelector('.mkp-side-row-label');
    setLabel(label, spec.key, spec.label, spec.zhLabel);
    row.querySelector('.mkp-side-reset').title=T('mkpweb.reset','Restore defaults');
    return row;
  }

  function buildLocalRow(spec) {
    var row = document.createElement('div');
    row.className = 'mkp-side-row';
    row.dataset.local = '1';
    row.dataset.kind = 'local';
    row.dataset.target = spec.target;
    row.dataset.def = String(spec.def);
    row.innerHTML =
      '<label class="mkp-side-row-label" title="' + spec.target + '">' + spec.label + '</label>' +
      '<input type="number" step="' + (spec.step || 1) + '"' +
      (spec.min !== undefined ? ' min="' + spec.min + '"' : '') +
      (spec.max !== undefined ? ' max="' + spec.max + '"' : '') + '>' +
      (spec.unit ? '<span class="mkp-side-unit">' + spec.unit + '</span>' : '') +
      '<button class="mkp-side-reset" title="恢复默认值" type="button">' +
      '  <svg viewBox="0 0 24 24" width="13" height="13"><path fill="currentColor" d="M12 5V1L7 6l5 5V7a5 5 0 1 1-5 5H5a7 7 0 1 0 7-7z"/></svg>' +
      '</button>';
    var target = document.getElementById(spec.target);
    var input = row.querySelector('input');
    var v = target && target.value !== '' ? target.value : spec.def;
    input.value = v;
    row.dataset.orig = String(v);
    var label = row.querySelector('.mkp-side-row-label');
    setLabel(label,'speed',spec.label,spec.zhLabel);
    row.querySelector('.mkp-side-reset').title=T('mkpweb.reset','Restore defaults');
    return row;
  }

  function buildPanel(page) {
    var pageEl = document.getElementById(page + '-page');
    if (!pageEl || pageEl.querySelector('.mkp-side')) return;
    var schema = SCHEMA[page];
    if (!schema) return;

    var panel = document.createElement('aside');
    panel.className = 'mkp-side';
    var machine=buildSelect('机器预设','machine'); panel.appendChild(machine);
    var process=buildSelect('工艺预设','process'); panel.appendChild(process);

    ['machine', 'process'].forEach(function (kind) {
      if (!schema[kind] || !schema[kind].length) return;
      var group = document.createElement('div');
      group.className = 'mkp-side-group';
      schema[kind].forEach(function (spec) { group.appendChild(buildRow(kind, spec)); });
      panel.appendChild(group);
    });

    var locals = LOCAL_GROUPS[page];
    if (locals && locals.length) {
      var lgroup = document.createElement('div');
      lgroup.className = 'mkp-side-group';
      locals.forEach(function (spec) { lgroup.appendChild(buildLocalRow(spec)); });
      panel.appendChild(lgroup);
    }

    var save = document.createElement('button');
    save.className = 'mkp-side-save';
    save.type = 'button';
    setLabel(save,'save','Save','保存');
    panel.appendChild(save);

    pageEl.insertBefore(panel, pageEl.firstChild);

    // 只改输入值：立即写进当前预设（切片马上用得到），并记为待保存。
    panel.addEventListener('change', function (ev) {
      var input = ev.target.closest('.mkp-side-row input');
      if (!input) return;
      var row = input.closest('.mkp-side-row');
      if (row.dataset.local) {
        var target = document.getElementById(row.dataset.target);
        if (target) target.value = input.value;
        return;
      }
      applyValue(row.dataset.kind, row.dataset.key, input.value);
      updateDirty(row);
      syncResetVisibility(row);
    });

    // 本地行没有预设，输入时立刻同步到工具栏，别等 blur。
    panel.addEventListener('input', function (ev) {
      var input = ev.target.closest('.mkp-side-row input');
      if (!input) return;
      var row = input.closest('.mkp-side-row');
      if (!row || !row.dataset.local) return;
      var target = document.getElementById(row.dataset.target);
      if (target) target.value = input.value;
      syncResetVisibility(row);
    });

    panel.addEventListener('click', function (ev) {
      // 阻止冒泡：app.js 在 document 上挂了 closeAllSelects，会把刚打开的下拉立刻收起
      ev.stopPropagation();
      var reset = ev.target.closest('.mkp-side-reset');
      if (reset) {
        var row = reset.closest('.mkp-side-row');
        if (row.dataset.local) {
          var linput = row.querySelector('input');
          linput.value = row.dataset.def;
          var ltarget = document.getElementById(row.dataset.target);
          if (ltarget) ltarget.value = row.dataset.def;
          row.dataset.orig = row.dataset.def;
          syncResetVisibility(row);
          return;
        }
        var spec = findSpec(row.dataset.kind, row.dataset.key);
        if (!spec) return;
        var input = row.querySelector('input');
        input.value = spec.def;
        // 先记下预设里原本的值，再写入默认值。
        applyValue(row.dataset.kind, row.dataset.key, spec.def);
        updateDirty(row);
        syncResetVisibility(row);
        return;
      }
      var trigger = ev.target.closest('.mkp-side-preset .select-trigger');
      if (trigger) {
        var box = trigger.parentElement.querySelector('.select-options');
        var open = !box.classList.contains('hidden');
        document.querySelectorAll('.mkp-side .select-options').forEach(function (o) { o.classList.add('hidden'); });
        if (!open) box.classList.remove('hidden');
        return;
      }
      var opt = ev.target.closest('.mkp-side-preset .select-option');
      if (opt) {
        var sel = opt.closest('.mkp-side-preset');
        var kind = sel.dataset.mkpKind;
        opt.closest('.select-options').classList.add('hidden');
        switchPreset(kind, opt.dataset.value);
        return;
      }
      if (ev.target.closest('.mkp-side-save')) {
        saveAll(page);
      }
    });
  }

  function findSpec(kind, key) {
    var page = currentPage();
    var list = (SCHEMA[page] && SCHEMA[page][kind]) || [];
    for (var i = 0; i < list.length; i++)
      if (list[i].key === key) return list[i];
    return null;
  }

  function currentPage() {
    for (var id in PAGE_OF_ELEMENT) {
      var el = document.getElementById(id);
      if (el && !el.classList.contains('hidden')) return PAGE_OF_ELEMENT[id];
    }
    return 'flat';
  }

  function applyValue(kind, key, value) {
    var st = state[kind];
    if (st) st.values[key] = value;
    post({ mkp: 'preset_set', kind: kind, key: key, value: String(value) });
  }

  // 只有当前值和默认值不一样时才显示那枚橙色恢复箭头。
  // Compares a row's input with the value it was loaded with from the preset.
  function sameAsOrig(row) {
    var input = row.querySelector('input');
    if (!input) return true;
    var orig = row.dataset.orig;
    if (orig === undefined) return false;
    var a = parseFloat(input.value), b = parseFloat(orig);
    if (!isNaN(a) && !isNaN(b)) return Math.abs(a - b) < 1e-9;
    return String(input.value) === String(orig);
  }

  // The reset arrow only shows once the row really differs from the saved preset value.
  function syncResetVisibility(row) {
    row.classList.toggle('mkp-side-row-modified', !sameAsOrig(row));
  }

  // A row is dirty while its value differs from the one loaded from the preset.
  function updateDirty(row) {
    var same = sameAsOrig(row);
    row.classList.toggle('mkp-side-row-dirty', !same);
    var key = row.dataset.kind + '|' + row.dataset.key;
    if (same) delete pending[key];
    else pending[key] = true;
  }

  function markDirty(row) {
    row.classList.add('mkp-side-row-dirty');
    pending[row.dataset.kind + '|' + row.dataset.key] = true;
  }


  function pendingKeys(kind) {
    return Object.keys(pending).filter(function (k) { return k.indexOf(kind + '|') === 0; })
      .map(function (k) { return k.split('|')[1]; });
  }

  // ------------------------------------------------------------ 预设切换与迁移
  function switchPreset(kind, name) {
    if (!name || name === state[kind].current) return;
    // 迁移 / 放弃 / 保存 由 Orca 原生“迁移或放弃更改”对话框接管，
    // 自建弹窗先注释掉，免得同时冒出两个窗口。
    // var keys = pendingKeys(kind);
    // if (keys.length) { askMigrate(kind, name, keys); return; }
    requestSelect(kind, name, []);
  }

  function requestSelect(kind, name, carryKeys) {
    // 迁移必须在切换前把用户改过的值抓在手里：切换后 state 会被新预设的值覆盖。
    var carry = {};
    if (carryKeys.length)
      carryKeys.forEach(function (k) { carry[k] = state[kind].values[k]; });
    post({ mkp: 'preset_select', kind: kind, name: name });
    // 工艺预设从属于机器预设：换了机器，兼容的工艺预设集合就变了，两边都要重读。
    var other = kind === 'machine' ? 'process' : 'machine';
    pending = {};
    document.querySelectorAll('.mkp-side-row-dirty').forEach(function (r) { r.classList.remove('mkp-side-row-dirty'); });
    if (!carryKeys.length) {
      setTimeout(function () { request(kind); request(other); }, 250);
      return;
    }
    // 等新预设回读完成，再把带过来的值写进新预设。
    var t = 0;
    (function step() {
      if (state[kind].current === name || t > 1200) {
        carryKeys.forEach(function (k) {
          if (carry[k] !== undefined) applyValue(kind, k, carry[k]);
        });
        setTimeout(function () { request(kind); request(other); }, 150);
        return;
      }
      t += 100;
      setTimeout(step, 100);
    })();
  }

  function askMigrate(kind, name, keys) {
    var mask = document.createElement('div');
    mask.className = 'mkp-side-modal-mask';
    mask.innerHTML =
      '<div class="mkp-side-modal">' +
      '  <h3>切换预设</h3>' +
      '  <p>你改过的 ' + keys.length + ' 项还没有保存到当前预设。<br>要不要把这些改动带到「' + name + '」？</p>' +
      '  <div class="mkp-side-modal-actions">' +
      '    <button class="mkp-side-modal-btn primary" data-act="carry">带到新预设</button>' +
      '    <button class="mkp-side-modal-btn" data-act="drop">丢弃改动</button>' +
      '    <button class="mkp-side-modal-btn" data-act="cancel">取消</button>' +
      '  </div>' +
      '</div>';
    document.body.appendChild(mask);
    mask.addEventListener('click', function (ev) {
      var btn = ev.target.closest('.mkp-side-modal-btn');
      if (!btn) return;
      var act = btn.dataset.act;
      mask.remove();
      if (act === 'carry') requestSelect(kind, name, keys);
      else if (act === 'drop') requestSelect(kind, name, []);
      else request(kind);
    });
  }

  function saveAll(page) {
    var schema = SCHEMA[page] || {};
    var kinds = [];
    if (schema.machine && schema.machine.length) kinds.push('machine');
    if (schema.process && schema.process.length) kinds.push('process');
    if (!kinds.length) kinds.push('process');
    kinds.forEach(function (kind) { post({ mkp: 'preset_save', kind: kind }); });
  }

  // wx.postMessage exists before MkpWebPage::on_loaded starts accepting queries.
  // Only the native bridge installs __mkpShow, after validating the loaded URL.
  function startPresetSync() {
    const embedded = document.documentElement.classList.contains('mkp-embed');
    const kinds = ['machine', 'process'];
    let timer, syncing = false, delay = 40;
    const missing = kind => !state[kind].current || !state[kind].names.length;

    async function sync() {
      if (syncing) return;
      clearTimeout(timer);
      if (embedded && typeof window.__mkpShow !== 'function') {
        timer = setTimeout(sync, delay);
        delay = Math.min(1000, delay * 2);
        return;
      }
      syncing = true;
      const needed = delay < 10000 ? kinds.filter(missing) : kinds;
      try {
        await Promise.all((needed.length ? needed : kinds).map(channel.refresh));
      } finally {
        syncing = false;
        // Only re-query missing collections during startup. Keep the ordinary
        // low-frequency refresh once both collections have arrived.
        delay = embedded && kinds.some(missing) ? Math.min(10000, Math.max(250, delay * 2)) : 10000;
        if (!document.hidden) timer = setTimeout(sync, delay);
      }
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) clearTimeout(timer);
      else sync();
    });
    sync();
  }

  // ------------------------------------------------------------------ 启动
  function boot() {
    Object.keys(SCHEMA).forEach(buildPanel);
    applyLanguage();
    // 工具栏输入框改动时，把左侧栏里的同值行跟着刷新。
    document.addEventListener('input', function (ev) {
      var id = ev.target && ev.target.id;
      if (!id || id.indexOf('-speed') < 0) return;
      var rows = document.querySelectorAll('.mkp-side-row[data-local="1"][data-target="' + id + '"]');
      Array.prototype.forEach.call(rows, function (row) {
        var input = row.querySelector('input');
        if (!input || document.activeElement === input) return;
        input.value = ev.target.value;
        row.dataset.orig = String(ev.target.value);
        syncResetVisibility(row);
      });
    });
    startPresetSync();
  }

  if (document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded', boot);
  else
    boot();
})();
