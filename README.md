# Zelos Typhoon

A Zelos extension for Typhoon HIL Control Center. Trace every analog and digital signal of the simulation running in Control Center, live, in the Zelos App. It attaches to the Control Center already open on the computer: it never starts Control Center, loads a model, or starts or stops the simulation. A model variable changes only when you write it with an action.

## Features

- 📡 **Every signal**: Analog and digital signals of the loaded model, read by name each poll
- 🔌 **Attach only**: Works beside HIL SCADA or your own test script; Control Center is found, never started
- 🛡️ **Never drives the simulation**: No model load, no start or stop; the extension never writes on its own
- 🔄 **Follows the model**: A model that is loaded, changed or unloaded is described again; new signals join the trace
- 🎛️ **Model variables**: List, read and write the model's settings (SCADA inputs, sources, machines, outputs) on request; every write is checked and read back
- 🤝 **Shares Control Center**: Reads are paced to the time Control Center takes to answer, so HIL SCADA and your scripts keep their share
- 🧪 **Demo mode**: Built-in demo model for testing without Control Center

## Requirements

- Typhoon HIL Control Center running on the same computer as the Zelos agent, with a model loaded on a HIL device or Virtual HIL
- Verified with Control Center 2026.4
- Nothing else to install: the extension brings the Typhoon HIL API package (`typhoon-hil-api`) it talks to Control Center with

## Quick Start

On the computer that runs Control Center, with the agent running:

```bash
zelos extensions install zeloscloud/zelos-extension-typhoon
zelos extensions start zeloscloud.zelos-extension-typhoon
```

In the app:

1. **Install** the extension from the Zelos App
2. **Open** Control Center and load your model, from HIL SCADA or a script (no Control Center yet: Advanced > Demo)
3. **Start** the extension; there is nothing to configure (Auto-configure reports the Control Center and model it finds)
4. **View** real-time model signals in your Zelos App

## Configuration

| Setting | Default | Description |
|---------|---------|-------------|
| Poll Interval | `0.1` s | Signal read period while a model is loaded; longer when Control Center answers slowly (see Sharing Control Center) |
| Include / Exclude | | Signal name globs (`machine 1.*`, `*.i_a`, `*PWM_Modulator*`); exclude wins |

Globs match the whole Control Center signal name: `*` is any text, `?` one character, case-sensitive.

### Advanced

| Setting | Default | Description |
|---------|---------|-------------|
| `prefix` | `Typhoon` | Trace source |
| `timeout` | `3` s | Wait for one Control Center request (at most 5 s) |
| `log_level` | `INFO` | Logging verbosity |
| `demo` | off | Built-in demo model instead of Control Center |

### Trace layout

A signal name is split on its last `.` into event and field; earlier dots become `/`. A name without a dot goes to `signals`.

| Control Center name | Event | Field |
|---------------------|-------|-------|
| `machine 1.Stator.i_a` | `Typhoon/machine 1/Stator` | `i_a` |
| `machine 1.mechanical speed` | `Typhoon/machine 1` | `mechanical speed` |
| `Ia` | `Typhoon/signals` | `Ia` |
| `3ph_inverter 1.Phase A.PWM_Modulator.BOT_1` | `Typhoon/3ph_inverter 1/Phase A/PWM_Modulator` | `BOT_1` |

| Event | Fields |
|-------|--------|
| `Typhoon/_model` | connected, state (`running`, `stopped`, `no_model`, `busy`, `disconnected`), model file, counters, poll time, poll rate, simulation time, last error |
| `Typhoon/log` | the extension's log |

Analog signals are traced as floats, digital signals as integers. Each poll is stamped once, with the host time of the read. Characters a trace name cannot hold become `_` (`HIL0 Capture/Scope Trigger` is `HIL0 Capture_Scope Trigger`); two names that end up equal, or that differ only in case, are both traced, the second as `<name>_2`. Components whose names differ only in case share one event; a signal named `time_ns` is traced as `time_ns_2`.

## Actions

| Action | Description |
|--------|-------------|
| `get_status` | Connection, Control Center version, model file, simulation state, signal counts, poll timing, last error |
| `list_signals` | Every signal the model holds and where it is traced; `pattern` filters |
| `read_signals` | Values of the named signals, read now |
| `list_variables` | The model's variables with type, access, allowed values and default; `pattern` filters |
| `read_variables` | Values of the named model variables, read now (up to 20 per call) |
| `write_variable` | Set one model variable and read it back; the value is converted to the variable's type |

