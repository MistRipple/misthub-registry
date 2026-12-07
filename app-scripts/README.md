# Audited Helper Scripts (`app-scripts/`)

For common macOS app operations (LaunchAgent restart, FinderSync extension registration, default image/video handler), **do NOT upload shell scripts** — declare them safely in `apps/<id>.json` under `"capabilities"`.

Only submit a script under `app-scripts/<app-id>/<action>.sh` when your app genuinely needs a custom maintenance helper that declarative capabilities cannot express.

## Mandatory Security Audit Rules
1. Scripts MUST be plain UTF-8 POSIX `/bin/sh` text (<= 32 KB), with zero obfuscation, base64 payloads, or remote `curl | sh` execution.
2. Scripts are **never executed automatically** during install or update — they only appear inside the app's `•••` menu when explicitly triggered by the user.
3. Every PR touching `app-scripts/` triggers a **Special Security Review Gate** requiring line-by-line manual approval by the MistHub registry maintainer.
4. Once merged, `build_registry.py` locks the exact **SHA-256** into `registry.json`. MistHub verifies the SHA-256 and displays a **risk warning + full script source preview** before the user can confirm execution.
