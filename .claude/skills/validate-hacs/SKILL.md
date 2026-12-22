---
name: validate-hacs
description: Validate the HACS integration for compliance
---

# Validate HACS

The HACS and hassfest checks run in CI (`gh run list --workflow ci.yml`). Locally, check:

1. `manifest.json`: domain, name, version (equal to `pyproject.toml`), codeowners `["@bvweerd"]`, iot_class.
2. `hacs.json`: name, minimum Home Assistant version, zip filename.
3. `strings.json` and the translations have the same keys.

Report issues with suggested fixes.
