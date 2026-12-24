# Gemini import snapshot

This branch is a deliberately reduced, read-only analysis snapshot of PlantStation.

- Source baseline: `main` at `17e95ef106492a6d38790ba1e86986def6052385` (24 December 2026).
- Intended use: import this branch into Gemini to understand and review the codebase.
- This branch is not a deployable release and is not the production branch.

## Import this branch into Gemini

On a desktop browser open https://gemini.google.com/ and choose:

`+` → `More uploads` → `Import code`

Paste this branch URL:

https://github.com/ezicvtumane/plant-stress-ndvi/tree/gemini-import

Then import it into the chat. Google currently documents a maximum of 5,000 files and 100 MB per imported repository or branch. The selected snapshot is static in that chat; later GitHub commits do not sync automatically.

## Included

- The active FastAPI application: `web_station.py`.
- Business logic and experiment management: `core/`.
- Hardware abstraction and wiring documentation: `hardware/`.
- Acquisition and analysis modules: `src/`.
- Dashboard templates, CSS and JavaScript: `templates/`, `static/`.
- Source tests and lightweight test fixtures: `tests/`.
- Engineering and analysis scripts except manual hardware actuation utilities: `scripts/`.
- Project protocols, scientific reports and engineering handoff documents: selected Markdown files in `docs/`.

## Excluded deliberately

- `data/`: raw measurements, CSV ledgers, thermal and optical image datasets, experiment archives.
- `media/`: photographs and videos.
- `docs/images/`, calibration photographs, rendered PDFs and other large visual artifacts.
- `scripts/tests/`: scripts that directly exercise or switch GPIO, relays, LEDs and other hardware.
- `api/routes/`: archived router prototypes; the active HTTP handlers are in `web_station.py`.
- CI workflow: the full workflow expects original data and image archives which are intentionally absent here.

The omission of experimental datasets means some integration tests and the full CI workflow are not expected to pass in this reduced branch. Use the original `main` branch for execution, testing against the complete dataset, data analysis and deployment.

## Architecture notes for code review

1. `web_station.py` is the active FastAPI application and owns the active HTTP endpoints.
2. `core/config.py` is the active station configuration. Do not confuse it with `src/config.py`, which belongs to the separate CLI acquisition pipeline.
3. `hardware/hal.py` contains the separate experimental pump relay abstraction. The pump is manual demonstration hardware, not an automatic sensor-driven irrigation controller.
4. The pump's 5-second activation is implemented, but physical GPIO chip/line mapping remains unset until checked on the target Orange Pi 4 Pro. Do not invent a `gpiochip` or line offset.
5. Experimental conclusions and limitations are documented in `docs/wave2/`, `docs/spectral-validation/`, `docs/STATISTICAL_ANALYSIS_SERIES1.md` and `SYSTEM_RULES.md`.

## Source of truth

The original project and complete archive remain here:

https://github.com/ezicvtumane/plant-stress-ndvi/tree/main
