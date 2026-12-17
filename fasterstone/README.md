# SoloStone

This tree is the offline simulator subset of [KeyStarr/SoloStone](https://github.com/KeyStarr/SoloStone), based on revision `840a01a`. HearthPilot extends card and rule behavior, JSON snapshot restoration, and engine proofs for Hearthstone 37.2.2.

The Patch 37.2.2 hotfix **Build 260747** (2026-12-16) raised Arcane Seal (`BE_EVENT_106`) from 4 to 5 Mana. The simulator now handles null `CapturedCard` values safely and includes Old God damage in the lethal search upper bound. Thread-local hooks let simulations intercept random draws and random number generation. Simulations can also set deck order and apply observed actions.

- `engine/SabberStoneCore/` implements game state, rules, legal actions, and card effects.
- `sim/HsSim/` hosts deterministic game setup, simulation, and canonical state.
- `facts/` and `data/` contain card facts, pool data, and offline rules.
- `research/modern-mechanics/` describes and exercises mechanics carried by the engine extension.
- `tests/engine-proof/` verifies engine behavior using offline fixtures and pinned resources.
- `plugin/` contains the shared offline deck, search, and NPC logic compiled into the experiment and proof projects.

From this directory, run `dotnet run --project tests/engine-proof/EngineProof.csproj -c Release` with the SDK pinned in `global.json`. See the [HearthPilot README](../README.en.md) for experiment commands.

The engine is based on SabberStone and uses HearthDb-derived components. License texts and upstream attribution appear in [LICENSE](LICENSE), [NOTICE](NOTICE), and [LICENSES](LICENSES/).
