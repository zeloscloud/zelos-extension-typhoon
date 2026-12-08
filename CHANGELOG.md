# Changelog

All notable changes to Zelos Typhoon Extension will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.2]

### Fixed
- Signal names that differ only in case (`Vabc` and `VABC` in one component) are both traced, the second as `<name>_2`; components spelled `Bus` and `BUS` share one event
- A signal named `time_ns` is traced as `time_ns_2`: every row carries its own `time_ns`
- A model whose events the trace refuses no longer stops the models loaded after it
- The model summary is logged once per change

## [0.1.1]

### Added
- Attach to the Typhoon HIL Control Center running on this computer; it is found by its announcement and never started
- Every analog and digital signal of the loaded model traced by name, analog as floats and digital as integers
- Trace names from the Control Center name: the last `.` splits event and field
- Re-discovery when the model is loaded, changed or unloaded; waits while Control Center is closed and attaches when it returns
- Reads paced to Control Center's answer time, so HIL SCADA and scripts keep their share
- `_model` health event: connection, state (`running`, `stopped`, `no_model`, `busy`, `disconnected`), model file, counters, poll rate, simulation time, last error
- Signal actions: `get_status`, `list_signals`, `read_signals`
- Model variable actions: `list_variables`, `read_variables`, and `write_variable`, which takes the value as text or as a JSON number, boolean or list, converts it to the variable's type, checks it against the allowed range and values, and reads it back
- Auto-configure: reports the Control Center and model found on this computer, with the extension stopped or running
- An unknown signal or variable name is answered with the closest names the model holds
- Include/exclude name globs, `trace` CLI, demo model
- Bounded shutdown
