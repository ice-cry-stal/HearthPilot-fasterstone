[简体中文](README.md) | **English**

# HearthPilot Read-Only Advisor

The overlay supports Hearthstone 37.2.2 Standard. It follows `GameState` and `PowerTaskList` in the official `Power.log` and tracks menu and match state through `LoadingScreen.log`, `Decks.log`, and `GameNetLogger.log`. It displays turn plans, mulligan and Discover recommendations, lethal alerts, win-rate estimates, and inferred opponent decks. **Input execution, mouse clicking, and automated play are omitted.**

## Run the Overlay

Use Python 3.10 or later with Tkinter and the .NET 10 SDK. Place the verified `hearthpilot-r12a-eotv3-mild-18k.pt` checkpoint in `checkpoints/`, then run these commands from the repository root. See the [project setup guide](../README.en.md) for prerequisites and checkpoints.

~~~sh
python -m pip install -r requirements.txt
dotnet build exp/Experiment.csproj -c Release
python client/overlay.py
~~~

The overlay uses `config.example.json` by default. Copy it to `config.json` in the same directory to change deck profiles or backend settings. The client sets up `log.config` for official logs. Restart Hearthstone manually if it was already running when the log settings changed. Use the overlay to choose a `Logs` directory or open an existing `.log` file for offline replay.

- `F8` shows or hides the overlay.
- `F9` toggles mouse click-through. Turn it off to drag the title bar, switch profiles, or use the Advice (`建议`) and Win Rate (`胜率`) buttons.

On macOS, install `pyobjc-framework-Cocoa` and `pyobjc-framework-Quartz` to enable native window styling, click-through, and global hotkeys.

## JSON Decision Protocol

The client communicates with `autostone_advisor_bridge.py` over standard input and standard output, one UTF-8 JSON object per line. The backend first sends a message with `status` set to `ready`, then returns one response per request. Each request includes a `type` and game state reconstructed from the logs.

| `type` | Purpose |
| --- | --- |
| `advise` | Recommend an action and the rest of the turn sequence |
| `choose` | Recommend a Discover or Choose One option |
| `mulligan` | Recommend which opening cards to keep |
| `winrate` | Estimate the win probability of the current position |
