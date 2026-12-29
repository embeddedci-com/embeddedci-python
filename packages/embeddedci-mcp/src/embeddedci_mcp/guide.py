"""Text the server hands to agents: the short server instructions and the reference resources.

``INSTRUCTIONS`` is sent in the MCP ``initialize`` response, which clients such as Claude Code put
straight into the model's context (and cut after about 2 KB), so it is short and says where the rest is:
``GUIDE`` is the resource ``benchpod://help``, ``WIRING`` is ``benchpod://wiring`` and ``SEQUENCES`` is
``benchpod://sequences``.
"""

INSTRUCTIONS = """\
Drive an EmbeddedCI BenchPod: a hardware-in-the-loop tester wired to a real target board (the DUT).

Start every session with connect (a host[:port], 'usb' or 'embeddedci:<device>'; omit it for the configured or only pod),
then call `wiring` first: the bench's profile says which DUT signal is on which LA channel, the I/O voltage and the
target-power rail; arguments you omit come from it, and channel arguments take its names. If a tool says a pin is missing,
ask the user which LA channel it is on. If status warns that no I/O voltage is selected, ask the user for the DUT's
voltage and set it (set_wiring la_mv, or set_la_voltage). status shows firmware, capabilities and open sessions. Not paired
(a status warning, or BP0081): ask the user, then call pair over USB, once. Needs pod firmware 4.0.0+: FirmwareTooOldError means tell the
user to update the pod firmware; ClientTooOldError means tell them to update embeddedci-mcp.

Rules: refusals carry a stable BP code and a fix: follow it. Every LA channel has one owner at a time (gpio_release hands
it back; PinConflictError says who holds it). Power the DUT with power_on / power_off, not by hand. Free pins and power
when you are done. Do not guess pins, voltages or file names.

Timed work (the order and spacing of pin changes, power, CAN frames or bytes matter): run_sequence, after check_sequence;
the language is in the resource benchpod://sequences. Measurements: measure_power, capture_la, capture_adc, decode_la
(capture_la and capture_adc take a trigger_la parameter). Flashing: flash (SWD/JTAG runs OpenOCD; pin programmers such as
UPDI and PIC via target=; detect() reads what is on the board without halting it, invasive only for the targets it
names), usb_flash (a board in its USB bootloader).

More, read when you need it: the resource benchpod://help (flows for flashing, capture, USB, sensors, expansion, cloud
pods, error contract), benchpod://wiring (LA channels, pulls, eFuses, analog paths).
"""



