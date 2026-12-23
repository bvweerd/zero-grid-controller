# Zero Grid Controller

A Home Assistant custom integration that keeps your net grid power close to **0 W** by adjusting PV inverter limits, controllable loads and batteries.

Every 5 seconds it reads the grid sensors (`grid = import − export`), smooths the value and corrects the difference from zero:

- **Exporting:** charge batteries → raise loads → curtail PV.
- **Importing:** reopen PV → lower loads → discharge batteries (last resort).

> [!WARNING]
> This integration writes limits to a real inverter. It is not a certified export limiter: when a zero-export limit is a legal or contractual requirement, set that limit in the inverter as well.

## Requirements

- Home Assistant 2025.4 or newer
- Power sensors for grid import and, if you export, grid export. A meter that updates every 10 s or faster works best.
- At least one inverter with a power limit you can set through a `number` or `input_number` entity, or switch on and off
- Recommended: a power sensor per inverter, needed for [calibration](#calibration)

<!-- ha-marketplace:exclude-start -->
## Installation

**Marketplace (Home Assistant 2026.11+):** open **Settings → Marketplace → Add from link**, enter `https://github.com/bvweerd/Zero-Grid-Controller` and install **Zero Grid Controller**. This needs a GitHub connection (device sign-in, read-only). An existing HACS installation is migrated automatically.

**HACS (2026.10 and older):** open **HACS → ⋮ → Custom repositories**, add `https://github.com/bvweerd/Zero-Grid-Controller` as an **Integration**, download **Zero Grid Controller** and restart Home Assistant.

**Manual:** copy `custom_components/zero_grid_controller` to `<config>/custom_components/` and restart Home Assistant.

<!-- ha-marketplace:exclude-end -->

## Setup

Go to **Settings → Devices & Services → Add Integration → Zero Grid Controller**. Then add arrays, loads and batteries on the integration page, and [calibrate](#calibration).

### Main settings

Change these later with **Configure**.

| Setting | Default | Description |
|---|---|---|
| Grid import / export sensors | – | One or more power sensors each; they are added up. Leave export empty only if the import sensor goes negative when you export; otherwise export reads as 0 W and nothing is curtailed |
| Ignore zone (deadband) | 20 W | Smaller grid errors are ignored |
| Signal smoothing (EWM alpha) | 0.3 | Lower is smoother but slower |
| Response speed | Normal | Cautious for slow inverters or a noisy meter; Fast may overshoot |
| Control mode | Zero grid | See [Control modes](#control-modes) |
| Failsafe behaviour | Maximize | See [Failsafe](#failsafe) |
| Grid meter timeout | 300 s | Without a new reading for this long the meter counts as unavailable; 0 turns the check off |

### PV array

| Setting | Description |
|---|---|
| Output type | Percentage, watts, or on/off switch |
| Entity that sets the power limit | `number` or `input_number`, with its minimum and maximum |
| Array power sensor | Optional. Needed for calibration, and to notice that clouds, not the limit, hold the output down |

An on/off array has a switch entity, import and export thresholds for switching on and off, and a minimum time between switches. Corrections are divided over the arrays by available headroom.

### Controllable load

Loads with a lower priority number take surplus first and are lowered last.

- **Numeric**, such as an EV charger: setpoint entity with minimum and maximum, W per unit (230 W/A for one phase at 230 V, 690 W/A for three phases), settling time, and optionally a minimum active power. Below that minimum the load is set to off: 1380 W for a charger that needs 6 A on one phase.
- **Switch**, such as a boiler: turns on when the surplus covers its fixed power, and off when the import exceeds 10 % of it. The debounce time is the minimum between two switches.

### Battery

| Setting | Description |
|---|---|
| Battery power sensor, setpoint entity | **Negative = charging, positive = discharging**, for both |
| Maximum charge / discharge power | Limits in W |
| Optimizer schedule sensor | Optional, same sign; see below |
| State of charge sensor, minimum and maximum | Optional. No discharging at or below the minimum, no charging at or above the maximum. While the sensor is unavailable the last known value counts |

- **Without a schedule** the battery charges on export, and discharges only when the numeric arrays are at maximum, the loads are off or at minimum, and the grid still imports.
- **With a schedule**, for example from [battery_controller](https://github.com/bvweerd/battery_controller), the target is `schedule + grid correction`, within the power and state of charge limits. Check the sign of the schedule first. If its sensor becomes unavailable, the battery is controlled as without a schedule.

## Calibration

The controller has to know how many watts one step of the limit is worth. Until an array is calibrated it assumes 10 W per percent (or 1 W per watt) and raises that when the array's power sensor proves it too low. **A large inverter without a power sensor and calibration can keep oscillating around zero.**

Press **Recalibrate all arrays** on the controller device, or call `zero_grid_controller.recalibrate`, when the array can steadily produce at least 30 % of its range: not at dusk or under changing clouds. For each numeric array, one at a time, it:

1. steps the limit 30 % → 20 % → 30 % and waits each time until three new readings of the array's power sensor agree (within 5 W or 2 %). A slowly polled sensor makes this take minutes; a step gives up after 4 minutes;
2. derives W per unit, the maximum power and the settling times;
3. restores the original limit.

Normal control pauses meanwhile. Calibration stops when grid power exceeds 3000 W. Arrays without a power sensor fail and keep their estimate; on/off arrays are skipped. The *Calibration status* sensor shows the result, and the diagnostics show per array whether its values are `measured` or `estimated`.

## Control modes

| Mode | Behaviour |
|---|---|
| **Zero grid** | Prevents import and export |
| **Zero import** | Export is allowed: PV is not curtailed |
| **Zero export** | Import is allowed: loads are not lowered |
| **Maximize export** | PV at maximum, loads off, batteries discharge |
| **Maximize import** | PV at minimum, loads at maximum, batteries charge |

Change the mode with the *Control mode* entity or under **Configure**; it applies from the next cycle.

## Failsafe

When a grid sensor is unavailable for 3 cycles in a row, when the meter stops reporting (see the timeout), or when *Controller enabled* is off, the controller

- sets the arrays to maximum (**Maximize**, for self-consumption) or minimum (**Curtail**, for a zero-export requirement);
- sets batteries to 0 W and turns loads off or to their minimum.

With **Maximize**, on/off arrays stay as they are. When an inverter does not take over a setpoint, for example after its own restart, it is sent again.

**The limits stay where they are while Home Assistant is stopped**, and the same goes for a crash.

## Entities

| Device | Entities |
|---|---|
| Controller | Status, grid power (raw and filtered), control signal, calibration status; *Controller enabled*; control mode; deadband and filter alpha; buttons *Reset PID* and *Recalibrate all arrays* |
| Array, battery, load | The commanded setpoint |

Some diagnostic and tuning entities are disabled by default. The buttons are also available as the actions `zero_grid_controller.reset_pid` and `zero_grid_controller.recalibrate`.

## Troubleshooting

- **The inverter is not at 100 %.** It is being limited to prevent export; when consumption exceeds production it runs at its maximum.
- **The grid power oscillates.** Calibrate first. If that is not enough, set the response speed to Cautious.
- **The failsafe starts although the meter works.** A meter that only reports changes can be silent for long; raise the grid meter timeout.
- **Anything else.** Download the diagnostics (integration page, **⋮**) and open the file in [`docs/index.html`](docs/index.html) from a copy of this repository. It shows the state of the controller with recommendations, and the file stays in your browser.

## Removal

Delete the integration under **Settings → Devices & Services**; the actuators are set to the failsafe position first. Then remove it from HACS or the Marketplace, or delete the folder.

## License

[GPL-3.0](LICENSE)
