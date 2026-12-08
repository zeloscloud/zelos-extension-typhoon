# CLAUDE.md

## Commands

```bash
just install      # deps + pre-commit hooks
just format       # ruff format + ruff check --fix
just check        # ruff check + ruff format --check
just test         # pytest against the in-process stand-in Control Center and the demo model
just hil          # the Control Center running on this computer, read-only (sets ZELOS_TYPHOON_HIL=1)
just dev          # app mode, reads the Zelos App config
just demo         # built-in demo model
just trace *ARGS  # the running Control Center from the CLI
just package      # zelos extensions package .
```

## Key Files

| Path | Role |
|------|------|
| `main.py` | Click entry point; re-exports `ACTION_PREFIX` |
| `zelos_extension_typhoon/__init__.py` | `ACTION_PREFIX = "Typhoon"` - must match `name` in `extension.toml` |
| `zelos_extension_typhoon/model.py` | `State`, `Signal`, trace names, collisions, `NameFilter`, `layout` |
| `zelos_extension_typhoon/link.py` | `Link` protocol, announcement `probe`, `ThccLink` (the Typhoon HIL API stub behind a read allow-list), error classes |
| `zelos_extension_typhoon/client.py` | `TyphoonClient` (attach, discovery, jobs, re-attach, rotation, `submit`) and `TyphoonRunner` (loop, signals) |
| `zelos_extension_typhoon/actions.py` | Free-function action surface + `register_actions()`; read actions and the one write, `write_variable` |
| `zelos_extension_typhoon/demo.py` | `DemoModel` (inverter driving an induction machine) and `DemoLink`; no sockets |
| `zelos_extension_typhoon/cli/app.py` | Config resolution, `serve()` |
| `tests/conftest.py` | `FakeControlCenter` (thread, real ZeroMQ PUB + REP), `Rows`, `running` |
| `tests/test_model.py` | Trace names (real Control Center names), collisions, filters |
| `tests/test_client.py` | Stand-in through the real link and stub: tracing, call budget, model changes, pacing, busy, loss and return, shutdown; one demo run |
| `tests/test_hil.py` | Real Control Center, `ZELOS_TYPHOON_HIL=1` only |

## Architecture

### Rules that do not bend

- **Attach only.** Never start Control Center, load a model, start or stop a simulation.
- **Jobs only read.** `ThccLink.call` refuses any method outside `READ_METHODS` before it is sent. A new method goes on that list only if it reads.
- **One write, on request.** `ThccLink.write_variable` sends `WRITE_METHOD` (`model_write`) and is called only by the `write_variable` action: never by a job, never twice for one request. Nothing else that changes the simulation is reachable.
- Localhost only; no host setting.

### Startup

- `cli/app.serve()`: config -> client -> `set_client` -> `register_actions` -> source + log handler -> `zelos_sdk.init(name=ACTION_PREFIX)` -> `client.start` -> `runner.run()`. Registration precedes `init()`.
- Control Center closed at start is not an error: the client listens until it appears. Only an invalid config exits 1.

### Typhoon HIL API

- The client is the vendor's `typhoon-hil-api` package (LGPL-3.0-only, used unmodified as a dependency; it brings numpy, pandas, pyarrow and pyzmq at exact pins, and supports Python below 3.14).
- Discovery is our own `probe`: a SUB socket on ports 50000-50100, header `typhoon-service-registry`, message `{"result": [header, version, {api: {"server_rep_port": N}}]}` about once a second. `hil_api` is the port used; the second element is the Control Center version.
- RPC goes through `typhoon.api.hil.stub.ClientAPIStub((host, port))` with `raise_exceptions = True` and `connect_to_api_server()`. Never `stub.connect()`, `stub.reconnect()`, `stub._ping()`, `clstub()` or the module-level `typhoon.api.hil.<function>()` wrappers: they ping first and START Control Center when none answers.
- Calls are `getattr(stub, method)(**params)`, keyword arguments only (the stub drops positional ones).
- The stub sets no socket timeouts. `ThccLink.open` sets RCVTIMEO, SNDTIMEO and LINGER on `stub._req_socket`; `close` runs `stub._context.destroy(linger=0)`. Those two private attributes are the only ones touched. After a timeout the stub is dropped (a REQ socket cannot be reused) and rebuilt on the next attach.
- An open stub must be closed before it is garbage collected: its ZeroMQ context can block in its finalizer otherwise.
- Importing `typhoon.api.hil.stub` writes `<user config dir>/typhoon-api/<version>/settings.conf`. The import is inside `ThccLink.open`, so demo mode and `--help` never run it; `tests/conftest.py` points `XDG_CONFIG_HOME` and `APPDATA` at a temp dir before any import.