GUIDE = """\
Drive an EmbeddedCI BenchPod: a hardware-in-the-loop tester wired to a real target board (the DUT).

Start every session with:
1. connect — a host[:port] or 'embeddedci:<device>'. Omit it to use the server default (--connection, else BENCHPOD_CONNECTION, else the connection saved with `benchpod set-connection`); with none configured, connect finds the one pod on the LAN over mDNS, and if it finds none or several its error lists them and what to pass instead (a host, 'usb', or a cloud pod from cloud_list_devices). 'usb' reaches the full API over the pod's USB network adapter (unless Wi-Fi is configured on the pod, which turns USB networking off; status then reports kind 'usb_net' when it worked). With several pods plugged into one computer, 'usb' errors and lists them by name; pick one with 'usb:<name>' (for example 'usb:benchpod-baea06'). A serial device path, or 'usb' that fell back to the console (kind 'serial'), only supports status; everything else needs the network, the USB network or cloud. This server needs pod firmware 4.0.0 or later: FirmwareTooOldError on connect means the pod runs firmware 3.x; tell the user to update it (benchpod flash-self, or the firmware update in the web app).
2. The I/O voltage (1.8 or 3.3, the DUT's; 5.0 on a BenchPod v4 pod, see set_la_voltage) comes from the wiring profile's la_mv: connect sets it, so status normally reports one. When status warns that none is selected, the profile sets none: ask the user for the board's I/O voltage and set it in the profile (set_wiring with la_mv, then save_wiring), or call set_la_voltage for this session. The pod refuses flash, UART, LA capture, pull resistors and sensor emulation until it is set.
3. status shows firmware, capabilities, the LA voltage and open sessions.

Pairing (pod firmware 4.0.1+): over Ethernet and Wi-Fi the pod answers only status to a computer that is not paired with it; every other tool fails with BP0081, and connect and status warn about it. USB ('usb') and the cloud ('embeddedci:<device>') need no pairing. pair() pairs the computer this server runs on, once: the user plugs the pod's USB-C port into that computer and you call pair(connection='usb'), or pair(connection='embeddedci:<device>') for a registered pod (organization owner or admin). It changes who can control the pod, so ask the user first; it never turns pairing off. The SDK and the benchpod CLI of the same user share the key, so `benchpod setup` pairs this server too. Then connect again with the network address.

Cloud pods: cloud_list_devices lists the pods registered on embeddedci.com (name, online) without connecting to any; connect to one with its `connection` ('embeddedci:<name>'). Tools named cloud_* talk to embeddedci.com, not to a pod. Test runs (benchpod ci, pytest --embeddedci-upload, build_report): cloud_runs_list finds them, cloud_run_get shows the failed cases and measurements outside their limits, cloud_run_trace the pod calls of a failed case, cloud_run_compare what changed since an earlier run. Cloud access (cloud_* and connect to 'embeddedci:<name>') authenticates with BENCHPOD_API_KEY, else the user's `benchpod login` session; if neither exists, ask the user to run `benchpod login`.

Wiring: the pod has 14 generic LA channels (LA1-LA14) and nothing is fixed. Call `wiring` first: it is the bench's profile, normally one of the named profiles stored on the pod itself (the same ones the web app shows; `profile_name`, the pod's default unless connect(wiring_profile=...) named another): which DUT signal is on which channel, the I/O voltage, the target-power supply, the UART baud, the SWD target. Every channel, baud, supply or SWD argument you omit comes from it, and channel arguments also accept its names ("READY", "uart_rx"). What the profile does not set is undefined: when a tool says a pin is missing, ask the user which LA channel it is on, never guess. Confirm the wiring with the user if it looks wrong. `set_wiring` changes it for this connection only: nothing is stored until save_wiring (or the server's --wiring-autosave). Once the wiring works on the board, ask the user whether to save it, and under which name when it is a different board (save_wiring(name='nrf52840')). `unsaved_changes` in the result lists what is not stored; it is lost on disconnect. load_wiring switches to another stored profile, set_default_wiring changes the pod's default (ask first). power_on applies the profile first (its I/O voltage, then the supply) and records it on the pod. Refusals carry a stable code (BP0009 ...) with the fix; follow it. ClientTooOldError means this MCP server is older than the pod's firmware: tell the user to update embeddedci-mcp (uvx embeddedci-mcp@latest, pip install -U embeddedci-mcp, or the benchpod plugin), then reconnect; retrying will not help. Target power is named supply='5v' (the pod's 5 V, eFuse 1) or supply='external' (your own supply, eFuse 2) in the power tools (efuse=1 or 2 is deprecated); on BenchPod v4 (power_status lists them in supplies) supply='3v3' and '1v8' are the switched J1 pin 17 and 18 outputs, off unless the pod's default profile enables them (firmware before 4.2.3: on from boot), only one of them on at a time unless that profile enables both (BP0122), with no current monitor, and the wiring profile's supply can be one of them. The DUT's reset line goes to the pod's own reset pin: flash(nreset=true), reset_target. sig_lock reads the signature policy; its require_pq and revoke cannot be undone over the network (only the pod's USB serial console clears them): never use them without the user's explicit yes. loader_update checks (no arguments) or writes the boot loader of the running release; the write needs the user's explicit yes first, because a power cut during it leaves the pod needing BOOT0 + USB DFU.

GPIO: each LA channel has one owner at a time. gpio_mode claims channels (input/output/open_drain), gpio_write drives them, gpio_read reads any channel's live level, gpio_wait polls for one, gpio_pulse emits FPGA-timed pulses, gpio_release frees them. Release a GPIO channel before uart_open, flash or sensor_start uses it, otherwise the pod refuses with PinConflictError BP0031 ("LA4 is in use by gpio; free LA4 first: gpio_release(la=[4]) ..."): the error names the tools that free the channel (gpio_release, uart_close, sensor_stop); la_pins shows every channel's owner. Captures observe all 14 channels whatever owns them.

More GPIOs: expansion(chip, addr, sda, scl) attaches an I2C/SPI expander breakout (tca9555, mcp23017, pcf8574, 74hc595, ...; expansion() lists them) on 2-5 LA channels and names its pins EXT1..EXTn. gpio_mode, gpio_write, gpio_read, gpio_wait and gpio_release then take 'EXTn' (or names given with names=) next to LA channels; each call is a bus transaction (milliseconds), so gpio_pulse, triggers and la_dir refuse EXT pins. expansion(detach=true) puts every EXT pin back to input.

µA currents: the pod's own current monitors step about 125 µA. For sleep currents wire a shunt in series between the target-power output and the DUT and an INA breakout across it, put it in the wiring profile's monitors list (connect attaches it: {chip, addr, shunt_ohm, name, sda, scl}) or attach it with expansion(chip='ina226', shunt_ohm=10, sda, scl), one chip per call (also ina228, ina238, ina219, ina260, ina3221; the LA voltage must be 3.3 V or 5 V; no EXT pins), then measure_power(monitor=<name>) (the name 'ina226@0x40', or the name it was given; monitor=true when exactly one is attached), power_status (monitors) or power_profile_start(monitor=...). An INA226 on 10 ohm resolves 0.25 µA up to about 8 mA.

Typical flows:
- Flash and boot: flash(file) then power_cycle_and_capture(until_regex) — with a wiring profile that is all; otherwise pass swclk, swdio, target, nreset and rx, tx.
- Flash a chip over its own programming pins (firmware with `prog_flash`, no SWD or bootloader needed): flash(target='avr-updi' | 'pic' | 'efm8' | 'attiny-tpi' | 'xmega' | 'msp430', file=.hex/.elf/.bin). The pod runs UPDI (tinyAVR 0/1/2, megaAVR 0, AVR DA/DB/DD), PIC ICSP (PIC16F1xxx, PIC16F18xxx, PIC18F Q), C2 (Silicon Labs EFM8), TPI (ATtiny4/5/9/10/20/40/102/104) PDI (XMEGA) or Spy-Bi-Wire (MSP430 FRAM parts: clk = TEST, data = RST, gateware v52+) itself and the SDK splits the image into the chip's memories (flash, EEPROM, fuses, user row). Pins: a wiring-profile signal named for the protocol (UPDI, ICSPCLK/ICSPDAT, C2CK/C2D, TPICLK/TPIDATA, PDI_CLK/PDI_DATA, SBWTCK/SBWTDIO, MCLR) or swd_swclk/swd_swdio, or pass clk, data, reset_pin; pic and attiny-tpi use the pod's reset pin (nreset). Run flash(..., dry_run=true) first: it only reads the chip's ID (dry_run exists for these targets only; an SWD, JTAG or ESP32 flash refuses it). erase is 'chip' by default (unlocks a locked chip, erases it); device names the chip when you want the check. ATtiny4/5/9/10/20/40 need a 5 V supply, which the pod's 1.8 and 3.3 V programming pins cannot give: flash fails before writing. A failure says what to check; the xip_prog blob (`benchpod install-blobs`) must be installed.
- Find out what is on the board: detect() (power_on first). It reads the debug port IDs over SWD and JTAG without halting or resetting the chip (pod firmware with `dap_id`; older firmware is listed in skipped), the device mounted on the USB host port (usb_host first; detect never turns host mode on), and with invasive=true (the default) also the programming-mode ID of UPDI, PIC, C2, TPI, PDI and MSP430 Spy-Bi-Wire chips and the ESP32 ROM loader, which reset the chip (invasive=false: only SWD, JTAG, USB). A probe runs only when the wiring profile has its pins, a programming protocol only for a signal named for it (never on the SWD pins), and a pin owned by gpio, uart or a sensor is skipped with its owner. Read each finding's confidence: high is an exact match, medium a known vendor and core but an unknown part, low a debug port alone. detect finds the chip; flash writes it.
- SPI flash (a 25-series chip on four LA pins, wiring spi_sclk/spi_mosi/spi_miso/spi_cs): spi_flash_info to see it answers, then spi_flash_program(file, addr); hold_reset=true keeps the DUT off the bus. spi_transfer talks to any other SPI device.
- Flash over USB (firmware 4.0.3+, LAN or cloud, not connection 'usb'): the pod hosts the board's USB port (digital v4: its USB-A port; older pods: USB-C through a breakout). usb_host reads or starts host mode and reports the device that enumerated; usb_flash(file) starts host mode itself and picks the loader from the file and the board: UF2 or drag-and-drop drive (Pico, Adafruit, DAPLink), DFU and the STM32 ROM loader, Teensy, Arduino AVR and SAMD, ESP32 (`reason` says why; .hex and .dfu files are converted). There is no mode to choose; the board must already be in its bootloader where it needs a button (Pico BOOTSEL, STM32 BOOT0, Teensy). connected=false in usb_host means no D+/D- link; line_speed 'low' means D+/D- are swapped. A Pico in BOOTSEL gets a .bin or .hex through PICOBOOT (every page read back); verify=true reads a drive back (FAIL.TXT, CURRENT.UF2). The board's serial port is a UART like any other: uart_open(port='usb') or capture_uart(port='usb') (baud, dtr, rts; no pins) reads its boot log over the cable it was flashed through. usb_check(test) measures the board's own USB firmware with its VBUS on the 5v supply (eFuse 1) (power_on first): enumerate, power, suspend, reset, replug; passed false is a result. usb_hid(action) lists the board's HID interfaces and catches its input reports: list, start, read, stop.
- I2C master (gateware v55+): set_pull(la=[sda, scl], pull="up"), i2c_open, then i2c_transfer(addr, write_hex, read) or i2c_scan; i2c_close. capture_la(send={...}) runs one I2C, SPI or gpio transaction right after the capture arms and triggers on it. la_dir marks DUT outputs so the pod never drives against them; connect and set_wiring send the wiring profile's directions, so this is on by default.
- Interactive console: uart_open, power_on, uart_read(until_regex), uart_write, uart_close.
- Emulate sensors (I2C, SPI, UART, analog; firmware with the 'sensors' capability): the pod plays a sensor from a definition. sensor_library lists ready ones (bme280, bmp280, sht4x, mpu6050, gps_nmea, ...) and sensor_show gives one's YAML and params. For I2C, set_pull(la=[sda, scl], pull="up") on LA1-LA6 (LA7/LA8 pull down only) first. sensor_start(definition=<name or YAML>, pins={sda, scl} | {tx} | ...), then sensor_set(instance, values) changes readings, sensor_stimulus_load + sensor_stimulus_start play values over time, sensor_fault injects a fault, sensor_status shows bus activity, sensor_capture waits for the DUT's next transaction on an I2C sensor's bus and decodes it, sensor_stop ends it. A part the library lacks: read sensor_format, write a definition from the datasheet, check it with sensor_validate, then sensor_start it. A GPS module is gps_nmea on pins={tx: <LA wired to the DUT RX>}.
- Analog: dac_output (DC), generate (sine/square/sawtooth) and replay drive the DAC and route its path; adc_read gives one calibrated value, capture_adc a waveform summary; dac_stop ends any DAC output.
- 4-20 mA input: adc_read(source='current_in') reads terminal J8 and returns current in amps (0.004 to 0.020 for a live loop) next to the voltage across the sense resistor (249 ohm; from analog module v4 100 ohm behind a 30 mA limiter, read in the low range by default, so a reading stuck near 28.5 to 31.5 mA is the limiter). calibration shows whether the pod has calibrated its ADC offset there. If not, analog readings can be off by up to about 50 mV: ask the user to disconnect J8, then calibrate (once per pod, stored on the pod; it corrects every ADC source).
- 4-20 mA output: current_out(current) holds a loop current on terminal J9, in amps (0.012 is 12 mA), and returns the current actually held and the range. It needs an external floating loop supply on J9 and cannot go below about 4 mA or above about 20 mA. It shares the DAC with the voltage outputs and switches them off; dac_stop does not return the loop to 4 mA, current_out(0.004) does. The loop must float: nothing in it may touch pod ground, also not through a target that shares a ground with the pod (SWD, UART). Ask the user how J9 is wired first, and never suggest wiring J9 straight into J8. generate and replay take dac_path='current_out' to play a waveform as a current (levels in amps); capture_adc(source='current_in') summarises the loop current in amps.
- Gateware images: the FPGA runs either the 'loop' image (control_loop) or the 'deep_replay' image (replays longer than 2048 samples). control_loop and replay switch automatically (~3 s; switched_image in the result says so). A switch resets the FPGA and stops any DAC output, UART session or sensor emulation, so start those after it. fpga_image switches explicitly. I2C/SPI/UART sensors run on a third, emulation image that sensor_start loads by itself (control_loop and deep replays are unavailable while it runs). From gateware v65 the emulation image has no SWD, JTAG, SPI master or I2C master: flash first, then start the sensors. While sensors run, flash (SWD/JTAG), spi_*, i2c_*, expansion and capture_la with send i2c/spi refuse with BP0059 (sensor_stop first); with no sensors running the pod switches to the loop image by itself (~3 s).
- Logic: capture_la, then decode_la (i2c/uart/spi/usb/modbus/can/pwm/onewire/smbus/pmbus; usb full speed needs a 48 MS/s capture) re-decodes that capture without re-capturing, and la_timing measures edge times, pulse widths, frequency and the delay between two channels (e.g. trigger pin to result pin).
- Triggers: capture_adc, capture_la and capture_correlated take trigger_la (+ trigger_edge rising/falling/high/low, trigger_timeout seconds) to start on an event rather than immediately, so t = 0 is that edge. Without the trigger firing the tool fails with "TriggerTimeout: ...".
- Power profiles: measure_power(duration) reports the DUT's average/minimum/peak current, voltage, energy and charge over a window, with an optional trace (points). To profile across other tool calls, bracket them with power_profile_start and power_profile_stop.
- Timed sequences: when the order and spacing of pin changes, power, CAN frames or bytes matter to the DUT ("hold BOOT0 high, power on, release NRST 5 ms later"), write one small Python def and run_sequence it: the pod runs every step at its deadline on its own clock, and the result lists each step's timing level (hard: FPGA frames armed before the deadline, within 84 ns, gpio and other FPGA writes at least 41 us apart, 45 us inside a loop; bounded: a prepared write at the deadline within 2 us; best_effort: the whole command at its deadline), planned, issued and late time plus faults and checks. Read `summary` first: the verdict and why, the failing faults with their lines of `source`, what safe_state did and timing problems (`timing.health`). require='bounded' or 'hard' refuses a program with a slower step, trigger_out and mark_steps drive a pin for a scope, capture/capture_checks measure the run on the pod's own recording. The program can decide on the pod (if, for over range, while only inside `with deadline(T):`, wait_for an edge, a condition, UART bytes or a CAN frame; start_on makes t0 an external edge): a step in a loop comes back once per pass (`iter`). Safety, for loads and outputs that must not stay on: `with safe_state():` lists calls (gpio, power_off, dac_output, current_out) that run when the body trips, before `finally`; `monitor(bp.gpio('ESTOP').read() == 0, every=100 * us, on_fail='safe_state')` watches a pin or ADC value while the body runs (GPIO every 50 us or more, ADC every 500 us or more, at most 4 monitors and 40 % of the pod; the pod answers ping and status between samples only when every is 400 us or more); `max_duration=` on a gpio, dac_output, power_on or current_out step limits how long the output may stay away from its default; `link_timeout_s` trips the run when the connection goes silent, and `safe_state_on='any_fault'` also trips on a failed check or a wait timeout. A trip stops the body, runs safe_state then finally, and shows in `safe_state.reason` (monitor, link, abort, timeout, max_duration, max_misses, fault); the verdict is failed for a DUT fault (monitor, max_duration), error for a bench fault. Limits: 512 steps, 16 KB of source, a body of up to 60 s (timeout_s up to 600), loops over range() of at most 10000 passes in all and 4 deep, `at()` not after or inside a block, a sleep() whose length is only known during the run, loop bounds from a read and while outside a deadline are not supported yet, hard steps in a loop at least 45 us apart. Tasks: `with task(name='heartbeat'):` at the top level of the body runs a block next to the body on its own times (at most 3; the body's end waits for it, or write cancel_at_end=True to cancel it then; a fault in any cursor stops all; two cursors may not use one pin or bus while both run, BP0114 at the later step's line); the result's `tasks` say how each ended (done, cancelled, failed) and every step has `task` and, when it waited for another cursor's step, `waited_for`. check_sequence compiles it first and shows the planned timeline, each monitor's load, the tasks with their possible conflicts and the loops without a pod. Fault sets (`with fault_set(...)`, switched by fault_on or by a condition, an edge or a duration), `stimulus()` on emulated sensors and DAC outputs and `bp.capture(...)` as a step are in benchpod://sequences; run_timeline sends many timed commands as a list. A single command, or steps where timing does not matter, use the dedicated tools.
- CAN: can_open (mode 'internal' self-tests a lone pod), can_write, can_read, can_respond, can_close. can_write and can_respond take `fault` (skip or corrupt the frames the pod sends: a missing or wrong reply).

Units are volts, amps, seconds and hertz. A tool that cannot do what was asked fails with an error that names the cause (for example "FirmwareError: la voltage not set; the wiring profile sets no I/O voltage ..." or "NotConnectedError: ..."). A completed operation with a negative outcome is a normal result: flash returns ok=false with its logs, a UART capture returns matched=false. Policy refusals have their own names: PodLockedError (the pod's LAN policy keeps the command for the cloud or USB), PodLeasedError (a cloud job holds the pod; wait and retry), PermissionDeniedError (the credential needs an owner/admin role or access to the device). UnsupportedFeatureError means this pod cannot do it at all (its firmware or gateware lacks the feature, or it is the digital-only board without the analog front end): check the capabilities in status instead of retrying.

flash runs OpenOCD on the machine hosting this server and reads `file` from that machine's filesystem. To flash a build uploaded to embeddedci.com (GitHub Actions upload-artifact or the pytest build_report fixture), pass `build` (its id, or 'latest') and/or `repo`/`ref` instead of `file`: on an 'embeddedci:<pod>' connection embeddedci.com runs OpenOCD itself, on LAN/USB the file is downloaded and flashed here (needs BENCHPOD_API_KEY or `benchpod login`). Over the cloud the device is shared: connect takes an exclusive lease, released by disconnect or after the server's idle timeout (the next call reconnects).

AI Vision board (ai-vision-2), when the bench has one: a camera on the DUT's screen, driven by the vision_* tools next to the BenchPod ones (a separate connection: vision_connect, or AIVISION_CONNECTION). vision_look returns the screen as an image so you can read it yourself; vision_calibrate once per fixture (corners from vision_look(space='camera')) so boxes and taps are in screen pixels; vision_find / vision_ocr locate text and buttons; vision_press finds an element, taps it with the board's actuator and can verify the next screen (verify_text); vision_wait_for waits on the board; vision_compare checks against a reference stored with vision_add_reference. A press of text that is not on the screen fails with NotFoundError and lists the visible text.
"""

