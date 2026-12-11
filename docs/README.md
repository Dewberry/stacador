# stacador (cdor)

[![CI](https://github.com/Dewberry/stacador/actions/workflows/on-main-push.yaml/badge.svg?branch=main)](https://github.com/Dewberry/stacador/actions/workflows/on-main-push.yaml)
[![GitHub release](https://img.shields.io/github/v/release/Dewberry/stacador?display_name=tag)](https://github.com/Dewberry/stacador/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/Dewberry/stacador/blob/main/LICENSE)

**stacador** builds metadata catalogs for flood simulation data and promotes them through tiers such as "dev", "test", and "prod".

Project team members produce configuration files. Domain experts and system administrators work on different aspects of the configuration. Storage may be local or cloud bucket.

> [!WARNING]
> `stacador` (`cdor`) is pre-alpha and the API is subject to breaking changes.

[Documentation Site](https://dewberry.github.io/stacador/)

### Install

Linux and Python 3.13+ are required. `uv` is recommended for installation:

```shell
# Vanilla, tag v0.1.1
uv tool install --upgrade "git+https://github.com/Dewberry/stacador.git@v0.1.1"
# With hecstac
uv tool install --upgrade "stacador[hecstac] @ git+https://github.com/Dewberry/stacador.git@v0.1.1"
# See help menu and run tests
cdor --help
cdor test
```

Open `tests/stacador_tests.qgs` in QGIS to review the test input datasets.

### Guide

[Diagrams](diagrams/diagrams.md)

[Quickstart](quickstart.md)

[CLI](cli.md)

[Configuration](configuration.md)

[FAQ](faq.md)

[Contributing](CONTRIBUTING.md)

[API Examples](api-example.md)

### Legal

[MIT license](https://github.com/Dewberry/stacador/blob/main/LICENSE). Copyright (c) 2026 Dewberry Engineers Inc.

### Acknowledgements

Design and architecture from technical discussions and prototyping iterations among Max Kipp (Dewberry), Seth Lawler (Dewberry), and Garth Egbert (Stantec).
