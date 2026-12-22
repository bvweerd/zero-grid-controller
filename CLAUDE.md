# Zero Grid Controller

Home Assistant custom integration that steers PV inverter limits, loads and batteries to keep grid power at 0 W. Behaviour and settings: [README.md](README.md). It controls real inverters: a wrong or missing write costs money or causes export.

## Commands

```bash
pip install -r requirements.txt
# Again with Home Assistant's own constraints, or its imports break on newer packages
pip install -r requirements.txt -c "$(python -c "import homeassistant, pathlib; print(pathlib.Path(homeassistant.__file__).parent / 'package_constraints.txt')")"
python -m pytest tests/
python -m ruff check . && python -m ruff format --check .
python -m mypy custom_components/      # strict
npm test                               # docs/analyzer.js, no install needed
```

Tests need Linux or WSL. CI runs them on the current and the oldest supported Home Assistant (`homeassistant` in `hacs.json`).

## Design

- `coordinator.py` is the Home Assistant glue, one cycle every 5 s. `ControlEngine` in `control_engine.py` decides, in layers: `engine_arrays.py`, `engine_loads.py` and `engine_batteries.py` on top of `engine_state.py`. It reads states, but never touches the config entry.
- The options hold the global settings and PID gains; each array, battery and load is a config subentry.
- Setpoints and settling locks are kept **by name**, so names must be unique per type and a rename needs a full reload.

## Invariants

- Signs: grid positive = import; battery negative = charging. The PID output is positive to open PV or lower loads.
- The PID is incremental: its output is a change in W per cycle, not a level. An actuator is locked until a grid reading taken after its change has settled; acting earlier corrects the same error twice and oscillates.
- Every actuator write goes through `ActuatorManager`, which has a timeout and raises on failure. Store a setpoint only after its write succeeded.
- Read states through `utils.py`: it rejects unavailable, NaN and infinite values and converts kW. Never treat a missing reading as 0.
- An unavailable or silent grid meter, or a disabled controller, ends in the failsafe state.
- `strings.json`, `translations/en.json` and `translations/nl.json` have the same keys (tested).

## Conventions

- All public functions have type hints; no blocking I/O in async code.
- A fix in the control loop comes with a test in `tests/test_control_safety.py` or a closed-loop simulation like `tests/test_battery_closed_loop.py`.
- Branch from `dev`; pull requests go to `dev`.