WIRING = """\
BenchPod wiring reference

The pod has no fixed pin roles: 14 generic logic-analyzer channels (LA1-LA14) on the DUT
header, and any DUT signal can be on any of them. Load your board's profile: the pod stores
named profiles (load_wiring(name), or connect(wiring_profile=name)); `wiring` shows the one in
use. The pod's default pins (UART RX LA5, I2C SDA LA1 / SCL LA2) are not any particular bench.
Always confirm the real wiring with the user. One example, the process-node bench (a
NUCLEO-F446RE; profile 'process-node-stm32' from the examples repository), is wired like this:

  DUT signal                  Pod connection               Tool arguments
  --------------------------  ---------------------------  ---------------------------------
  SWCLK                       LA11                         flash swclk=11
  SWDIO                       LA12                         flash swdio=12
  NRST                        pod reset pin (J1 pin 22)    flash nreset=true, reset_target
  UART: DUT TX -> pod         LA3                          rx=3
  UART: DUT RX <- pod         LA4                          tx=4
  I2C SCL / SDA               LA1 / LA2                    scl=1, sda=2 (engage their pull-ups)
  ALARM (DUT output)          LA5                          signal "ALARM"
  Target power                the pod's 5 V (5v supply)    supply='5v' (your own: 'external')

Pull resistors: set_pull(la=[...], pull="up"|"down"|"off"); the pod picks the value. pull_status shows each
channel's supported directions; they pull to the LA voltage (v3 boards) or to J1 pin 21 (BenchPod v4).
  v3 boards: LA1, LA2   4.7k up      LA3, LA4   2.2k up      LA5, LA6   10k up
             LA7, LA8   10k down only    LA9-LA14   none
  BenchPod v4 (digital v3r4): every channel pulls up or down, 10k or 2.2k (the pod picks by pin function); pull_status shows it.

LA I/O bank: 1.8 V or 3.3 V, on BenchPod v4 also 5.0 V. Match the DUT's I/O voltage with la_mv or set_la_voltage. J1 pin 21 is VREF OUT only. Do not connect a DUT supply.

Analog:
  DAC outputs  '3v3', '5v', '12v' (bipolar +/-12 V)   — dac_output, generate, replay
               generate and replay default to 3v3: pass the output the DUT pin tolerates (5v and 12v
               can damage a 3.3 V pin; ask the user which SMA is wired if unsure).
  ADC sources  'ext' front SMA (true volts, the /12 divider is applied), 'cal1' (5 V DAC loopback),
               'cal2' (12 V DAC loopback), 'current_in' (4-20 mA input, J8)   — adc_read, capture_adc
  4-20 mA      output J9 (current_out): loop powered, pin 1 plus to an external floating supply (8 V plus
               20 mA times the loop resistance, 30 V at most), pin 2 the loop return (not pod ground).
               Nothing in that loop may touch pod ground. Input J8 (current_in): pin 1 plus, 249 ohm to
               ground (100 ohm behind a 30 mA limiter from module v4), pin 2 ground. Do not wire J9 straight into J8.

CAN: CAN+/CAN- through a TCAN1044 transceiver; the 120 ohm termination is switchable (can_open term).
"""