```bash
zelos actions execute "Typhoon/list_signals" --params '{"pattern":"machine 1.*"}'
zelos actions execute "Typhoon/read_signals" --params '{"names":["Ia","machine 1.mechanical speed"]}'
zelos actions execute "Typhoon/list_variables" --params '{"pattern":"Vgrid.*"}'
zelos actions execute "Typhoon/read_variables" --params '{"names":["Vgrid.rms","Frequency"]}'
zelos actions execute "Typhoon/write_variable" --params '{"name":"Frequency","value":40}'
```

Model variables are the settings Control Center exposes by name: SCADA inputs, source and machine settings, analog and digital output settings. They are read on request and are not traced.

### Writing a variable

`write_variable` is the only way the extension changes anything, and it runs only when you call it.

- **Every writable variable.** Any variable `list_variables` shows with write access can be set.
- **Converted to the variable's type.** `value` is converted to the type Control Center lists for the variable. Give it as text, as you type it in the app, or as a JSON number, boolean or list, as a script or an AI assistant sends it; both are checked the same way:

  | Type | Value | Text | JSON |
  |------|-------|------|------|
  | `float` | a finite number | `"1.23"`, `"40"`, `"0x10"` | `1.23`, `40` |
  | `unsigned_int`, `int` | a whole number | `"1"` | `1` |
  | `boolean` | `true` / `false` (or `1` / `0`) | `"true"` | `true` |
  | `string` | the text as typed | `"Ia"` | |
  | `list` | a list | `"[[3, 0.1, 0]]"` | `[[3, 0.1, 0]]` |

- **Checked first.** A value of another type (`true` for a number, a number for a string), or a number outside the variable's allowed range or allowed values, is refused and nothing is sent. Control Center applies its own checks as well; its refusal is returned as it words it.
- **Read back.** The result carries the value written, the value read back afterwards, and `confirmed`: true when the two agree. Each write is recorded in `Typhoon/log`.
- **One attempt.** A write is never repeated. If Control Center does not answer in time, or the action itself times out at the caller, the write may still be applied: read the variable to confirm before writing again.
- **Not while busy.** While Control Center is not answering, as during a script's model load (`_model.state` is `busy`), a write is refused and nothing is sent.
- **Effect.** A write acts on the simulation as the same change made from HIL SCADA or a script would, on a stopped model as on a running one.

## How it behaves

- **Attach only.** The extension listens for the announcement Control Center makes on the local computer and connects to the port it names. It never launches Control Center, loads a model, or starts or stops a simulation.
- **Writes on request only.** Tracing only reads. The one write is the `write_variable` action.
- **Control Center closed.** The extension keeps running and waits. `_model.connected` is false; it attaches as soon as Control Center is open, and again after a restart.
- **No model loaded.** `_model.state` is `no_model` and nothing is polled. Tracing starts when a model is loaded.
- **Simulation stopped.** The signals of the loaded model are still read; `_model.state` is `stopped`.
- **Model changed.** When the simulation starts or stops, another model is loaded, or a signal can no longer be read, the signal list is read again. New signals are traced from then on.
- **Model loading.** While a script loads a model, Control Center is busy and requests wait. `_model.state` is `busy`; tracing resumes by itself when the load ends.
- **Sharing Control Center.** Control Center answers one request at a time, for HIL SCADA, your scripts and this extension alike. After each read the extension leaves Control Center alone for as long as the read took, so it uses at most half of that time. When requests are quick, signals are read at Poll Interval. When they are slow, signals are read less often: `_model.poll_rate` and `get_status` show the rate delivered. If a script of yours needs more of Control Center, raise Poll Interval.

## Development

```bash
just install      # deps + pre-commit hooks
just format       # ruff format + fix
just check        # ruff lint + format check
just test         # pytest, against a stand-in for Control Center and the demo model
just hil          # read-only against the Control Center running on this computer
just dev          # run app mode locally
just demo         # built-in demo model
just trace ...    # trace the running Control Center from the CLI
```

## CLI Usage

```bash
uv run main.py                                    # app mode (Zelos App config)
uv run main.py demo                               # built-in demo model
uv run main.py trace                              # the running Control Center
uv run main.py trace --include 'machine 1.*' -i 0.05
```

## Links

- [Zelos Documentation](https://docs.zeloscloud.io)
- [SDK Guide](https://docs.zeloscloud.io/sdk)
- [GitHub Issues](https://github.com/zeloscloud/zelos-extension-typhoon/issues)

## Support

- [Zelos Documentation](https://docs.zeloscloud.io)
- [GitHub Issues](https://github.com/zeloscloud/zelos-extension-typhoon/issues)
- help@zeloscloud.io

## License

MIT License - see [LICENSE](LICENSE) for details.

---

**Built with [Zelos](https://zeloscloud.io)**
