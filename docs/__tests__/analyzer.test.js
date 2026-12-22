'use strict';

const assert = require('node:assert/strict');
const { describe, test } = require('node:test');
const {
  unwrapDiagnostics,
  deriveSummary,
  generateTips,
  parseAndRender,
} = require('../analyzer');

function samplePayload() {
  return {
    data: {
      status: 'active',
      grid_raw_w: -3716.0,
      grid_filtered_w: -3813.3,
      pid_output_w: 2855.5,
      setpoints: { South: 0.0, West: 45.0 },
      battery_setpoints: { 'Home battery': -2500.0 },
      pid: {
        kp: 0.0026,
        ki: 0.00013,
        kd: 0.0,
        integral: 12847.3,
        basis: { total_w_per_unit: 48.5, included_arrays: ['South', 'West'] },
      },
      arrays: [
        {
          name: 'South',
          output_type: 'percent',
          setpoint_min: 0.0,
          setpoint_max: 100.0,
          power_sensor_entity: 'sensor.south_power',
          w_per_unit: 38.5,
          settling_time_s: 12,
          settling_down_s: 10,
          settling_up_s: 12,
          derived_max_power_w: 3850.0,
          calibration_confidence: 'measured',
        },
        {
          name: 'West',
          output_type: 'percent',
          setpoint_min: 0.0,
          setpoint_max: 100.0,
          power_sensor_entity: 'sensor.west_power',
          w_per_unit: 10.0,
          settling_time_s: 15,
          settling_down_s: null,
          settling_up_s: null,
          derived_max_power_w: null,
          calibration_confidence: 'estimated',
        },
      ],
      batteries: [{ name: 'Home battery', max_charge_w: 3600, max_discharge_w: 3600 }],
      config: { deadband_w: 20.0, ewm_alpha: 0.3, aggressiveness: 'normal' },
    },
  };
}

describe('unwrapDiagnostics', () => {
  test('accepts HA wrapper payload', () => {
    const result = unwrapDiagnostics(samplePayload());
    assert.equal(result.status, 'active');
  });

  test('accepts raw data object', () => {
    const result = unwrapDiagnostics({ status: 'deadband' });
    assert.equal(result.status, 'deadband');
  });

  test('throws on non-object input', () => {
    assert.throws(() => unwrapDiagnostics(null));
  });
});

describe('deriveSummary', () => {
  test('derives key counts from diagnostics', () => {
    const summary = deriveSummary(unwrapDiagnostics(samplePayload()));
    assert.equal(summary.status, 'active');
    assert.ok(Math.abs(summary.gridFilteredW + 3813.3) < 0.005);
    assert.equal(summary.arrayCount, 2);
    assert.equal(summary.uncalibratedCount, 1);
    assert.equal(summary.batteryCount, 1);
  });

  test('handles missing arrays gracefully', () => {
    const summary = deriveSummary({ status: 'disabled' });
    assert.equal(summary.arrayCount, 0);
    assert.equal(summary.uncalibratedCount, 0);
  });
});

describe('generateTips', () => {
  test('emits tip for disabled controller', () => {
    const tips = generateTips({ status: 'disabled', arrays: [], config: {} });
    const titles = tips.map((t) => t.title);
    assert.ok(titles.includes('Controller is disabled'));
  });

  test('emits tip for uncalibrated arrays', () => {
    const tips = generateTips(unwrapDiagnostics(samplePayload()));
    const titles = tips.map((t) => t.title);
    assert.ok(titles.includes('Arrays not yet calibrated'));
  });

  test('emits tip for missing grid measurement', () => {
    const tips = generateTips({ status: 'disabled', grid_filtered_w: null, arrays: [], config: {} });
    const titles = tips.map((t) => t.title);
    assert.ok(titles.includes('No grid measurement available'));
  });

  test('returns ok tip when everything is fine', () => {
    const tips = generateTips({
      status: 'active',
      grid_filtered_w: -5.0,
      arrays: [{ name: 'South', calibration_confidence: 'measured' }],
      config: { deadband_w: 20 },
    });
    assert.equal(tips.length, 1);
    assert.equal(tips[0].level, 'ok');
  });

  test('emits tip for deadband status', () => {
    const tips = generateTips({
      status: 'deadband',
      grid_filtered_w: 3.0,
      arrays: [],
      config: { deadband_w: 20 },
    });
    const titles = tips.map((t) => t.title);
    assert.ok(titles.includes('Grid is within deadband'));
  });
});

// Just enough DOM to render into; textContent never becomes markup.
class FakeNode {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.text = '';
    this.classList = { add() {}, remove() {} };
  }

  set textContent(value) { this.text = String(value); this.children = []; }

  get textContent() { return this.text + this.children.map((c) => c.textContent).join('|'); }

  set innerHTML(_value) { throw new Error('innerHTML must not be used'); }

  append(...nodes) { this.children.push(...nodes); }

  replaceChildren(...nodes) { this.children = nodes; }
}

describe('renderUI', () => {
  test('shows values from the file as text only', (t) => {
    const nodes = {};
    globalThis.document = {
      createElement: (tag) => new FakeNode(tag),
      getElementById: (id) => (nodes[id] ??= new FakeNode('div')),
    };
    t.after(() => delete globalThis.document);

    const payload = samplePayload();
    payload.data.arrays[1].name = '<img src=x onerror=alert(1)>';
    payload.data.loads = [
      { name: 'Boiler', load_type: 'switch', power_w: 2000, priority: 1 },
      { name: 'EV', load_type: 'numeric', w_per_unit: 230, absolute_min_w: 1380, priority: 2 },
    ];
    payload.data.load_setpoints = { Boiler: 1, EV: 6 };
    parseAndRender(JSON.stringify(payload));

    assert.equal(nodes['summary-status'].textContent, 'active');
    assert.equal(nodes['arrays-table'].children.length, 2);
    assert.ok(nodes['arrays-table'].textContent.includes('<img src=x'));
    assert.ok(nodes['arrays-table'].textContent.includes('3850 W'));
    assert.ok(nodes['batteries-table'].textContent.includes('-2500 W'));
    assert.ok(nodes['loads-table'].textContent.includes('Boiler|switch|2000 W|—|on|1'));
    assert.ok(nodes['loads-table'].textContent.includes('EV|numeric|230 W/unit|1380 W|6|2'));
  });
});
