# Changelog — `embeddedci-mcp`

## Unreleased

- `power_status` reports `pod_temperature_c` and `heat_off` (firmware 4.2.10 and an embeddedci that knows them; null otherwise).

## 4.2.4

- New tool `pair`: pairs the computer the server runs on with the pod over `usb`, `usb:<name>` or `embeddedci:<device>`,
  so a pod on Ethernet or Wi-Fi can be used without installing the `benchpod` CLI. It also works while Wi-Fi keeps the
  pod's USB networking off (over the USB console). It never turns pairing off.
- `connect` and `status` say plainly when this computer is not paired with the pod (only status works then) and how to
  pair it. The misleading warnings about pin directions, monitors and the I/O voltage no longer show in that case.
- `BP0081` names the `pair` tool, and the server instructions and `benchpod://help` explain pairing.

## 4.2.3

- Docs and instruction text only: no C8051F in the `efm8` description, `msp430`/`sbw` in the README's `flash` row,
  firmware 4.0.0+ and the two too-old errors in the server instructions, pull and I/O voltage text for BenchPod v4,
  and the serial console described as `status` only.

## 4.2.2

- `uart_open` and `capture_uart` take `tx_gap_us` (idle time after each byte the pod sends, 0 to 1 s, for devices that lose characters sent back to back; needs pod firmware 4.2.5). Needs embeddedci 4.2.2 (`embeddedci>=4.2.2,<5`).
- The tools and the guide say how `3v3` and `1v8` behave: off unless the pod's default profile enables them (firmware before
  4.2.3 switched both on at boot), and only one on at a time unless that profile enables both (`BP0122`, firmware 4.2.5 or later).
- `set_wiring` describes the profile keys `j1_3v3` and `j1_1v8`.

## 4.2.1

- `set_wiring` builds the profile the pod takes: on a pod with switchable J1 pulls the pulls may use LA9-LA14 and a list means
  pull-up, and a profile with pulls but no `la_mv` is rejected before it is sent. Needs embeddedci
  4.2.1 (`embeddedci>=4.2.1,<5`).
- A profile stored on the pod with `vref: "dut"` no longer makes `wiring`, `power_on` and `save_wiring` fail; and LA tools raise a
  clear error instead of using the wrong I/O voltage for the connection's profile.
- `set_wiring` and `set_la_voltage` no longer take `vref: "dut"`: J1 pin 21 is an output only, so do not connect a supply of
  the DUT to it.

## 4.2.0

- Add BenchPod RF inventory, Wi-Fi and Bluetooth LE scans, GATT discovery and echo verification.
- Run simulated NB-IoT attach tests and measure a synthetic IQ tone. Set RF_CONNECTION to the same local or EmbeddedCI connection used by the Python SDK.
- Require EmbeddedCI SDK 4.2.0 for RF support.

## 4.1.2

- Honor explicit heartbeats for short sequences and explain how to check the outcome after a timeout.
- Require SDK 4.1.5 for cloud retry and sequence engine fixes.

## 4.1.1

- `run_timeline` takes `alongside`: the source of one guard `def` (`monitor(...)`, `with task(...)`, `with safe_state():`)
  that runs next to the timeline on the pod, as `benchpod.timeline(alongside=...)` does in the SDK. A tripped monitor
  stops the timeline and the result carries `monitors`, `tasks` and `safe_state`. Needs firmware with
  `sequence_timeline_guard`.
- Tests that the sequence tools take the statements added in 4.1.x: `and` chains in `if`, `print`/`log`, helper calls,
  `bp.capture(...)` and fault sets (`check_sequence` plans them and `simulate` runs them where the SDK model can).

## 4.1.0

Needs the embeddedci 4.1.0 release, which has timed sequences (the `embeddedci` pin is `>=4.1.0,<5`) and pod
firmware 4.1.0 or later for them.

- New tools `run_sequence` and `check_sequence`: timed command sequences on the pod's clock. `check_sequence` runs
  on the bundled sequence engine, without a pod (the package depends on `embeddedci[sequences]`) and plans with the
  function's default arguments when you pass none (`planned: false` says when it cannot). It falls back to a pod
  dry-run compile without the engine.
- Errors read `BP0110 schedule conflict, line 4, column 9: message. Fix: ...` (the code and the catalog's MCP fix); fault rows have a `fix`. Arguments: `capture_checks` (checks on the capture; the program's own `check()` calls come back in `program_checks`), `link_timeout_s` (seconds like the others), `detail="debug"` for the executor's numbers and the pod's JSON per planned step, and `simulate={inputs, replies}` on `check_sequence` to run the program on a model of the pod.
- Pod firmware 4.1.0 features in the sequence language (`source` of `run_sequence` and `check_sequence`, described in
  `benchpod://sequences`): fault sets (`with fault_set(...)`, `fault_on`, `fault_off`, switched by a sampled
  condition, an LA edge or a duration; `BP0116`), `stimulus()` on emulated sensors and DAC outputs (`BP0117`) and
  `bp.capture(...)` as a step. The result gets `fault_sets`, `stimuli`, `sensor_tick`, and `capture.step`,
  `window_us`, `trigger`; the new fault category `capture_timeout` (`require_trigger`).
- New tool `run_timeline`: a list of commands with times (`at_s`, `after_s`) on the pod's clock, sent while the run
  goes on (timeline mode; 2 ms apart over USB and the LAN, about 40 commands a second over the cloud), with
  `safe_state` and `cleanup` commands. The result is the one of `run_sequence` plus `timeline` and `reads`.
- `can_write` and `can_respond` take a `fault` (`skip` or `corrupt`, with `byte`, `xor`, `count`, `every`, `mask`):
  the pod skips or corrupts the frames it sends (a missing or wrong reply). For `can_write` the rule applies to
  one frame (or `count`) and is removed after the write; for `can_respond` it stays until `clear=true`
  (which removes fault rules too) or `can_close`. Needs pod firmware 4.1.0 or later.
- The language is in the resource `benchpod://sequences`; the tool descriptions are short. `require` takes `hard`,
  `bounded` or a tolerance in seconds. Steps carry the timing level, resource and effect time; schedule conflicts
  and unmet levels are tool errors at the step's line, with a fix.
- A run result is small: `summary` first (`PASSED: 20 steps (20 bounded), worst late 3 us (line 3), 0 faults, 4 ms`
  or `FAILED (device): line 8: bus: ... Fix: ...`), then `faults` (each with a `fix`), the text `table` of every
  step, and only the steps that need a look. `steps='all'` lists every step, `steps='none'` none. Empty and null
  fields are left out. A 10-step run went from 7.8 KB to 0.9 KB.
- Steps name their task (`task: "heartbeat"`, `"body"` for the body) and tasks wait for the body at its end
  unless `cancel_at_end` is set; `waited_for` is `{task, line}`. `started_us`, `value` and `measured_offset_us`
  replace `issued_us`, `data` and `error_us`; sections are `prepare`, `body`, `finally`.
- Measured runs: `capture` and `checks` (assert_timing, stays_in, settles_within, responds_within, cycle_time).
- Safety: `with safe_state():`, `monitor()`, `max_duration=`, `safe_state_on`, `link_timeout`.
- A sequence can call other functions of its source (`source` may hold several functions, the last is the sequence), and
  `print(...)` and `log(...)` lines come back in the result with their time. Both follow the SDK.
