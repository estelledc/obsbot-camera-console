# Security Policy

## Local-Only Design

- `obsbot-camera-console` binds to `127.0.0.1` by default and does not expose the camera to external networks unless explicitly configured via `OBSBOT_LISTEN_HOST`.
- The web UI makes **zero** outbound network requests and loads no third-party scripts or CDNs.
- Local config files (`config.local.json`) are saved with `0600` permissions and excluded from git via `.gitignore`.
- Captured snapshots (`captures/`) and recordings (`recordings/`) are local-only and excluded from git.

## Reporting a Vulnerability

Please open a private security advisory on GitHub or contact the maintainer directly rather than posting exploits publicly.
