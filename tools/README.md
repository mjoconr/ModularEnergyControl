# Tools

- `manual/`: operational utilities that are run manually against live hardware.
- `legacy/`: development probes and one-off diagnostics retained for reference.

Current contents:
- `manual/turnoff.py`: emergency GoodWe register 256 reset helper.
- `manual/alphaess_probe.py`: manual AlphaESS OpenAPI probe for listing sites and fetching the latest site power payload.
- `manual/manage_systemd.py`: install, render, or remove systemd units using the current repo path, selected service user/group, and `.env` path.
- `legacy/goodwe_probe.py`: legacy GoodWe Modbus probing script from early development.

Examples:
- Render unit files for the current checkout:
  `python tools/manual/manage_systemd.py render`
- Install units into `/etc/systemd/system` for the current checkout and current user:
  `sudo python tools/manual/manage_systemd.py install`
- Install units for a different service user and start them:
  `sudo python tools/manual/manage_systemd.py --service-user pi --service-group pi install --start`
- Remove installed units cleanly:
  `sudo python tools/manual/manage_systemd.py remove`