- Fixes from the 4.1.0 review, and the new error `BP0121` (a timeline option that is missing or wrong) comes with the
  error catalog of the SDK.
- Smaller tool list: schema titles are gone, `run_sequence` went from 50 KB to 23 KB, the server instructions from
  20.8 KB to 1.6 KB (the rest is the resource `benchpod://help`). Tool names are unchanged.

## 4.0.12

Update the SDK and the MCP server together. Needs embeddedci 4.0.12 or later.

- External reference selection has since been retired. J1 pin 21 is VREF OUT only.
- Tool text for 5 V mode: the pod pulls up the lines it drives by itself, so the tools no longer tell you to
  switch the pull-up on for pod outputs.

## 4.0.11

Update the SDK and the MCP server together. Needs embeddedci 4.0.10 or later.

- Tools reject argument names they do not have, with an error that names the unknown argument and
  lists the valid ones (before, a guessed name was ignored and the tool ran with its defaults).
- `initialize` reports the embeddedci-mcp version, not the mcp library's.
- `status` includes `target_power`: each rail on or off, with its fault flag.

## 4.0.10

Update the SDK, the MCP server and the CLI together with firmware 4.0.10. Needs embeddedci 4.0.10.

- **`flash` warns about a pin-programmer data line without a pull-up** (firmware 4.0.10): the
  result has `warning` and `warning_code` (empty from older firmware), and the tool description tells
  the agent to move the data pin to a channel with a pull-up or add a 10k on the target. Needs embeddedci
  with `FlashResult.warning`.

- **`power_status` `pod.input_alert`** (digital v4, firmware 4.0.10): the USB-C input
  undervoltage alert (`limit_voltage`, `active`, `events`, `before_boot`, `min_voltage`,
  `last_seconds_ago`). `before_boot` says the last restart was likely a brown-out.

## 4.0.9

Update the SDK, the MCP server and the CLI together with firmware 4.0.9. Needs embeddedci 4.0.9.

- **`loader_update` tool**: checks (no arguments) or writes the boot loader of the running release over
  the running loader, so a loader with new signing keys or fixes gets onto a pod without USB DFU. A power
  cut during the write leaves the pod needing BOOT0 and USB DFU, so the tool needs the exact `confirm`
  word and its description tells the agent to check first and ask the user before writing. `sig_lock`
  also reports `in_loader` per key and `loader_version`. Needs embeddedci with `BenchPod.loader_update`
  and pod firmware with `loader_update`.