### Reply semantics (measured, Control Center 2026.4)

- Every reply is JSON-RPC 2.0: `result`, optional `warnings` (HTML such as `<font color=red>[ERROR] ...</font>`), optional `error`. With `raise_exceptions` the stub raises bare `Exception` for `error` (and for a warning beside a `False` result), and sends other warnings through `warnings.warn`; `ThccLink.call` records them and strips the tags. `warnings.catch_warnings` swaps process-wide state from the worker thread: a warning raised on another thread during a call can land in that record. The text is only used when a batch read comes back empty.
- No model loaded: `is_simulation_running`, `get_model_file_path`, `get_sim_time`, `get_sim_step`, `get_hw_info` return `None`, the signal lists `[]`, each with a warning and no `error`. That is `State.NO_MODEL`, not a failure, and is never logged per poll.
- Model loaded and stopped: `is_simulation_running` False, lists present, reads answer, `get_sim_time` 0.0.
- One unknown name in a batch read: the whole batch is `None` with `Unable to find '<name>' signal. Command ignored!`. Analog and digital are separate namespaces for reads. `ThccLink.read` raises `ReadRefused` with that text.
- Signal lists are grouped per device: `[[device 0 names], ...]`.
- `get_hw_info` -> `['HIL101', 0, 'Pro 1', '2026-10-29']`; `get_sim_step` -> seconds.
- A model being unloaded can answer a read with an `error` (`[ERROR] Unable to read requested address`) just before the state reads `no_model`.
- A script's `load_model` blocks every other client: requests time out while the announcement continues. A load from HIL SCADA does not block; the state reads `no_model` until it ends.
- `get_model_variables` -> `{name: {att_value_type, att_access_rights, att_hil_device, [att_allowed_value_range], [att_allowed_values], [att_default_value], [att_streaming_signal]}}`: one typed list that covers SCADA inputs, sources, machines and output settings (381 entries on a small drive example). `model_read(model_variable=)` returns the value and answers an unknown name with an `error` (`Model variable '<name>' cannot be found in loaded Model.`). One call per name, no batch.
- `model_write(model_variable=, new_value=)` returns `None` on success and answers a refusal with an `error`: unknown name, `is read only and cannot be changed!`, `must be in the range: [lo, hi]`, `Only supported Model variable values are: [...]`, `must be a boolean value!` (an int for a boolean). It ACCEPTS NaN for a ranged float (and stores it), `True` for a float (stores 1.0) and `1.0` for an unsigned int (stores the float), and a list sent to a float is refused yet stored: `model.new_value` converts the value to the variable's own type before anything is sent (float, unsigned_int/int, boolean, string as typed, list as JSON; any other type is refused). The `value` field (`actions.ValueField`, schema type `string` so the app form is a text box) also passes a caller's JSON number, boolean or list; `new_value` reads those as the text a user would type (a whole float as its integer, since 40 may arrive as 40.0), so one parser and one set of checks covers both. A non-string for a string variable is refused. Strings (`output.*.signal`) must name an existing signal of the output's kind; lists (`Vgrid.harmonics`) must be `[[n, rms, phase], ...]`; Control Center refuses others with its own text. Same replies on a stopped model. With no model every variable call answers an `error` (`... because Model is not loaded!`).
- `get_sp_monitors_values` returns `None` on Virtual HIL; `get_scada_output_value` is deprecated by the vendor in favour of probes.

### Call economy

Control Center serializes API calls across clients, and how long a call takes varies widely with how the simulation is driven. Every call made here can delay the user's own script.

- Poll (`poll_interval`): at most two calls, `read_analog_signals` and `read_digital_signals`, each skipped when it has no names. Polled while a model is loaded, stopped or running.
- Health (1 s): `is_simulation_running`, plus `get_sim_time` while a model is loaded, plus `get_model_file_path` while it is stopped. One call with no model.
- Discovery (`get_model_file_path`, `get_hw_info`, `get_sim_step`, both signal lists): on attach, when the state changes, when simulation time goes backwards, when a stopped model's path changes, and after a refused read. Not seen: a model rebuilt under the same path that only adds signals, swapped in without the state or time changing.
- A late job restarts from now, no burst. A refused read holds the poll back one health period.
- Pacing: after a job that took T, no job starts for `IDLE_RATIO` x T, so the jobs use at most half of Control Center's API time. T includes the wait behind other clients' calls, so contention slows the jobs further. With quick calls the configured rate is delivered. `_measure_rate` reports the delivered rate, taken over at least `RATE_POLLS` poll intervals, and logs once when it falls under half the configured rate, once when it is back.
- Model variables are never polled: one call each. `read_variables` takes at most `MAX_VARIABLES` names.

