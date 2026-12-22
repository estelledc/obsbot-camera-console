# Contributing

Contributions are welcome — especially testing and adding support for additional OBSBOT models (Tiny 2, Tiny 2 Lite, Tiny 4K, Meet 2) and Linux (`v4l2`) capture support.

## Design Principles

1. **Zero Python third-party dependencies**: Keep `obsbot_console/` strictly Python 3.9+ stdlib only.
2. **No external CDNs**: Keep `index.html` self-contained so the console works offline on LAN/loopback.
3. **Safe hardware probing**: Only send verified UVC / Extension Unit frames; unknown XU queries can hang camera firmware.
4. **Tests first**: Run `python3 -m unittest discover -s tests -v` before opening a PR.

## Local Development

```bash
python3 -m compileall -q obsbot_console server.py obsbotctl.py tests
python3 -m unittest discover -s tests -v
./obsbotctl.py --pretty commands
```