SEQUENCES = """\
Timed sequences: the language of run_sequence and check_sequence.

A sequence is one Python `def` (optionally `@on_pod` above it) whose first parameter is the pod (`bp`). The pod runs it
on its own clock: every step starts at its planned time, counted from the start of the body (t0), so waits never add up
drift. Line 1 is the first line of the text you send; every line number in a result refers to it.

The text may hold more `def`s above the sequence (the last `def` is the sequence). The sequence calls them with the pod
first, as a statement, `v = f(bp, ...)` or `return f(bp, ...)`; the pod copies each body to its call, so the timing is
the same as if you had written the steps there. A called `def` sees only its own names, its `return value` is its last
statement, and it has no monitor or task blocks. Not allowed: recursion, a `def` nobody calls, a call inside an
expression. At most 8 `def`s, calls 3 deep. Needs pod firmware 4.1.0 or later with `sequence_calls`.

print(...) or log(...) records a line in the result (`prints`, each with its line, section and time since t0; at most 8
values of which 4 numbers, 64 lines a run, the rest in `prints_dropped`). Allowed in setup, the body, tasks, called defs and
finally, not in safe_state or fault sets. Needs pod firmware 4.1.0 or later with `sequence_print`.

Calls (they mirror the SDK): bp.gpio('BOOT0').high() / .low() / .pulse(2 * ms) / .release(), bp.power_on('3v3'),
bp.power_off(), bp.can.write(0x7F, b'\x01'), bp.i2c.write_read(0x48, b'\x00', 2), bp.adc_read('ext'),
bp.trigger_out(pin, pulse=1 * us). Time: sleep(5 * ms), at(10 * ms) (absolute from t0). Units: s ms us ns V mV A mA uA
Hz kHz MHz. Pin and supply names come from the wiring profile. No imports; sleep, at, prepare, setup, safe_state, monitor,
task, deadline, rising, falling, edge, fault_set, stimulus and the stimulus segments are built in.

Structure: `with prepare():` runs untimed before t0. `try: ... finally:` always runs, also after a fault or an abort;
free pins and power there, the run does not clean up for you. x = expr, check(cond, 'message') and assert cond, 'message'
record a failed condition as a fault (they do not stop the body), fail('message'), one return.

Control flow runs on the pod: if/elif/else on any expression, `for` over range() with bounds known before the run (at
most 10000 passes in all, 4 nested), `while` only inside `with deadline(T, fault=True):`, break, continue, up to 16
number variables. Write n = n + 1, not n += 1. A decision needs 20 us before the next step.

Waits: bp.wait_for(rising('READY'), timeout=10 * ms) (also falling, edge); bp.wait_for(bp.adc_read('ext') > 1.2,
timeout=20 * ms, every=200 * us); bp.uart.wait_for(b'APP_OK', timeout=5); bp.can.wait_for(0x123, timeout=50 * ms). The
steps after a wait are timed from its edge, 60 us at the earliest. A wait that runs out is a wait_timeout fault.

Timing levels (the `level` of every body step): hard (an FPGA frame armed before the deadline: gpio, la_step,
trigger_out, dac_output, adc_read, spi.xfer, i2c.write; lands within 84 ns of the plan; keep hard steps in a loop 45 us
or more apart), bounded (a prepared FPGA write at the deadline; within 2 us), best_effort (the whole command at the
deadline: power, CAN, I2C reads, SPI; tens of us to a few ms late) and wait. Steps with no sleep or at between them chain:
the pod moves the later one after the earlier one's write. `require` ("hard", "bounded", or a tolerance in seconds such
as 1e-6) refuses a program with a step below that, with SequenceLevelError at the step's line. Two steps closer than
their resource needs (writes on the FPGA link are about 7 us per pin apart at least) are refused with
SequenceScheduleError unless allow_overlap is set. A bounded step more than 2 us late is a timing fault, a warning by
default.

Safety: `with safe_state():` (up to 16 calls that put the bench in a safe state; runs when the body trips, then
finally). `monitor(bp.gpio('ESTOP').read() == 0, every=100 * us, on_fail='safe_state', name='estop')` at the start of
the body watches the DUT while it runs (at most 4 monitors, 40 % of the pod; GPIO every 50 us to 10 s, ADC every 500 us
or more; on_fail 'fault', 'abort' or 'safe_state'; confirm=N violations in a row). max_duration=50 * ms on an output
step puts it back after that long. link_timeout_s trips the run when the connection goes silent. safe_state_on
('emergency' or 'any_fault') says which faults run safe_state.

Tasks: `with task(name='heartbeat'):` at the top level of the body runs the block on its own times next to the body (at
most 3). The body goes on at once and waits for the task at its end; cancel_at_end=True cancels it instead. Two cursors
may not use one pin or bus while both run (SequenceResourceError, BP0114).

Measured runs: `capture` records the pod's own pins (and the ADC) on the same clock; each step then has measured_us and
measured_offset_us, and `capture_checks` (assert_timing, stays_in, settles_within, responds_within, cycle_time) are evaluated on
the capture. start_on makes t0 an external edge (not with trigger_out or capture).

Capture as a step: `bp.capture(la=['ALARM', 6], adc='ext', trigger=rising('ALARM'), pre=1 * ms, post=2 * ms,
timeout=50 * ms, require_trigger=True)` in the body records around its own step (the window counts from the step's
time, not from t0). Without a trigger the window is [T - pre, T + post]; with one it ends `post` after the edge,
`timeout` is how long it waits for it (needed with a trigger; no edge is a capture_timeout fault with
require_trigger). One capture per program (the step or the `capture` argument), not in setup, finally, safe_state, an
if, a loop or a task, and no wait or control flow before it. The result's `capture` has `step`, `window_us` and
`trigger` {kind, la, triggered, t_us}. A refusal is BP0112 with a reason (memory names the rate that fits).

Fault sets: declare up to 4 at the top of the function, after `with setup():` and `with safe_state():`:
`with fault_set('bad_link'):` holding up to 8 actions (bp.gpio writes, bp.sensor.fault, bp.can.fault; nothing runs
there). The body switches them with `fault_on('bad_link')` and `fault_off('bad_link')` (restores in reverse; a gpio
goes back to its state before the run's first write); `fault_active('bad_link')` is a condition. Every set still on is
switched off at the body's end, before finally. A set can switch itself: `fault_set('x', when=bp.adc_read('ext') >
1.5, until=bp.gpio('ACK').read() == 1, duration=5 * ms, every=500 * us, confirm=2)` (sampled like a monitor, counts
against the 4 monitors and the load; `duration` up to an hour, also after each switch-on), or on an LA edge with
`when=rising('ACK')` (also falling, edge; gateware 71 or later; the FPGA replays the set's gpio actions within a few
clocks; one such set, and then no step runs hard). The body must not drive a set's pins. BP0116 refuses a set with a
reason (too_many, action, restore, latch_in_use, gateware). The result's `fault_sets` list each set's switches (on,
source step/when/until/duration/end, t_us, took_us).

Stimulus: `stimulus('env.temperature_c', hold(25, 100 * ms), ramp(25, 85, 1.0), name='warm')` drives a param of a
running sensor emulation (`sensor_start` first; target is instance.param) over time from the step's time;
`stimulus('cal1', ramp(0, 1.5, 10 * ms), rate=...)` plays a DAC output ('3v3', '5v', '12v', 'cal1'; route it first with
bp.dac_output in setup; one DAC stimulus at a time; nothing else may move the DAC meanwhile). Segments: hold, step,
ramp, sine, saw, pulse, noise, data(times, values), seg_repeat(count, ...); repeat=True loops. A new stimulus on a
target replaces the old one; stimulus_stop(target) stops it (also in finally); stimulus_done(target) is a condition.
At most 4 stimuli, 64 segments, 256 data points. Sensor values update on a tick of 10 to 100 Hz (25 % of the
executor). BP0117 refuses with a reason (target, segments, too_many, stim_loaded, resolution, engine_busy). The result's
`stimuli` (one per call: start_us, stopped, last, ticks, late_ticks) and `sensor_tick` (tick_hz, planned_us, slipped).

Faulty CAN frames: bp.can.fault(0x100, 'skip' or 'corrupt', byte=0, xor=255, count=0, every=1) makes the pod skip
or corrupt the frames it sends with that id (can.write steps, can_respond replies); bp.can.fault_remove(id, action)
and bp.can.fault_clear() undo it (at most 4 rules). The can_respond and can_write tools take a `fault` argument too.

Timeline: when the commands are many or decided as you go, the run_timeline tool takes a list of commands with times
(at_s or after_s) and the pod runs each at its time (over USB and the LAN commands 2 ms apart run on time; over the
cloud about 40 commands a second). It has no waits or decisions on the pod: those are run_sequence.

Fault policy (`faults`): category, 'bench', 'dut' or a BP code mapped to fail, warn, ignore or retry(n). Categories:
step_error, connection, safe_state, monitor, max_duration, start_timeout, timing, unsplit, expect, bus, power,
wait_timeout, deadline, capture, capture_timeout. Everything fails except unsplit (ignored), capture and timing
(warnings). timing(max_misses=2) lets two misses through.

Limits: 512 steps, 16 KB of source, the body up to 60 s (timeout_s up to 600). While a sequence runs the pod answers
other commands with `busy`.

Example:
    @on_pod
    def bootloader(bp, hold=5 * ms):
        try:
            bp.power_off()
            sleep(50 * ms)
            bp.gpio("BOOT0").high()
            bp.power_on()
            sleep(hold)
            bp.gpio("NRST").pulse(2 * ms)
        finally:
            bp.gpio("BOOT0").release()

The result: `summary` first ('PASSED: 20 steps (20 bounded), worst late 3 us (line 3), 0 faults, 4 ms' or 'FAILED
(device): line 8: bus: NACK. Fix: ...'), then faults, the text `table` of every step, and the steps that need a look
(`steps='all'` lists all). Compile errors, schedule conflicts and unmet levels come back as tool errors with the line,
column, message and fix.
"""
