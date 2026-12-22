(function (global) {
  'use strict';

  function unwrapDiagnostics(payload) {
    if (!payload || typeof payload !== 'object') {
      throw new Error('Expected a diagnostics object');
    }
    if (payload.data && typeof payload.data === 'object') {
      return payload.data;
    }
    return payload;
  }

  function toArray(value) {
    return Array.isArray(value) ? value : [];
  }

  function deriveSummary(data) {
    const arrays = toArray(data.arrays);
    const uncalibrated = arrays.filter((a) => a.calibration_confidence !== 'measured');
    return {
      status: data.status || 'unknown',
      gridFilteredW: data.grid_filtered_w ?? null,
      pidOutputW: data.pid_output_w ?? null,
      arrayCount: arrays.length,
      uncalibratedCount: uncalibrated.length,
      batteryCount: toArray(data.batteries).length,
      loadCount: toArray(data.loads).length,
    };
  }

  function generateTips(data) {
    const tips = [];
    const arrays = toArray(data.arrays);
    const config = data.config || {};

    if (data.status === 'disabled') {
      tips.push({
        level: 'warn',
        title: 'Controller is disabled',
        body: 'The "Controller enabled" switch is off, or the grid meter is unavailable or stopped reporting.',
      });
    }

    if (data.status === 'deadband') {
      tips.push({
        level: 'info',
        title: 'Grid is within deadband',
        body: `Grid power is within ±${config.deadband_w ?? '?'} W. The PID integrator is frozen — no setpoint changes are made.`,
      });
    }

    if (data.grid_filtered_w == null) {
      tips.push({
        level: 'err',
        title: 'No grid measurement available',
        body: 'The grid sensor(s) are unavailable. Zero Grid Controller cannot regulate without a valid grid reading.',
      });
    }

    const uncalibrated = arrays.filter((a) => a.calibration_confidence !== 'measured');
    if (uncalibrated.length) {
      tips.push({
        level: 'info',
        title: 'Arrays not yet calibrated',
        body: `${uncalibrated.map((a) => a.name).join(', ')} use estimated W/unit. Run calibration on a sunny day for accurate PID gains.`,
      });
    }

    const loads = toArray(data.loads);
    const loadSetpoints = data.load_setpoints || {};
    loads.forEach((l) => {
      if (l.load_type === 'switch') return;
      const sp = loadSetpoints[l.name];
      if (sp == null) return;
      if (l.absolute_min_w != null && sp > 0 && sp * (l.w_per_unit || 1) < l.absolute_min_w) {
        tips.push({
          level: 'warn',
          title: `Load "${l.name}" in forbidden zone`,
          body: `Setpoint ${sp} is above off but below the absolute minimum of ${l.absolute_min_w} W. Check snap-to-min configuration.`,
        });
      }
    });

    if (!tips.length) {
      tips.push({
        level: 'ok',
        title: 'No obvious control problems detected',
        body: 'The diagnostics snapshot does not show a clear blocking issue.',
      });
    }
    return tips;
  }

  const DASH = '—';

  // Everything shown comes from a file somebody else may have made, so it is
  // only ever set as text, never as HTML.
  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== null) node.textContent = text ?? DASH;
    return node;
  }

  function tableRow(cells) {
    const row = element('tr', null);
    cells.forEach((cell) => {
      const isNode = cell !== null && typeof cell === 'object';
      const td = element('td', isNode ? null : cell ?? DASH);
      if (isNode) td.append(cell);
      row.append(td);
    });
    return row;
  }

  function fill(id, nodes) {
    document.getElementById(id).replaceChildren(...nodes);
  }

  function renderUI(data) {
    if (typeof document === 'undefined') {
      return;
    }
    const summary = deriveSummary(data);
    const tips = generateTips(data);

    document.getElementById('dashboard').classList.remove('hidden');
    document.getElementById('parse-error').classList.add('hidden');

    document.getElementById('summary-status').textContent = summary.status;
    document.getElementById('summary-grid').textContent =
      summary.gridFilteredW == null ? '—' : `${summary.gridFilteredW.toFixed(1)} W`;
    document.getElementById('summary-pid').textContent =
      summary.pidOutputW == null ? '—' : `${summary.pidOutputW.toFixed(1)} W`;
    document.getElementById('summary-arrays').textContent = String(summary.arrayCount);
    document.getElementById('summary-loads').textContent = String(summary.loadCount);

    const watts = (value) => (value == null ? DASH : `${value} W`);

    fill('tips', tips.map((tip) => {
      const item = element('div', null, `tip tip-${tip.level}`);
      item.append(element('strong', tip.title), element('div', tip.body));
      return item;
    }));

    const pid = data.pid || {};
    const basis = pid.basis || {};
    const config = data.config || {};
    fill('pid-list', [
      ['Kp', pid.kp],
      ['Ki', pid.ki],
      ['Kd', pid.kd],
      ['Integral', pid.integral],
      ['PID basis gain', basis.total_w_per_unit == null ? null : `${basis.total_w_per_unit} W/unit`],
      ['PID basis arrays', toArray(basis.included_arrays).join(', ') || null],
      ['Deadband', watts(config.deadband_w)],
      ['EWM alpha', config.ewm_alpha],
      ['Aggressiveness', config.aggressiveness],
      ['Control mode', config.control_mode],
      ['Failsafe', config.failsafe_mode],
    ].map(([label, value]) => {
      const row = element('div', null, 'kv-row');
      row.append(element('span', label, 'kv-label'), element('span', value, 'kv-value'));
      return row;
    }));

    const setpoints = data.setpoints || {};
    fill('arrays-table', toArray(data.arrays).map((a) => tableRow([
      a.name,
      a.output_type,
      setpoints[a.name],
      `${a.setpoint_min} – ${a.setpoint_max}`,
      a.power_sensor_entity,
      a.w_per_unit,
      watts(a.derived_max_power_w),
      a.settling_down_s == null ? null : `${a.settling_down_s} s`,
      a.settling_up_s == null ? null : `${a.settling_up_s} s`,
      element(
        'span',
        a.calibration_confidence,
        `badge ${a.calibration_confidence === 'measured' ? 'badge-ok' : 'badge-warn'}`,
      ),
    ])));

    const batterySetpoints = data.battery_setpoints || {};
    fill('batteries-table', toArray(data.batteries).map((b) => tableRow([
      b.name,
      watts(b.max_charge_w),
      watts(b.max_discharge_w),
      watts(batterySetpoints[b.name]),
    ])));

    const loadSetpoints = data.load_setpoints || {};
    fill('loads-table', toArray(data.loads).map((l) => {
      const sp = loadSetpoints[l.name];
      return tableRow(l.load_type === 'switch'
        ? [l.name, 'switch', watts(l.power_w), null, sp == null ? null : (sp > 0 ? 'on' : 'off'), l.priority]
        : [l.name, 'numeric', `${l.w_per_unit} W/unit`, watts(l.absolute_min_w), sp, l.priority]);
    }));
  }

  function parseAndRender(rawText) {
    const parsed = unwrapDiagnostics(JSON.parse(rawText));
    renderUI(parsed);
    return parsed;
  }

  function initBrowser() {
    if (typeof document === 'undefined') {
      return;
    }
    const fileInput = document.getElementById('file-input');
    const textInput = document.getElementById('json-input');
    const parseBtn = document.getElementById('parse-btn');
    const dropZone = document.getElementById('drop-zone');
    const pasteToggle = document.getElementById('paste-toggle');
    const pasteArea = document.getElementById('paste-area');
    const parseError = document.getElementById('parse-error');

    function handleText(text) {
      try {
        parseAndRender(text);
      } catch (err) {
        parseError.textContent = err.message;
        parseError.classList.remove('hidden');
      }
    }

    parseBtn.addEventListener('click', () => handleText(textInput.value));
    fileInput.addEventListener('change', (event) => {
      const file = event.target.files && event.target.files[0];
      if (!file) {
        return;
      }
      file.text().then(handleText);
    });
    dropZone.addEventListener('click', () => fileInput.click());
    dropZone.addEventListener('dragover', (event) => {
      event.preventDefault();
      dropZone.classList.add('drag-over');
    });
    dropZone.addEventListener('dragleave', () => dropZone.classList.remove('drag-over'));
    dropZone.addEventListener('drop', (event) => {
      event.preventDefault();
      dropZone.classList.remove('drag-over');
      const file = event.dataTransfer.files && event.dataTransfer.files[0];
      if (!file) {
        return;
      }
      file.text().then(handleText);
    });
    pasteToggle.addEventListener('click', () => {
      pasteArea.classList.toggle('hidden');
    });
  }

  const api = {
    unwrapDiagnostics,
    deriveSummary,
    generateTips,
    parseAndRender,
    initBrowser,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  global.ZGCAnalyzer = api;
  if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', initBrowser);
  }
})(typeof globalThis !== 'undefined' ? globalThis : window);
