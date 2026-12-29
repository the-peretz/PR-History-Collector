# Project attribution review

The owner confirmed permission to publish the adapted source and tests under the
[Apache License 2.0](../../LICENSE) and confirmed that required notices are included.
This confirmation covers the source repository based on revision `8873c1c`.
Review new contributions and separately distributed artifacts for their own obligations.

The baseline review covered the 18 collector modules and 16 existing test and
fixture files listed in tasks 2 through 8 of the
[collector plan](../superpowers/plans/2026-12-27-collector-baseline.md).
Their headers and contents showed no copyright, license or attribution notices
to reproduce. This review excluded upstream repository-level documents.
Third-party dependencies retain their own licenses. See the
[runtime license inventory](runtime-licenses.md) for the current lockfile.

## Version 0.1.0 distribution review

The review covers the first public release, including changes through `5c6a45d` and the release documentation and packaging checks. The project LICENSE matches the [Apache 2.0 text](https://www.apache.org/licenses/LICENSE-2.0.txt). The repository records one contributor identity. Review of the history, tracked files and original project notice locations identified no additional third-party notice to carry forward. This assessment relies on the project owner's authorization. Repository records alone cannot establish ownership.

| Distribution | Contents and attribution |
| --- | --- |
| Project ZIP and GitHub source archives | Tracked project files including LICENSE, workflows, templates, tests, documentation, lockfiles and demo media. The portal captures use synthetic data. The video and GIF contain rendered graphics with no audio. |
| Python source distribution | Python modules, portal HTML, CSS and JavaScript, README, packaging metadata and LICENSE. |
| Python wheel | Python modules, portal resources and distribution metadata including the Apache-2.0 expression and the full license under `.dist-info/licenses/`. |

All 81 runtime package names and versions match the [license inventory](runtime-licenses.md). The Python packages declare dependencies for separate installation. The release ships no dependency wheels, vendored libraries, container images, fonts, video production tools or Terraform provider binaries. The infrastructure templates and workflows reference external components that users fetch separately. Review their licenses and notices before redistributing an assembled installation or image.

## Version 0.1.1 distribution review

The runtime lockfile retains the same package versions. The new offline datasets are synthetic. The site uses the project's own graphics, portal demo and system fonts. Python distributions retain the license and application resources. The container adds the official Python slim base and its OS packages, the installed runtime dependencies and the application. The image copies the installed environment with package notices, includes the application license at `/app/LICENSE` and retains the base image's copyright files under `/usr/share/doc`. Those components retain their own terms. See the [runtime inventory](runtime-licenses.md), the [Python image sources](https://github.com/docker-library/python) and the [distribution guide](../distribution.md).

## Version 0.1.2 distribution review

The runtime Python dependency versions are unchanged. Linux containers now use the [official Python Alpine image](https://github.com/docker-library/python) and Alpine 3.25 packages, including musl and BusyBox. The builder and runtime share the same patched base. Package licenses and corresponding source references are available through the [Alpine package index](https://pkgs.alpinelinux.org/packages?branch=v3.25) and [Alpine build recipes](https://gitlab.alpinelinux.org/alpine/aports/-/tree/3.25-stable). Consult the per-platform SPDX inventories for the distributed versions. The application license remains at `/app/LICENSE` and wheel notices remain in the installed environment.