- **`sig_lock` tool**: reads the pod's signature policy and signing keys, or locks it with `require_pq`
  (only format 2 manifests, `force` to set it anyway) or `revoke` (`kind` `ed25519`, `lms` or
  `lms-release`). Neither lock can be undone over the network (only the pod's USB serial console clears them), so the tool
  needs the exact `confirm` word and its description tells the agent to ask the user first.
  Needs embeddedci with `BenchPod.sig_lock` and pod firmware with `sig_lock`.

## 4.0.8

- **`reboot` tool** (`mode` `soft` or `hard`, default `soft`): restarts the pod, waits until it answers
  again (up to 60 s) and returns the firmware version and I/O voltage. It closes the UART, CAN and
  I2C sessions and a running power profile first, since the restart ends them. `hard` power-cycles
  the pod and is refused with `BP0093` on a pod that cannot (none today). Needs embeddedci 4.0.8
  (`BenchPod.reboot`) and pod firmware with `reboot`.

## 4.0.7

- **Power tools take one `supply` argument** naming the output: `5v` (the pod's 5 V, eFuse 1),
  `external` (eFuse 2) and, on BenchPod v4, `3v3` / `1v8` (J1 pins 17 and 18, on from boot,
  independent of the eFuses and of resets, no current monitor). `power_on`, `power_off`,
  `measure_power`, `power_profile_start` and `power_cycle_and_capture` have it; omitted, it is the
  wiring profile's supply (profile key `supply`; the older `efuse` 1 / 2 is still read). `efuse`
  (1 or 2) stays as a deprecated argument; passing both is an error. The power result has `supply`
  (and the deprecated `efuse`, null for 3v3 / 1v8), `power_status` has `supplies` by name (`5v`,
  `external`, and on v4 `3v3` / `1v8` with just `enabled`) next to the deprecated `internal` /
  `external`, `pod` and `monitors`. Power profile results have `supply` and `monitor` (and the
  deprecated `efuse`, 0 for a monitor). A switched supply in `measure_power` or `power_profile_start`
  is refused: no meter. The wiring result has `supply`. `flash` `target_power` takes a supply too
  (1 and 2 stay as deprecated names). `set_la_voltage` returns `vref_out` (was `pin21`): the I/O
  reference (VREF OUT). Needs the `embeddedci` that has `supply=`.
- Tool text: the digital board v3r4 is now called v4, and analog module v3r5 is v4 (analog module
  v3r4 keeps its name). `board_rev` may be `"v4"` or `"v3r4"` (firmware 4.0.x).
- **External INA current monitors: µA currents, from the wiring profile.** The profile's new `monitors`
  list (`chip`, `addr`, `shunt_ohm`, optional `name`, `channel`, `sda`, `scl`, `averaging`,
  `conversion_time`, `max_current`) is attached on `connect`; `warnings` and the `wiring` result's
  `monitors` say if one did not answer. `expansion` also attaches an INA chip by hand (one chip per
  call; new `shunt_ohm`, `channel`, `averaging`, `conversion_time_s`, `max_current_a`, `name`) and its
  `detach` takes `addr` or `name` for one monitor; its result lists the `monitors` with a live reading.
  `measure_power` and `power_profile_start` take `monitor` (its name, or `true` when exactly one is
  attached; with `supply` or `efuse` it is an error), and `power_status` lists the `monitors`. No new tools. Host-tested only.

## 4.0.6

For BenchPod firmware 4.0.6 (features table revision 21, gateware v68); needs embeddedci 4.0.6.

- `fpga_image` tool text: about 0.1 s with firmware 4.0.6 (no config-flash write), the running
  image is not reloaded, and a restarted pod runs the loop image.

## 4.0.5

For BenchPod firmware 4.0.5; needs embeddedci 4.0.5 (`BenchPod.detect`, the emulation image split and the pod's own USB ID 1209:EC10).

- `flash` takes target `msp430` (MSP430 FRAM parts over Spy-Bi-Wire; `sbw` works too), like the other
  pin programmers. Needs the SDK change of the same name and firmware with the `sbw` protocol.

- **New `detect` tool: which chip is wired to the pod.** Reads the debug port IDs over SWD and JTAG
  without halting or resetting the chip (pod firmware with `dap_id`), the device mounted on the USB
  host port, and with `invasive` true (the default) the programming-mode ID of UPDI, PIC, C2, TPI and
  PDI chips and the ESP32 ROM loader, which reset the chip. `methods` limits the probes. Each finding
  has `chip`, `vendor`, `core`, `id` and a `confidence`; a probe that is not wired, owned by another
  tool or gets no answer is in `skipped`. Needs the SDK's `BenchPod.detect` (embeddedci 4.0.5).
- `flash` `dry_run` is for the pin-programmer targets only: an SWD, JTAG or ESP32 flash now refuses
  it with a message pointing to `detect` instead of ignoring it and flashing.
- Tool descriptions and the server guide say that from gateware v65 the emulation image has no SWD,
  JTAG, SPI master or I2C master: `flash`, `spi_*`, `i2c_*`, `expansion` and `capture_la` with `send`
  switch to the loop image themselves when no sensor runs, and refuse (`BP0059`) while sensors run.

## 4.0.4

For BenchPod firmware 4.0.4 (the `prog_flash` feature); needs the matching embeddedci (the tool says so on an older SDK).

- **`flash` takes the pin-programmer targets** `avr-updi`, `pic`, `efm8`, `attiny-tpi` and `xmega`
  (`updi`, `c2`, `tpi` and `pdi` work too): the pod flashes AVR tinyAVR/megaAVR/DA/DB/DD, PIC16F1xxx,
  PIC16F18xxx and PIC18F Q-series, Silicon Labs EFM8 and C8051F, ATtiny4/5/9/10/20/40/102/104 and
  XMEGA chips over their own programming pins from a `.hex`, `.elf` or `.bin`. New arguments: `device`
  (name the chip; omitted, its ID decides), `clk`, `data` and `reset_pin` (LA pins or wiring names; default
  a profile signal named for the protocol, else `swd_swclk` / `swd_swdio`), `erase` (`chip`, `page`,
  `none`) and `dry_run` (only read the chip's ID: a wiring test). A failure is `ok=false` with
  what to check in `stderr_tail`. The server instructions describe the flow. The ATtiny4/5/9/10/20/40
  need 5 V, which the pod cannot give.

## 4.0.4

For BenchPod firmware with the `jtag` feature; JTAG flashing needs embeddedci 4.0.4 (the tool says so on an older SDK).

- **JTAG flashing.** `flash` takes `tck`, `tms`, `tdi`, `tdo` and `trst` (LA channels or wiring names;
  omitted ones come from the profile's `jtag_tck`, `jtag_tms`, `jtag_tdi`, `jtag_tdo`, `jtag_trst`).
  There is no transport argument: JTAG is used when the four JTAG pins are known and either no SWD
  pins are, or the target is JTAG only (`esp32`, `esp32s2`, `gd32vf103`, `fe310`, `k210`, names
  starting with `riscv`); otherwise SWD. `set_wiring` and `wiring` carry the new `jtag_*` fields.
- **`debug_port` in the wiring profile** (`swd`, `jtag` or null: automatic) picks the port for a board
  wired for both. `flash` decides in this order: JTAG pins passed in the call (and no SWD pins) mean
  JTAG, SWD pins passed mean SWD; else the profile's `debug_port`; else the automatic rule above.
  `set_wiring` takes the field and `wiring` shows it. `flash` has no new argument. Needs embeddedci 4.0.4.

## 4.0.3

For BenchPod firmware 4.0.3; needs embeddedci 4.0.3.

- **`usb_host`:** start or stop the pod's USB host mode for the board under test (`usb_a` on digital
  v3r4 and later, else `usb_c`; the server picks), or read the state: the device that enumerated
  (IDs, strings, interfaces), `connected` and `line_speed`. `wait_s`, `vid` and `pid` wait for a
  board to mount.
- **`usb_flash`:** flash the board over USB from a file on this machine: UF2 and drag-and-drop
  drives, DFU and STM32 ROM loaders, Teensy, Arduino AVR and SAMD, ESP32. The loader comes from the
  file and the board (`reason` in the result says why); `.hex` and `.dfu` files are converted.
  Starts host mode when it is off, reports progress while it runs, and a failed flash is a normal
  result (`ok` false with `result`, `phase` and `note`).
- **The board's USB serial port is a UART argument:** `uart_open` and `capture_uart` take
  `port="usb"` (with `dtr` and `rts`) where you would give `rx` and `tx`. It reads the boot log over
  the cable the board was flashed through. There are no separate USB serial tools. Needs
  `uart_usb` (pod firmware 4.0.3, feature table revision 15).
- **`usb_check`:** tests the board's own USB firmware with its VBUS on the internal 5 V (efuse 1)
  rail: `enumerate`, `power`, `suspend`, `reset` and `replug`. Returns `passed` and the numbers.
- **`usb_hid`:** lists the board's HID interfaces (report descriptors) and catches its input
  reports (`start`, `read`, `stop`).
- **`usb_flash`:** a Pico (RP2040 or RP2350) in BOOTSEL takes a `.bin` or `.hex` through PICOBOOT
  with every page read back (`mode` `picoboot`); `verify` reads a drive back (`FAIL.TXT`,
  `CURRENT.UF2`) and the result's `note` says what it found; a drive flash sets the file's date
  from this computer's clock.
- The server instructions describe the USB flow.

## 4.0.2

Needs embeddedci 4.0.2.

- **`connect` by name is fast.** A `.local` name took about a minute on macOS (a 5 s IPv6 wait on
  every command); the SDK now looks it up once, IPv4 first.
- **A pod name works in `connect`:** `benchpod-c2f662` (or `c2f662`) finds the pod on the LAN,
  else on USB.
- **`decode_la` decodes USB** full and low speed: `protocol="usb"`, `dp`, `dm`, `speed`
  (`auto`, `full`, `low`). `items` are transactions, `transfers` the control transfers (an
  enumeration as a list), with `speed`, `errors` and `sof_count`. `benchpod://capture/decode`
  carries the packets, transactions and transfers.
- **`decode_la` decodes Modbus RTU, CAN / CAN FD, PWM, 1-Wire and SMBus/PMBus:** new
  arguments `tx` (Modbus two-line tap), `can`, `bitrate`, `data_bitrate`, `sample_point`,
  `channels` and `servo` (PWM), `onewire`, `pec`. `items` has one line per frame, transaction or channel;
  `errors` counts the bad ones. `benchpod://capture/decode` carries the full results.

## 4.0.1

For BenchPod firmware 4.0.1; needs embeddedci 4.0.1.

- **LAN pairing.** Firmware 4.0.1 answers a computer on Ethernet or Wi-Fi only after it is paired.
  The server connects with this computer's TLS client key (shared with the `benchpod` CLI and the
  SDK). An unpaired computer gets `BP0081`, whose fix tells the agent to have the user pair it
  once over USB (`benchpod setup`) or use the cloud.
- **`la_pins` gets all 14 pins over the cloud**, even with long sensor names (firmware 4.0.1 pages
  the listing).

## 4.0.0

Pairs with BenchPod firmware 4.0.0 and embeddedci 4.0. Breaking changes:

- **Firmware 4.0 or later only.** `connect` to a pod with firmware 3.x fails with
  `FirmwareTooOldError`, which tells the agent to have the user update the pod's firmware
  (`benchpod flash-self` or the web app). The instructions say so too.
- `generate` returns no `bits` (the pod always plays 16 bits).
- A serial device path (the USB console) supports `status` only.
- **Refusals by code only.** Every coded refusal is rendered from the catalog with its MCP fix
  (`fix.mcp`, naming this server's tools); the text rewrites of raw protocol commands are gone. A
  refusal without a code keeps the pod's text.
- `connect` to a LAN address uses TLS on 8443 by default; mDNS discovery connects to the pod's
  TLS port and refuses a pod with firmware 3.x.
- **Tool parameters in units.** Seconds end in `_s`: `connect` `lease_wait_s`, `power_on`/
  `power_off` `delay_s`, `measure_power` `duration_s`, `power_profile_start` `max_duration_s`,
  `reset_target` `pulse_s`, `flash` `timeout_s`, `capture_uart` `duration_s`,
  `power_cycle_and_capture` `delay_s`/`duration_s`/`off_settle_s`, `uart_read` `timeout_s`,
  `gpio_wait` `timeout_s`, `gpio_pulse` `width_s`, `capture_adc`/`capture_la`/
  `capture_correlated` `trigger_timeout_s` and `stop_dac_after_s`, `generate` `duration_s`,
  `can_read` `timeout_s`, `la_step` `delay_s` (as `sensor_fault` `duration_s` and the vision
  tools already were). The I/O voltage is `la_voltage` everywhere (`set_la_voltage` took
  `voltage`).
- `set_pull` takes `la` (a list of channels) and a required `pull`; `las` and `enabled` are gone.
- `replay` takes `waveform_id` (with `window_start`, `window_len`, `target_samples`) for a
  cloud-library waveform; the `replay_waveform` tool is gone.
- `usb_network` takes `enabled=false` (was `set="off"`) and returns `enabled` (was `setting`).
- `status` warns when `module.dac_pinout_ok` is false: the DAC is off because the digital board
  and the analog module do not belong together (`BP0080`).

## 3.0.6

Never released: its changes ship in 4.0.0.

- Every command carries `"client": "mcp <version>"` and the client API level (with embeddedci
  after 3.0.5).
- **Client too old:** a pod whose firmware is newer than this server handles (it announces a
  higher client API level, or refuses with `BP0030`) fails `connect` and every tool with
  `ClientTooOldError`, saying to update the server (`uvx embeddedci-mcp@latest`,
  `pip install -U embeddedci-mcp`, or the benchpod plugin) and reconnect. Needs embeddedci after
  3.0.5; with 3.0.5 nothing changes.
- Refusals take their kind from the error code (embeddedci after 3.0.5): `PodBusyError` for an
  open I2C or SPI session, `WiringError` for the wiring profiles, and so on. `BP0001` (I/O voltage
  not set) keeps this server's text, which names `set_wiring` and `set_la_voltage`.

## 3.0.5

- Needs embeddedci 3.0.5.
- `pull_status` and `set_pull` channels have `held` on digital v3r4: why a pull that was set is off
  right now (`pin21_down`, `dut_off`, `fault`). `la_pins` reads a listing too large for one cloud
  reply in two parts (through the SDK).
- **Digital board v3r4:** `set_la_voltage` takes `5.0` (and `connect` `la_voltage=5.0`, the
  `--la-voltage` flag too) on a pod with 5 V I/O, and `voltage` may be omitted to read the voltage
  without changing it. The result has `pin21` (source, setting, measured, state, up) there; the
  tool tells the agent what `high` means. `capabilities` has `vref_out`; `pull_status` and
  `set_pull` channels have `strength`.
- `adc_read` on `current_in` returns `sense_ohms`, the resistance the loop current was computed
  with: 249 ohm up to analog module v3r4, about 100 ohm from v3r5 (firmware 3.10.13+), which also
  reads `current_in` in the low range by default. The guide explains the 30 mA limiter.

## 3.0.4

- Needs embeddedci 3.0.4.
- New tools `cloud_runs_list`, `cloud_run_get`, `cloud_run_compare` and `cloud_run_trace`: list
  the test runs on embeddedci.com, read one (the failed cases with their message's first line, the
  measurements outside their limits), see what changed since an earlier run, and read a failed
  case's pod calls. They need an SDK with `embeddedci.benchpod.runs.api` (newer than 3.0.3).
- New tool `log_level`: read the pod's console log level, or set it with `level` (`error`,
  `warn`, `info`, `debug`; `info` is the default, `debug` prints every command trace on the pod's
  console). Firmware newer than 3.10.12; older firmware gets a clean unsupported-feature error.
  Needs the embeddedci release with `BenchPod.log_level()`.
- `set_pull`, `power_on`, `i2c_open`, `expansion` and the guide no longer say the pull resistors
  are 3.3 V only: they pull to the LA voltage, at 1.8 V on firmware newer than 3.10.12.
- With an SDK that takes the pod's own lease, `connect` holds it on the LAN and USB network for as
  long as the session is connected, so other tools and CI runs wait for it (`lease_wait` applies
  there too). After the idle timeout (`--idle-timeout`, default 10 minutes without a tool call) the session disconnects,
  which releases the lease, and the next call reconnects, as over the cloud.
- `status` has `local_lease` (held, holder, purpose, left_s, mine) on a pod with the `lease`
  feature, and warns when someone else holds it; `leased` also covers the pod's own lease.

## 3.0.3

- Needs embeddedci 3.0.3.
- The wiring reference (the `wiring` resource and the end of the `wiring` tool's text) tells the
  agent to load the board's own profile by name and shows one consistent example, the
  process-node bench's `process-node-stm32` profile (UART RX on LA3, I2C SCL on LA1 and SDA on LA2,
  the alarm on LA5). It used to mix that bench's I2C pins with the default pins' UART RX (LA5).
- `set_wiring`'s `profile` description lists the `pulls` key: a map of LA channel to `up` /
  `down`, or a list of channels that pull their own direction.
- `set_pull(las, pull="up" | "down" | "off")`: pull by direction; the pod picks the resistor.
  `enabled` still works (true = each channel's own direction). Channels 1-14; a direction a
  channel can't pull is refused (BP0024, BP0023 without a resistor).
- `pull_status` lists all 14 channels with `state` (up, down, off) and `supported` directions;
  `la_pins` (and the gpio tools' pins) add `pull_dirs`.

## 3.0.2

- Needs embeddedci 3.0.2.
- `wiring` returns `board_header` and `header_map`: the profile on the pod's real I/O header as
  text (each pin in its place, then what to connect to it), for showing the user how to wire the
  board.
- `uart_open`, `capture_uart` and `power_cycle_and_capture` take the
  frame from the wiring profile (`uart_parity`, `uart_stop_bits`) when `parity` / `stop_bits` are
  omitted; `uart_open` reports the frame it used.
- `uart_open` and `capture_uart` take `half_duplex` (a one-wire UART on `rx`) and `entry`
  (`reset_ms`, `tx_low`, `hold_ms`, `idle_ms`, `data_hex`: a boot-mode entry the pod times before
  the session). Needs gateware v57.
- `uart_open` and `capture_uart` take `de` and `de_active_low`: the pod drives an RS-485
  transceiver's DE on that LA channel while it sends. Needs gateware v58.
- Pod features come from the SDK's copy of the firmware's features table for firmware after
  3.10.10 (embeddedci 3.0.2); older firmware is read as before.

## 3.0.1

- Needs embeddedci 3.0.1. The I/O voltage comes from the wiring profile: `connect` sets it from the
  pod's profile (`la_mv`), and firmware 3.10.10+ takes it from the profile on the first LA
  operation. The instructions, the `status` warning and the `la voltage not set` refusal tell the
  agent to ask the user only when the profile sets none, and to set it in the profile
  (`set_wiring` with `la_mv`, then `save_wiring`); `set_la_voltage` is for one session.
- `power_on` also sets the profile's pull resistors (`pulls`, at 3.3 V) before the rail.

## 3.0.0

- Needs embeddedci 3.0. Wiring profiles live on the pod: `wiring` lists them and reports
  `unsaved_changes` with a hint; new tools `save_wiring`, `load_wiring`, `set_default_wiring`,
  `delete_wiring`; `connect(wiring_profile=)` and `power_on(wiring_profile=)`. `set_wiring` changes
  this connection only (version 2: what it leaves out is undefined); `--wiring-autosave`
  (`BENCHPOD_WIRING_AUTOSAVE`) also stores it, never a change of the I/O voltage, rail or SWD target.
- `power_on` applies the profile first (I/O voltage, then the rail) and names the profile in its
  result.
- Refusals with a stable error code show the code, the fix for an agent and the docs link.
- `uart_open`, `capture_uart` and `power_cycle_and_capture` take `parity` (`none`/`even`/`odd`)
  and `stop_bits` (1/2); `uart_open` reports them. Needs firmware 3.10.8+ for anything but 8N1.

## 2.13.21 (never published: these changes ship in 3.0.0)

- Needs embeddedci 2.13.21. New `expansion` tool: attach an I2C/SPI GPIO expander board
  (TCA9555, PCA9555, MCP23017, PCF8574/8574A/8575, TCA6416A, TCA6424A, MCP23S17, 74HC595 and
  74HC165 chains), report it, or detach it. Its pins are `EXT1`..`EXTn` (or names given with
  `names`).
- `gpio_mode`, `gpio_write`, `gpio_read`, `gpio_wait` and `gpio_release` take EXT pins next to LA
  channels; `gpio_write` also takes a list of levels, one per channel; `gpio_read` without `la`
  includes every EXT pin. `gpio_pulse` refuses EXT pins with the reason.

## 2.13.20

- Needs embeddedci 2.13.20: tools on a cloud pod ask again when the pod answers "device busy"
  (a server push or the web app's poll was ahead of them) instead of failing, and `adc_read`
  reports microvolts on firmware 3.10.7 and later.
- `embeddedci_mcp.cli_login` re-exports the SDK's `embeddedci.benchpod.cli_login` instead of
  keeping a copy, so the server and the SDK share one refresh of the `benchpod login` session.

## 2.13.19

- `flash` flashes an ESP32-family target when `target` names one (`esp32`, `esp32s3`, `esp32c3`,
  ...): the pod writes the image over the chip's UART ROM bootloader, with no esptool. `file` is a
  `.bin` or an ESP-IDF `flasher_args.json`; new arguments `rx`, `tx` and `boot` (the target's TXD0,
  RXD0 and IO0/IO9), EN on the reset pin with `nreset`. Needs embeddedci 2.13.19 (now the minimum)
  and pod firmware 3.10.7.

## 2.13.18

- HTTP transport: a loopback bind always checks Host and Origin (only 127.0.0.1, localhost and
  [::1] on its port), whatever the `mcp` version's default, so a web page in the user's browser
  cannot reach it through DNS rebinding. `--auth-token-file` reads the bearer token from a file;
  a token given with `--auth-token` is visible to other users in `ps`, so prefer the file or
  `EMBEDDEDCI_MCP_TOKEN`.

## 2.13.17

- Needs `embeddedci` 2.13.17: `flash` can no longer pass Tcl to OpenOCD through the file name or
  `load_address` (security fix; see the SDK changelog).

## 2.13.16

- `can_close` switches the 120 Ω termination off as well, so a bus opened with `term` no longer
  keeps it in after closing.
- `i2c_open` refused because another connection (the desktop app, the web app or a script) holds
  the pod's I2C master now says so, with that session's pins, instead of pointing at a session
  this server never opened.

## 2.13.15

- `connect` over the cloud to a pod with firmware 3.10.4 works again: its `status` was too large
  for the cloud channel, which failed the connect. `status` now reports the firmware fields as
  unknown with a warning to update to firmware 3.10.5. With firmware 3.10.5's short cloud status,
  `status` fills `firmware.lan_tls` from the `lan_tls` command.
- Needs embeddedci 2.13.15.

## 2.13.14

- Pin directions are on by default: `connect` and `set_wiring` send the wiring profile's DUT
  directions to the pod (`la_dir`, firmware 3.10.4+; older firmware is skipped). `wiring` shows
  each channel's `dut_dir` and both report `directions`; `status` warns when a driven pin kept
  them from going out. Profiles take `dut_dirs` to override a role's or signal's default.
- Needs embeddedci 2.13.14.

## 2.13.13

- I2C master tools (gateware v55+): `i2c_open`, `i2c_transfer` (a NACK returns `ack: false` and
  `nack_at`), `i2c_scan` and `i2c_close`.
- `capture_la` takes `send`: one I2C, SPI or gpio transaction right after the capture arms, with
  its reply in the result's `send`. Without `trigger_la` it triggers on SDA or CS falling, or the
  gpio pin's edge, and keeps 64 samples from before the trigger.
- `la_dir` sets which way each pin's DUT signal goes (the pod then refuses push-pull drivers on a
  DUT output); `set_wiring` sends the profile's directions. `la_pins` rows have `dir` and
  `warnings`.
- The SPI tools take modes 1 and 2 (gateware v55+).
- Needs embeddedci 2.13.13.

## 2.13.12

- `sensor_capture` waits for the DUT's next I2C transaction (up to 2 s) and captures it from its
  START, so a DUT that reads its sensor now and then is caught; a quiet bus is a trigger timeout
  error. Needs pod firmware with the `sensor_la_trigger` capability; older firmware captures at
  once, as before.
- Requires `embeddedci` 2.13.12.

## 2.13.11

- Sensor tools for user-defined sensors (pod firmware with the `sensors` capability) replace the
  built-in models and the GPS receiver: `sensor_library`, `sensor_show`, `sensor_format`,
  `sensor_validate`, `sensor_start`, `sensor_set`, `sensor_stimulus_load`,
  `sensor_stimulus_start`, `sensor_stimulus_stop`, `sensor_fault`, `sensor_fault_clear`,
  `sensor_stop`, `sensor_status`, `sensor_regs` and `sensor_capture`. `sensor_start` and
  `sensor_validate` take a library name or a definition as YAML or JSON text, so an agent can
  write one from a datasheet (`sensor_format` is the reference). The capability flags report
  `sensors` and `sensors_format` instead of `sensor_types` and `gps`. Instance names are 1 to 16
  characters; `sensor_stop` returns the instances it stopped; `sensor_regs` takes `start` 0..255;
  `sensor_capture` (I2C only) takes 1..4096 packed bytes; `fpga_image` takes `emulation`, and the
  emulation image refusals name `sensor_stop` and `fpga_image`.
- Removed: `enable_i2c_sensor`, `set_i2c_sensor`, `i2c_sensor_types`, `disable_i2c_sensor`,
  `i2c_sensor_status`, `i2c_sensor_regs`, `i2c_sensor_capture`, `enable_gps`, `set_gps`,
  `disable_gps` and `gps_status`.
- Requires `embeddedci` 2.13.10 with its `yaml` extra.

## 2.13.10

- Three resources for a capture view (the BenchPod desktop app draws them with zoom and decode
  overlays): `benchpod://capture/la` (the last logic capture as run-length edges),
  `benchpod://capture/adc` (the last ADC capture, every calibrated sample) and
  `benchpod://capture/decode` (the last `decode_la`, I2C transactions with timed segments or UART /
  SPI frames). Resources, not tools, so an agent's tool list does not grow.
- CAN FD (pod firmware 3.10.2+): `can_open` takes `data_bitrate` (CAN FD, bit-rate switching up to
  8 Mbit/s), `can_write` takes up to 64 bytes plus `fd` and `brs`, `can_respond` takes
  `reply_fd` and `reply_brs`. `can_read` frames report `fd` and `brs`; `can_write` returns the
  `dlc` sent and whether it was FD. Requires `embeddedci` 2.13.9.

## 2.13.9

- `vision_*` tools for the AI Vision board (ai-vision-2), on their own connection next to the pod's:
  `vision_connect`, `vision_disconnect`, `vision_status`, `vision_look` (the screen as an image),
  `vision_ocr`, `vision_find`, `vision_wait_for`, `vision_compare`, `vision_screen_health`,
  `vision_calibrate`, `vision_add_reference`, `vision_press`, `vision_tap`. Requires `embeddedci`
  2.13.8, the release with `embeddedci.aivision`.
- `vision_cloud_boards` lists the AI Vision boards on embeddedci.com, and `vision_connect` takes
  `embeddedci:<name>` to drive one from anywhere (signed in with `BENCHPOD_API_KEY` or `benchpod
  login`; `lease_as` takes embeddedci.com's device lease).

## 2.13.8

- Requires `embeddedci` 2.13.7. `capture_la` takes `trigger_pre_samples`, and its result reports
  `pre_samples` and `truncated` (LA up to 48 MS/s with gateware v50).

## 2.13.7

- Requires `embeddedci` 2.13.6, so `capture_adc` `oversample` always works.

## 2.13.6

- `capture_adc` takes `oversample`: convert at 400 kS/s and average down to `sample_rate_hz`. The result reports `oversample`. Needs `embeddedci` with the same option.

## 2.13.5

- `calibration` and the calibrate tools report `adc_comp`, the ADC input's recorded frequency
  response (firmware 3.9.5+). Reference only.

## 2.13.4

- New tool `adc_range`: read or switch the ADC input range (normal ±32.8 V, low ±5.46 V at 6x the
  resolution; analog module v3r4+, firmware 3.9.5+), or run its self-test (`test=true`).
  `analog_path`, `adc_read` and `capture_adc` take `range`; `calibrate_adc_gain` takes `range=low`
  for the low range's gain. `adc_read` reports `range`, `fullscale` and `overrange`, `capture_adc`
  `range` and `clipped_samples`, `calibration` `adc_low_gain_ppm`.
- `set_wiring` takes back what `wiring` returned: the server's `loop_output_*` keys pass through
  like `loop_input_*`, so reading the profile, changing a value and saving it works and keeps them.
- Requires embeddedci 2.13.4.

## 2.13.3

- New tools `calibrate_dac` and `calibrate_adc_gain`: the DMM-guided calibration (firmware 3.9.4+).
  `calibrate` takes `clear_part` (offset, dac or adc); `calibration` reports the DAC lines and
  ADC gains.
- Requires embeddedci 2.13.3.

## 2.13.2

- `calibrate` and `calibration` describe the ADC offset calibration: from firmware 3.9.3 it corrects
  every ADC source, up to 150 mV.
- Requires embeddedci 2.13.2.
- New tool `lan_tls`: the pod's LAN API over TLS (firmware 3.9.3+), HTTPS-only and regenerate.
  `connect` to a network address uses TLS when the pod has it and pins its certificate (from the
  SDK).

## 2.13.1

- Requires embeddedci 2.13.1: `Capabilities.scope` is False on the digital-only board, so `status`
  no longer reports a scope there.
- `generate` and `replay` default to `dac_path` 3v3 instead of 5v, so an agent that leaves the
  output out can no longer put 5 V on a 3.3 V pin. With `route=false` they scale for the output
  last routed (`analog_path` cal1 = 5v, cal2 = 12v), else 5v. `replay_waveform` falls back to 3v3
  for a waveform stored without a path. The instructions tell agents to pick the output the DUT
  pin tolerates. `generate` reports the output it used.

## 2.13.0

- `generate` plays the calibrated 16-bit waveform on firmware 3.9.1+ (through the SDK's
  `generate16`), and its result says which form ran: `bits` 16 or 8.
- Requires embeddedci 2.13.0.

## 2.12.0

- New tool `usb_network`: read the pod's USB network setting, or turn the adapter off over the USB
  link (`set="off"`). Turning it back on is `benchpod usb-network on` on the USB console.
- Needs `embeddedci` 2.12.0 or later (was 2.9): its `usb` connection is what reaches the USB
  network adapter the instructions describe.
- Connection `usb` reaches the full API over the pod's USB network adapter on firmware 3.9.0 and
  later (through the `embeddedci` SDK of the same release), unless Wi-Fi is configured on the pod;
  otherwise it falls back to the USB console as before. `connect`/`status` report the new kind
  `usb_net` when the USB network is in use. A serial device path stays the console.
- New connection form `usb:<name>` picks one of several pods plugged into one computer, by name
  (`usb:baea06`, `usb:benchpod-baea06`). Plain `usb` with several pods errors and lists them.
  `connect`'s `connection` description lists it.
- `status` warns when the USB-C port powering the pod advertises only default USB power (500 mA,
  firmware 3.9.0's `status.usb.source`): it may not carry the pod plus a DUT on the internal 5 V rail.
- A `usb` connection that went to the pod's network address (3.9.0+ with USB networking off or
  down) reports kind `tcp`, and `status` warns which way it went.

## 2.11.0

- `flash` can flash a build uploaded to embeddedci.com instead of a `file`: new `build` (id or
  `latest`), `repo`, `ref`, `artifact` and `server_side` arguments. On an `embeddedci:<pod>`
  connection embeddedci.com runs OpenOCD; on LAN/USB the file is downloaded and flashed locally.
  The result's new `artifact` says which build was flashed.
- `dac_output` returns `code16`, the 16-bit DAC code, next to the 8-bit `code` on firmware 3.8.1 and
  later, and its `voltage` has microvolt resolution there.

## 2.10.0

- `connect` without a connection now uses, in order: `--connection`, `BENCHPOD_CONNECTION`, the
  default connection `benchpod-cli` saved (`benchpod set-connection`), then mDNS discovery. The
  saved connection needs embeddedci 2.10 or newer; with an older SDK the step is skipped.
  **Behavior change:** on a machine with a saved CLI connection, `connect()` goes there instead of
  discovering a pod over mDNS.
- One wiring profile everywhere: on a LAN or USB connection the `wiring` tool (and every tool that
  falls back to the profile) now uses the profile stored on embeddedci.com for the pod, as the web
  UI's Wiring tab shows it, when `BENCHPOD_API_KEY` or the `benchpod login` session is available
  and the pod is registered on that account (embeddedci 2.10 or newer). `BENCHPOD_WIRING` still
  wins, `BENCHPOD_WIRING_SOURCE=local` skips the lookup, and any failure falls back to the
  defaults within about 3 seconds. **Behavior change:** a signed-in user's registered LAN pod
  reports `source: "server"` instead of `"defaults"` when a profile is stored.
- `connect` and `status` report `wiring_source` (`server`, `file`, `dict` or `defaults`).
- The `benchpod login` session is also handed to the SDK for a LAN or USB connection when a login
  exists, so the waveform library works there without an API key too.
- `connect` without a connection, `--connection` or `BENCHPOD_CONNECTION` now looks for the pod
  on the LAN over mDNS (as `discover` does) instead of failing with "no connection given", so
  `BENCHPOD_CONNECTION` is optional for a single pod on your network. When discovery finds no pod
  or several, the error lists the pods it heard (name and address) and what to pass instead:
  `host[:port]`, `usb`, or `embeddedci:<device>` (from `cloud_list_devices`).
- The `connect` description, the `status` hint and the server instructions say so.
- Pod refusals name the tool that fixes them instead of a raw protocol command: "la voltage not
  set; call set_la_voltage first with the DUT's I/O voltage (1.8 or 3.3)", and a pin conflict
  says `release it with gpio_release(la=[4])`, `uart_close`, `disable_i2c_sensor` or
  `disable_gps` (a pull conflict `set_pull(las=[7], enabled=false)`). The error kind and the
  leading words stay the same; hints it does not know pass through unchanged.
- Target power is named the same way everywhere: "internal 5 V (efuse 1)" and "external
  (efuse 2)", in the server instructions, the wiring reference and the tool and result
  descriptions.

## 2.9.0

- Requires `embeddedci` 2.9.0 (pin raised).
- More emulated sensors: `enable_i2c_sensor` takes `sensor` (`bmp280`, `bme280`, `sht4x`,
  `mpu6050`) and `values` (readings by key); `set_i2c_sensor` takes `values`; new
  `i2c_sensor_types` lists the models and their readings.
- Emulated GPS receiver: `enable_gps`, `set_gps`, `disable_gps`, `gps_status` (gateware v48).
- `connect`/`status` capabilities: `sensor_types`, `gps`.

## 2.8.0

- Requires `embeddedci` 2.8.0 (pin raised).
- `UnsupportedFeatureError` gets a hint too: the pod's firmware or gateware lacks the feature, or
  it is the digital-only board without the analog front end.
- The README has a per-tool reference with every parameter and default, the typed refusals and
  the capability flags; a test fails when a tool or parameter is missing from it.

## 2.7.0

- Requires `embeddedci` 2.7.0 (pin raised), which brings the typed refusals and transport errors
  the hints below use.
- A refused command names its kind and what to do: `PodLockedError` (the pod's LAN policy keeps it
  for the cloud or USB), `PodLeasedError` (a cloud job holds the pod, with who and for how long),
  `PodBusyError`, `PermissionDeniedError` (pod `forbidden:` or a server 403) and
  `TransportTimeout`, each followed by a one-line hint.
- `status` warns when a cloud job holds the pod (over the LAN) and when the LAN policy is locked.
- `connect` and `status` report `analog`, `dac_limits`, `flash_kb`, `ota_sig`, `sig_policy`,
  `lan_policy`, `tunnel_max_tier`, `lease_state`, `cloud_ca` and `cloud_proxy`.
- The SDK's typed transport errors reach the agent: a pod that does not answer is a
  `TransportTimeout`, a dropped connection a `ConnectionClosedError`.
- `la_step`: `delay` is described as half the step period (it was "seconds between step pulses",
  which is twice that). `la_step` `steps` and `gpio_pulse` `count` are capped at 65535 and
  `delay`/`width` at 4 µs..65.535 ms, the pod's 16-bit limits (the schemas allowed 10,000,000
  steps and 10 s, which the pod refused).

## 2.6.0

- Over the cloud, `replay` with your own samples and SPI flash staging work above about 1.5 KB,
  and the session token no longer appears in URLs (both from `embeddedci` 2.6.0).
- `power_status` returns `pod`: the pod's own 5 V draw and the USB input total, on boards that
  measure it; null otherwise. `connect` and `status` report the `pod_current` capability.
  Needs `embeddedci` 2.6.0 (pin raised).

## 2.5.0

- `connect` and `status` report the `can` capability (classic CAN on CAN+/CAN-, the `can_*`
  tools). Firmware 3.5.1 announces it. Needs `embeddedci` 2.5.0.

## 2.4.0

- **Breaking:** the 4-20 mA input (J8) is now `current_in` as an ADC source and analog path,
  following firmware 3.4.0; the old name is gone. `adc_read` on it also returns `current` in amps.
- New `calibrate` and `calibration` tools: the pod measures the offset of its 4-20 mA input
  (`current_in`, J8 disconnected) and stores it; `calibration` reads it back and `calibrate(clear=true)`
  removes it. `adc_read` on `current_in` reports the offset it took out. Needs firmware 3.4.0 and
  the matching `embeddedci` release.
- New `current_out` tool: hold a current on the 4-20 mA output (terminal J9), in amps, or read the
  range the output can do. The pod converts and refuses a current outside its range. The output is
  loop powered (it needs an external floating supply) and shares the DAC with the voltage outputs. Needs firmware 3.4.0 and
  `embeddedci` 2.4.0.
- `generate`, `replay` and `replay_waveform` take `dac_path="current_out"` to play a waveform as a
  current on the 4-20 mA output, with levels in amps.
- `capture_adc(source="current_in")` summarises the loop current in amps (new `unit` field in the
  result), and `capture_correlated` takes `source` for the same next to the logic channels, and that capture replays as a current or saves as a recording in mA. `list_waveforms`
  reports each entry's `unit` and `dac_path`. `status` and `connect` report the `calibrate` and
  `current_out` capabilities.

## 2.3.0

- New SPI tools: `spi_flash_info` (JEDEC ID and size), `spi_flash_program` (erase, write and
  verify an image), `spi_flash_read` and `spi_transfer` (raw full-duplex bytes). They use the
  pod's SPI master on the LA pins (firmware 3.3+). Requires `embeddedci>=2.3`.

## 2.2.0

- New `cloud_list_devices`: the pods on your embeddedci.com account and whether each is online,
  without connecting to one. It authenticates with `BENCHPOD_API_KEY`, else the `benchpod login`
  session in `~/.config/benchpod-cli/token.json` (refreshed and saved back when expired). Tools
  that talk to embeddedci.com rather than a pod are named `cloud_*`.
- `connect("embeddedci:<name>")` also works with just `benchpod login`: without `BENCHPOD_API_KEY`
  (and outside GitHub Actions) it authenticates with that session. Requires `embeddedci>=2.2`,
  which also renews the cloud session token during long sessions and reports offline, unknown and
  busy pods clearly.
- Fix: `connect("discover")` failed with "needs the 'zeroconf' package". The server now installs
  `embeddedci[discovery]`.

## 2.1.1

- The README says LA channels 1-14; 2.1.0 still said 12.
- Requires `embeddedci>=2.1`: with 2.0 installed, LA13/LA14 were refused before reaching the pod.

## 2.1.0

- BenchPod v3 pods now expose LA13/LA14: `la_pins`, `gpio_mode`/`gpio_read`/`gpio_write`,
  `capture_la` and trigger channels accept 1-14 (was 1-12). Built on `embeddedci` 2.1.
- `capabilities` in `connect`/`status` gains `board_rev`, `nrst_pin` and `usb_cc`.
- Fix: `reset_target` accepts `pulse` up to 1 s (was 10). The pod never held it longer.

## 2.0.0

Built on `embeddedci` 2.0. From this release the tool names, input schemas and annotations are
frozen for 2.x (`tests/tools_surface.json`).

### Behaviour

- **The bench's wiring profile drives the defaults.** `wiring` returns the effective profile — a
  12-row pin table (what is wired to each LA channel and its bias resistor), the named signals, the
  target-power rail, the UART baud, the SWD target — and `set_wiring(profile, save)` replaces it
  (`save: true` stores it on embeddedci.com for a cloud device). Arguments that used to be required
  are now optional and fall back to the profile: `power_on`/`power_off` `efuse` (the result says
  which rail was used), `capture_uart`/`power_cycle_and_capture`/`uart_open` `rx`, `tx`, `baud`,
  `enable_i2c_sensor` `sda`, `scl`, `address`, and `flash` `swclk`, `swdio`, `nreset`, `target`.
  Channel arguments also accept the profile's names (`rx: "uart_rx"`, `trigger_la: "READY"`,
  `gpio_mode(la: ["TRIGGER"])`). The `benchpod://wiring` resource now leads with the connected
  device's own profile, followed by the static reference.
- **Triggered captures.** `capture_adc`, `capture_la` and `capture_correlated` take `trigger_la`,
  `trigger_edge` (rising/falling/high/low, default rising) and `trigger_timeout` (seconds, default
  10, max 600); the capture summaries carry `trigger: "LA9 rising"`. Needs the pod's
  `capture_trigger` capability; a condition that never happens fails with `TriggerTimeout: …`.
- **Errors are MCP tool errors.** A failing tool used to return a *successful* result
  `{"ok": false, "error", "error_type"}` (while bad arguments raised); now every failure is an
  `isError` result whose message starts with the cause (`FirmwareError: …`,
  `NotConnectedError: …`, `invalid argument: …`). Negative outcomes of completed operations
  (`flash` `ok: false`, `matched: false`) are still normal results.
- **Structured output.** Every tool returns a typed model with an output schema.
- **Server instructions.** Usage guidance is sent at initialisation instead of only living in the
  `benchpod://help` resource; it now includes the required `set_la_voltage` step.
- **Enums, ranges and annotations** on every tool (read-only / destructive / idempotent / open-world).
- **Non-blocking.** Tools run on worker threads under a device lock; long operations send progress.
  Previously a flash blocked the whole server for its duration.
- **Units are volts, seconds and hertz** throughout.
- **Gateware images switch automatically.** `control_loop`, `replay` and `replay_waveform` take
  `switch_image` (default true), put the pod on the gateware image they need (~3 s) and report it
  as `switched_image`; `switch_image: false` fails instead. The server instructions tell agents
  that a switch resets the FPGA.
- **Cloud pods work out of the box** (`embeddedci[cloud]` is a dependency). `connect` waits at
  most `--lease-wait` (30 s) for a busy pod, and an idle session releases its lease after
  `--idle-timeout` (600 s), reconnecting on the next call.
- **HTTP transport:** `--auth-token` / `EMBEDDEDCI_MCP_TOKEN` bearer auth (mandatory for a
  non-loopback bind), `--allowed-host`. Fixed: a `--host 0.0.0.0` server rejected every remote
  client (FastMCP's loopback-only Host check).

### Tools

| 0.1 | 2.0 |
| --- | --- |
| `ping`, `capabilities`, `get_la_voltage` | `status` (connection, capabilities, LA voltage, sessions, warnings) |
| `target_power(efuse, on)` | `power_on` / `power_off` |
| `target_status`, `power_status` | `power_status` (eFuse state + monitors, volts/amps) |
| — | `reset_target` (pulse / hold / release / status) |
| `scope_capture`, `capture_adc` (raw counts) | `capture_adc` (stats, dominant frequency, envelope; `sample_rate_hz`) |
| `capture_logic` | `capture_la` (per-channel summary) |
| `capture_analog` | `capture_correlated` |
| `logic_decode` (captured every call) | `decode_la` (re-decodes the last capture by default) |
| `measure` | removed — `generate` + `capture_adc` |
| `signal_generate(freq, amplitude, offset)` — firmware codes | `generate(freq_hz, amplitude, offset, dac_path)` — volts |
| `i2c_sensor_la_decoded`, `i2c_read_register` | `i2c_sensor_capture(address?, register?)` |
| `enable_pullup`, `disable_pullup`, `pullup_status` | `set_pull(las, enabled)`, `pull_status` (direction-aware) |
| `dac_mux`, `cal_switch`, `route_dac_to_adc`, `adc_from_sma` | `analog_path` (or `command` for raw access) |
| `replay_waveform(target_samples=4096)` | adds `sample_rate_hz`, `window_start`/`window_len`, `fault`, `route`; `target_samples` defaults to 0 |
| `save_capture_as_recording(name, samples, sample_rate_mhz)` | `save_capture_as_recording(name)` saves the last `capture_adc` |
| `la_step(delay_us)` | `la_step(delay)` (seconds) |
| `fpga_image(0 \| 1)` | `fpga_image("loop" \| "deep_replay")` |
| `control_loop` (preset only) | adds `curve` and `input_map` |
| — | new: `disconnect` returns status, `uart_open`/`uart_write`/`uart_read`/`uart_close`, `replay` (volts or last capture, with `fault`), `can_open`/`can_write`/`can_read`/`can_respond`/`can_status`/`can_close` |
| — | new: `wiring`, `set_wiring` |
| — | new: `la_pins`, `gpio_mode`, `gpio_write`, `gpio_read`, `gpio_wait`, `gpio_pulse`, `gpio_release` |
| — | new: `measure_power`, `power_profile_start`, `power_profile_stop` |

New tool groups:

- **Pins and GPIO.** `la_pins` reports every LA channel's owner (`none`, `gpio`, `uart_rx`,
  `swd_clk`, `i2c_sda`, `step`, …), its GPIO mode and level and its bias resistor, plus live pin
  levels when the gateware can read them. `gpio_mode` claims channels as `input` / `output` /
  `open_drain` (one pod command for the whole list, so nothing is half-applied), `gpio_write` drives
  them, `gpio_read` reads any channel, `gpio_wait` polls for a level, `gpio_pulse` emits FPGA-timed
  pulses and `gpio_release` frees them. A channel already in use is refused with
  `PinConflictError: pin conflict: LA5 is in use by uart_rx; …` and a bias resistor that fights the
  mode with `PullConflictError: …`, both carrying the firmware's own message.
- **`la_timing`.** Re-measures a logic capture without re-capturing it: edge times, pulse widths,
  frequency, duty cycle and the delay between two channels (trigger pin → result pin).
- **Power profiles.** `measure_power(duration, efuse, rate_hz, points)` profiles a target-power rail
  and returns average/minimum/peak current, voltage, energy, charge and average power, plus an
  optional downsampled current/voltage trace. `rate_hz` in the result is the rate actually delivered
  and `adc_rate_hz` the sensor's configured conversion rate (ask for 100-500 Hz; it flattens near
  365 Hz). `power_profile_start` / `power_profile_stop` do the
  same around other tool calls; the running profile is session state (`status` shows
  `power_profile_running`) and is dropped on `disconnect`. Needs the pod's `power_profile`
  capability.
- `status` capabilities now include `la_pins`, `gpio_read`, `capture_trigger` and `power_profile`.

The `benchpod://wiring` resource was corrected: NRST uses the pod's reset pin (not LA3) and
LA7/LA8 carry pull-**down** resistors.
