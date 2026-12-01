# remoteX6100ctl

Linux browser control for the **Xiegu X6100**, adapted from [remoteG90ctl](https://github.com/SP2EMW/remoteG90ctl). The `feat/x6100-receive` branch adds an experimental receive-only profile for stock X6100 firmware. The default branch contains the original G90 software.

The X6100 profile reads and sets the active frequency and mode (including U-D and L-D), supports HF and 6 m tuning, and reads the radio's raw signal level. It can use the existing browser receive-audio pipeline with the radio's USB capture device. The profile, CAT round trips, and command refusals have been tested using a simulator. Serial and USB audio behavior on a physical X6100 still need bench validation.

The profile disables transmitter keying, transmit audio, tuner controls, RF power and split settings. The G90 setup wizard and release installer are for the upstream G90 deployment. X6100 setup is manual. Hardware connection details and supported CI-V commands are in [the X6100 guide](docs/x6100.md).

## Try the simulator

Use Linux, Python 3.12 or later, and [uv](https://docs.astral.sh/uv/). Run these commands from the checkout.

```sh
git switch feat/x6100-receive
uv sync --locked
state=$(mktemp -d)
mkdir "$state/guard" "$state/server"
sed "s|@STATE@|$state|g" config/x6100.example.toml > "$state/config.toml"
printf 'Config: %s/config.toml\n' "$state"
uv run remoteg90ctl-guard --config "$state/config.toml"
```

In another terminal in the same checkout, set `state` to the directory printed by the first terminal and start the server with the same configuration.

```sh
uv run remoteg90ctl-server --config "$state/config.toml"
```

Open `http://127.0.0.1:8078` on the server computer and create the administrator account. The header should show **remoteX6100ctl** and **Receive only**. Enter **50.125** in the MHz field and select **CW** to try 6 m tuning. Stop each process with Ctrl+C when finished.

For a CLI check from a third terminal, use the same directory.

```sh
uv run remoteg90ctl --socket "$state/server.sock" freq
uv run remoteg90ctl --socket "$state/server.sock" mode
```

## Test and contribute

```sh
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy src
cd web
npm ci
npm run build
npm test
```

Tests are offline with no radio connected. Keep the generated browser JavaScript with changes to its TypeScript source. See [CONTRIBUTING.md](CONTRIBUTING.md) and the [fork decision record](docs/x6100.md). See the [original G90 README](https://github.com/SP2EMW/remoteG90ctl/blob/main/README.md) for the upstream project. This fork is distributed under the [GPL-3.0-or-later licence](LICENSE).