### Client

- One worker thread (`ThreadPoolExecutor(max_workers=1)`) makes every link call: jobs via `_call`, actions via `submit`. The link's sockets belong to it. `Link.abort` is the one method called from another thread.
- A refused read, or an `error` reply to a read, is judged at the next state read: with no model it is the state change and is dropped; with a model it counts as an error carrying Control Center's text.
- `_described` stays false until a description succeeds, so one that fails is tried again at the next state read.
- Simulation time is not essential: refused `SIM_TIME_REFUSALS` state reads in a row with a model loaded, it is no longer asked for until the next attach or model load, and the model is traced without it. Fewer refusals are the unload case above.
- `signals` is a list and `_traced` a set of `Signal`: an analog and a digital signal can share a Control Center name, and both are traced (`name`, `name_2`). `read_signals` by that name reads the analog one.
- A detach forgets the model (`_forget`); the declared events stay.
- Trace names: split on the last `.`; names that collide after sanitising, or differ only in case (a trace matches names without it), get `_2`, `_3` in list order; events that differ only in case share the first spelling. An event named like `log` is renamed `log_2`; `_model` cannot collide (the sanitiser strips a leading underscore).
- Fields added to, removed from or retyped in a declared event rotate the source (a schema is fixed per `TraceSource` instance); new events are declared in place. With no model the declared events stay, so the same model loaded again continues its segment.
- Rows: every row carries every field of its event, analog as Float64 and digital as Int32, one mid-request host stamp per poll (`log_at`).
- `RpcTimeout` or a ZeroMQ error is `Disconnected`: health reports it, the probe listens again every `retry_interval`, the stub is rebuilt on the port the next announcement names.
- A timeout is not counted as an error: Control Center was closed, or is loading a model. The next attach tells which: no announcement is `disconnected`; an announcement and no answer is `State.BUSY` (`connected` false), retried every `retry_interval`. Each retry leaves one abandoned state read queued at Control Center. A timeout followed by a clean attach is neither: it counts as an error and is warned (`_timeout`).

### Actions

- Free functions, bound via `set_client`. Failure convention: raise. `get_status`, `list_signals`, `read_signals`, `list_variables`, `read_variables` read; `write_variable` writes. An unknown signal or variable name raises `model.unknown`, which names the closest known names.
- `auto_config` is the config form's hook (`ui:options.autoconfig`), standalone and hidden: with the extension stopped it attaches its own `ThccLink`, reads the state, model path and signal lists, and closes; running, it answers from `status()` with no request. It returns an empty `config`: there is nothing to fill in.
- `submit` waits `action_wait` (three call timeouts). `timeout` is capped at `MAX_TIMEOUT` so that wait ends inside the agent's 30 s action deadline: past the deadline the caller is told of a timeout while the request could still go out. `read_variables` stops reading when that wait has run out. An exception the request itself raises, a `TimeoutError` included, reaches the caller as it is.
- `write_variable`, all on the worker: `get_model_variables` (fresh attributes) -> `model.new_value` (refuses locally, nothing sent) -> `model_write` -> `model_read`. The write is sent only while one call timeout of the caller's wait is left, so its answer reaches the caller. No answer to the write is `MaybeApplied`; a wait that ran out while still queued is `NotSent`. A failed read-back is reported with the write applied; the result's `confirmed` is true only when the read-back agrees. A `False` result from `model_write` is a refusal. A reply the stub cannot read is `Disconnected`, so `MaybeApplied` for a write, never a refusal. `submit` refuses while not attached or `busy`.

### Shutdown

- Signals via `loop.add_signal_handler`, else `signal.signal` on Windows (the agent stops a Windows extension with Ctrl+C); both only set the stop event.
- `abort` ends an announcement wait at once. A stub call in flight cannot be interrupted: the detach waits `SHUTDOWN_TIMEOUT` (3 s); if that runs out the stub stays open, `runner.wedged` is set, and `serve` flushes the trace for 0.3 s and `os._exit`s.

## Code Style

- ruff, line length 100, google docstrings
- `contextlib.suppress(Exception)` over bare `try/except: pass`
- comments state the constraint, not the code
