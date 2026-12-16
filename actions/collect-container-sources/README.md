# Collect Container Sources (composite)

Scans container images with [Syft](https://github.com/anchore/syft), copies
license-related files found in the images and downloads the sources of packages
whose license metadata matches a predefined pattern (see [Package selection](#package-selection)).

> [!NOTE]
> This action is a collection tool. It does not provide legal advice, does not
> determine license obligations and does not guarantee that the collected files
> are complete or accurate. Review the results before relying on them.

## Features

- Generates a Syft SBOM for every image (all layers)
- Copies license, copyright and notice files reported for packages in the images
- Downloads sources of selected packages, each file checked against the digest published by its origin:
  - Python packages: sdist from PyPI (SHA-256)
  - Ubuntu packages: source package from Launchpad (SHA-256)
  - Debian packages: source package from snapshot.debian.org (SHA-1)
- Packs the downloaded sources and copied license files into a single archive
  `Third_party_licenses_and_source.tar.gz` (`Third_party_source_code/`, `Third_party_licenses/`)
- Uploads the archive and CSV reports as a workflow artifact

## Usage

```yaml
name: Collect container sources

...

jobs:
  collect-container-sources:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      packages: read # Needed to pull private images from ghcr.io
    steps:
      - name: Log in to GitHub Container Registry
        uses: docker/login-action@<SHA> # vX.Y.Z
        with:
          registry: ghcr.io
          username: ${{ github.actor }}
          password: ${{ secrets.GITHUB_TOKEN }}

      - name: Collect container sources
        id: collect
        uses: open-edge-platform/geti-ci/actions/collect-container-sources@<SHA> # collect-container-sources/v0.1.0
        with:
          images: |
            ghcr.io/example/app-cpu:1.0.0
            ghcr.io/example/app-gpu:1.0.0
          fail-on-download-error: "false"
```

## Inputs

| Name                     | Type   | Description                                                                                       | Default Value                      | Required |
| ------------------------ | ------ | ------------------------------------------------------------------------------------------------- | ---------------------------------- | -------- |
| `images`                 | String | Multiline list of complete container image references                                             | —                                  | Yes      |
| `fail-on-download-error` | String | Fail the action if a selected package source cannot be downloaded                                 | `true`                             | No       |
| `artifact-name`          | String | Upload artifact name. Must be unique per matrix leg when used inside a `strategy.matrix`          | `collect-container-sources-results` | No       |
| `syft-version`           | String | Syft version                                                                                      | Updated by Renovate                | No       |

## Outputs

| Name                  | Type   | Description                                                                      |
| --------------------- | ------ | -------------------------------------------------------------------------------- |
| `archive_path`        | String | Path to the archive with `Third_party_source_code/` and `Third_party_licenses/` |
| `licenses_path`       | String | Directory with license files copied from the images                             |
| `licenses_index_path` | String | Path to the license files index CSV                                              |
| `report_path`         | String | Path to the source collection CSV report                                         |

Results are written to `collect-container-sources-results/` in the workspace.
The uploaded artifact (under `artifact-name`) contains `archive/Third_party_licenses_and_source.tar.gz`,
`reports/source_collection_report.csv` and `reports/licenses_index.csv`.

## Package selection

A package is selected for source download when any license string reported by
Syft contains one of the following identifiers or names (case-insensitive text match):
`GPL`, `LGPL`, `AGPL`, `MPL`, `EPL`, `CDDL`, `EUPL`, `OSL`, or their full license names.

The selection is a text match only. It does not interpret license expressions,
exceptions or how a package is used.

## Reports

- `source_collection_report.csv`: one row per selected source package with download status, method and failure reason
- `licenses_index.csv`: one row per package found in the images with the copied license files (`copied`/`missing`)

Values in the reports come from the scanned images and are prefixed with `'`
when they could be interpreted as spreadsheet formulas.

## Requirements

- Linux runner (x86_64 or arm64) with Docker, `python3` (3.8+) and `curl`
- Enough disk space for the images, the downloaded sources and the archive.
  On GitHub-hosted runners, free up space with
  [cleanup-runner](../cleanup-runner/README.md) (`type: initial`) before this action:

  ```yaml
  - name: Free up disk space
    uses: open-edge-platform/geti-ci/actions/cleanup-runner@<SHA> # cleanup-runner/v0.1.0
    with:
      type: initial
  ```

  `initial` removes preinstalled toolchains (including `/opt/hostedtoolcache`),
  so run it before any `setup-*` actions. Avoid `pre-build`/`all` after images
  have been pulled, as they prune Docker images.
- For private images, log in to the registry before this action

## Limitations

- Results depend on the license metadata reported by Syft, which can be missing or inaccurate
- Packages from deleted layers are listed in the SBOM, but their license files
  are not present in the final filesystem and are reported as `missing`
- Sources are downloaded only for Python, Ubuntu and Debian packages; other
  package types are reported as `unsupported`
- A downloaded source archive is the one published for the package name and
  version; the action does not check that it matches the binaries in the image
