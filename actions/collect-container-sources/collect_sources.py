#!/usr/bin/env python3
"""Collect license files and package sources from container images."""

import argparse
import csv
import hashlib
import http.client
import json
import os
import posixpath
import re
import shutil
import subprocess  # nosec B404
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlencode, urlparse
from urllib.request import Request, urlopen

# Text match on SBOM license metadata; selects packages for source download, nothing more.
SOURCE_LICENSE_PATTERN = re.compile(
    r"\b(?:AGPL|LGPL|GPL|EPL|MPL|CDDL|EUPL|OSL)(?:\b|v?\d)"
    r"|General Public License|Mozilla Public License|Eclipse Public License"
    r"|Common Development and Distribution License"
    r"|European Union Public Licen[cs]e|Open Software License",
    re.IGNORECASE,
)
LICENSE_FILE_PATTERN = re.compile(
    r"^(LICEN[CS]E|COPYING|COPYRIGHT|NOTICE|AUTHORS|METADATA$|PKG-INFO$)", re.IGNORECASE
)
MAX_LICENSE_FILE_SIZE = 5 * 1024 * 1024
USER_AGENT = "collect-container-sources"
HTTP_TIMEOUT = 120


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--syft", default="syft")
    parser.add_argument("--images", required=True)
    parser.add_argument("--output-directory", required=True, type=Path)
    parser.add_argument("--fail-on-download-error", choices=("true", "false"), default="true")
    return parser.parse_args()


def package_licenses(package):
    values = set()
    for entry in package.get("licenses") or []:
        if isinstance(entry, str):
            values.add(entry)
        elif isinstance(entry, dict):
            value = entry.get("value") or entry.get("spdxExpression")
            if value:
                values.add(value)
    return sorted(values)


def source_identity(package, distro):
    """Return (type, distro, name, version) of the source package to download."""
    package_type = package.get("type", "unknown")
    name = package.get("name", "")
    version = package.get("version", "")

    if package_type == "deb":
        metadata = package.get("metadata") or {}
        source_name = metadata.get("source") or name
        source_version = metadata.get("sourceVersion") or version
        match = re.fullmatch(r"\s*([^\s(]+)\s*\(([^)]+)\)\s*", source_name)
        if match:
            source_name = match.group(1)
            if not metadata.get("sourceVersion"):
                source_version = match.group(2)
        return package_type, distro, source_name, source_version

    if package_type == "python":
        return package_type, "", re.sub(r"[-_.]+", "-", name).lower(), version

    return package_type, "", name, version


def safe_name(raw):
    readable = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-.")[:80]
    return f"{readable or 'item'}-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10]}"


def package_directory_name(package):
    return safe_name(f"{package['type']}-{package['name']}-{package['version']}")


def csv_cell(value):
    # Values come from untrusted images; neutralise spreadsheet formulas.
    value = str(value)
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def scan_images(syft, images_value, sbom_directory):
    images = [line.strip() for line in images_value.splitlines() if line.strip()]
    if not images:
        raise ValueError("images must contain at least one image reference")
    for image in images:
        if image.startswith("-") or any(c.isspace() for c in image):
            raise ValueError(f"invalid image reference: {image!r}")

    sbom_directory.mkdir(parents=True, exist_ok=True)
    scans = []
    for image in images:
        sbom_path = sbom_directory / f"sbom-{safe_name(image.rsplit('/', 1)[-1])}.syft.json"
        print(f"Scanning image: {image}", flush=True)
        # Include packages from files that later layers remove.
        with sbom_path.open("wb") as sbom_file:
            # Image reference is validated above; argv list, no shell.
            result = subprocess.run(  # nosec B603
                [syft, "scan", image, "--scope", "all-layers", "-o", "syft-json"],
                stdout=sbom_file,
                check=False,
            )
        if result.returncode != 0:
            raise RuntimeError(
                f"syft could not scan {image}: check the image exists and the runner "
                "is logged in to its registry if it is private"
            )
        scans.append((image, json.loads(sbom_path.read_text(encoding="utf-8"))))
    return scans


def select_packages(scans):
    packages = {}
    for image, sbom in scans:
        distro = (sbom.get("distro") or {}).get("id", "")
        for artifact in sbom.get("artifacts") or []:
            licenses = package_licenses(artifact)
            if not any(SOURCE_LICENSE_PATTERN.search(value) for value in licenses):
                continue
            key = source_identity(artifact, distro)
            record = packages.setdefault(
                key,
                {
                    "type": key[0],
                    "distro": key[1],
                    "name": key[2],
                    "version": key[3],
                    "components": set(),
                    "licenses": set(),
                    "images": set(),
                },
            )
            record["components"].add(artifact.get("name", ""))
            record["licenses"].update(licenses)
            record["images"].add(image)
    return [packages[key] for key in sorted(packages)]


def http_open(url):
    if urlparse(url).scheme != "https":
        raise ValueError(f"refusing non-HTTPS URL: {url}")
    response = urlopen(  # nosec B310
        Request(url, headers={"User-Agent": USER_AGENT}), timeout=HTTP_TIMEOUT
    )
    # Redirects are followed silently; reject content served after a downgrade to HTTP.
    if urlparse(response.geturl()).scheme != "https":
        response.close()
        raise ValueError(f"refusing redirect to non-HTTPS URL: {response.geturl()}")
    return response


def get_json(url):
    with http_open(url) as response:
        return json.load(response)


def save_file(url, directory, filename, algorithm, expected_digest):
    """Download url into directory and verify it against the published digest."""
    name = Path(filename).name
    if name in ("", ".", ".."):
        raise ValueError(f"invalid file name: {filename!r}")
    if not expected_digest:
        raise ValueError(f"no {algorithm} digest published for {name}")
    digest = hashlib.new(algorithm)
    with http_open(url) as response, (directory / name).open("wb") as target:
        while chunk := response.read(1 << 20):
            target.write(chunk)
            digest.update(chunk)
    if digest.hexdigest() != expected_digest.lower():
        raise ValueError(f"{algorithm} mismatch for {name}")


def download_pypi(package, directory):
    name = quote(package["name"], safe="")
    version = quote(package["version"], safe="")
    sdists = [
        f for f in get_json(f"https://pypi.org/pypi/{name}/{version}/json")["urls"]
        if f["packagetype"] == "sdist"
    ]
    if not sdists:
        raise LookupError("no source distribution published on PyPI")
    for sdist in sdists:
        save_file(sdist["url"], directory, sdist["filename"], "sha256", sdist["digests"]["sha256"])


def download_launchpad(package, directory):
    query = urlencode(
        {
            "ws.op": "getPublishedSources",
            "source_name": package["name"],
            "version": package["version"],
            "exact_match": "true",
        }
    )
    entries = get_json(f"https://api.launchpad.net/1.0/ubuntu/+archive/primary?{query}")["entries"]
    if not entries:
        raise LookupError("source version not published in the Ubuntu primary archive")
    files = get_json(f"{entries[0]['self_link']}?ws.op=sourceFileUrls&include_meta=true")
    if not files:
        raise LookupError("Launchpad returned no source files")
    for file in files:
        url = file["url"]
        filename = unquote(urlparse(url).path.rsplit("/", 1)[-1])
        save_file(url, directory, filename, "sha256", file.get("sha256"))


def download_debian_snapshot(package, directory):
    name = quote(package["name"], safe="")
    version = quote(package["version"], safe="")
    data = get_json(f"https://snapshot.debian.org/mr/package/{name}/{version}/srcfiles?fileinfo=1")
    if not data.get("result"):
        raise LookupError("snapshot.debian.org returned no source files")
    for item in data["result"]:
        file_hash = item["hash"]
        filename = data["fileinfo"][file_hash][0]["name"]
        save_file(f"https://snapshot.debian.org/file/{file_hash}", directory, filename, "sha1", file_hash)


def select_downloader(package):
    if package["type"] == "python":
        return "PyPI sdist", download_pypi
    if package["type"] == "deb" and package["distro"] == "ubuntu":
        return "Launchpad", download_launchpad
    if package["type"] == "deb" and package["distro"] == "debian":
        return "snapshot.debian.org", download_debian_snapshot
    return "unsupported", None


def collect_source(package, sources_directory):
    """Download sources for one package; return (method, failure reason or '')."""
    if not package["name"] or not package["version"]:
        return "", "package name or version is missing"

    method, downloader = select_downloader(package)
    if downloader is None:
        distro = f" on '{package['distro']}'" if package["distro"] else ""
        return method, f"package type '{package['type']}'{distro} is not supported"

    destination = (
        sources_directory / package["type"] / package["distro"] / package_directory_name(package)
    )
    destination.mkdir(parents=True)
    try:
        downloader(package, destination)
    except (OSError, ValueError, LookupError, KeyError, TypeError, http.client.HTTPException) as error:
        shutil.rmtree(destination)
        return method, f"{type(error).__name__}: {error}"
    return method, ""


def dist_info_directory(path):
    index = path.find(".dist-info/")
    return path[: index + len(".dist-info")] if index >= 0 else None


def license_targets(artifact):
    """Return (license file paths, dist-info directories) for one SBOM artifact."""
    files = set()
    for entry in artifact.get("licenses") or []:
        if isinstance(entry, dict):
            files.update(loc["path"] for loc in entry.get("locations") or [] if loc.get("path"))
    if artifact.get("type") == "deb":
        files.add(f"/usr/share/doc/{artifact['name']}/copyright")
    # Syft may point at binaries, jars or package databases; keep only license-like files.
    files = {path for path in files if LICENSE_FILE_PATTERN.match(PurePosixPath(path).name)}

    directories = set()
    if artifact.get("type") == "python":
        paths = files | {loc.get("path") or "" for loc in artifact.get("locations") or []}
        directories = {d for d in map(dist_info_directory, paths) if d}
    return files, directories


def resolve_links(path, links):
    """Resolve symlinks in any component of an in-image path."""
    for _ in range(40):
        parts = PurePosixPath(path).parts
        for index in range(2, len(parts) + 1):
            prefix = str(PurePosixPath(*parts[:index]))
            if prefix in links:
                target = links[prefix]
                if not target.startswith("/"):
                    target = posixpath.join(posixpath.dirname(prefix), target)
                path = posixpath.normpath(posixpath.join(target, *parts[index:]))
                break
        else:
            return path
    return None


def write_license_file(record, relative_path, data, licenses_directory):
    parts = PurePosixPath(relative_path).parts
    if not parts or PurePosixPath(relative_path).is_absolute() or ".." in parts:
        return
    target = licenses_directory / record["type"] / package_directory_name(record) / Path(*parts)
    if target.exists() and target.read_bytes() != data:
        # Keep both files when different content maps to the same path.
        digest = hashlib.sha256(data).hexdigest()[:10]
        target = target.parent / digest / target.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    record["files"].add(target.relative_to(licenses_directory).as_posix())


def export_pass(container, wanted_files, wanted_directories, records, licenses_directory, links):
    """Stream the container filesystem once and copy matching license files."""
    found = set()
    process = subprocess.Popen(  # nosec B603 B607
        ["docker", "export", container], stdout=subprocess.PIPE
    )
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as stream:
            for member in stream:
                name = member.name[2:] if member.name.startswith("./") else member.name
                path = "/" + name.lstrip("/")
                if member.issym():
                    links[path] = member.linkname
                    continue
                if member.islnk():
                    links[path] = "/" + member.linkname.lstrip("/")
                    continue
                if not member.isfile():
                    continue

                targets = []
                if path in wanted_files:
                    targets = [(key, PurePosixPath(path).name) for key in wanted_files[path]]
                else:
                    directory = dist_info_directory(path)
                    if directory in wanted_directories:
                        relative = path[len(directory) + 1 :]
                        if relative.startswith("licenses/") or (
                            "/" not in relative and LICENSE_FILE_PATTERN.match(relative)
                        ):
                            targets = [(key, relative) for key in wanted_directories[directory]]
                if not targets or member.size > MAX_LICENSE_FILE_SIZE:
                    continue

                data = stream.extractfile(member).read()
                found.add(path)
                for key, relative in targets:
                    write_license_file(records[key], relative, data, licenses_directory)
    finally:
        process.stdout.close()
        if process.wait() != 0:
            raise subprocess.CalledProcessError(process.returncode, ["docker", "export", container])
    return found


def copy_image_licenses(image, wanted_files, wanted_directories, records, licenses_directory):
    # Placeholder command: images without CMD/ENTRYPOINT cannot be created otherwise; it never runs.
    result = subprocess.run(  # nosec B603 B607
        ["docker", "create", image, "none"], capture_output=True, text=True, check=True
    )
    container = result.stdout.strip()
    try:
        links = {}
        found = export_pass(container, wanted_files, wanted_directories, records, licenses_directory, links)
        # Second pass for files reached through symlinks, e.g. /usr/share/doc/libfoo1 -> libfoo-common.
        retry = {}
        for path, keys in wanted_files.items():
            target = None if path in found else resolve_links(path, links)
            if target and target != path:
                retry.setdefault(target, set()).update(keys)
        if retry:
            export_pass(container, retry, {}, records, licenses_directory, {})
    finally:
        subprocess.run(  # nosec B603 B607
            ["docker", "rm", container], capture_output=True, check=False
        )


def collect_licenses(scans, licenses_directory):
    records = {}
    for image, sbom in scans:
        print(f"Copying license files: {image}", flush=True)
        wanted_files, wanted_directories = {}, {}
        for artifact in sbom.get("artifacts") or []:
            if not artifact.get("name") or not artifact.get("purl"):
                continue
            key = (artifact.get("type", "unknown"), artifact["name"], artifact.get("version", ""))
            record = records.setdefault(
                key,
                {"type": key[0], "name": key[1], "version": key[2],
                 "licenses": set(), "images": set(), "files": set()},
            )
            record["licenses"].update(package_licenses(artifact))
            record["images"].add(image)
            files, directories = license_targets(artifact)
            for path in files:
                wanted_files.setdefault(path, set()).add(key)
            for directory in directories:
                wanted_directories.setdefault(directory, set()).add(key)
        copy_image_licenses(image, wanted_files, wanted_directories, records, licenses_directory)
    return [records[key] for key in sorted(records)]


def write_csv(path, header, rows):
    with path.open("w", encoding="utf-8", newline="") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(header)
        writer.writerows([csv_cell(value) for value in row] for row in rows)


def write_github_files(outputs, packages, failures, license_records):
    if output_file := os.environ.get("GITHUB_OUTPUT"):
        with open(output_file, "a", encoding="utf-8") as output:
            output.writelines(f"{name}={value}\n" for name, value in outputs.items())

    if summary_file := os.environ.get("GITHUB_STEP_SUMMARY"):
        missing = sum(1 for record in license_records if not record["files"])
        with open(summary_file, "a", encoding="utf-8") as summary:
            summary.write(
                "## Container source collection\n\n"
                "| Result | Count |\n|---|---:|\n"
                f"| Packages in images | {len(license_records)} |\n"
                f"| License files missing | {missing} |\n"
                f"| Packages selected for source download | {len(packages)} |\n"
                f"| Sources downloaded | {len(packages) - len(failures)} |\n"
                f"| Downloads unavailable | {len(failures)} |\n\n"
                "Results are based on license metadata reported by Syft and may be incomplete "
                "or inaccurate. Review them before relying on them.\n"
            )


def main():
    args = parse_args()
    output_directory = args.output_directory.resolve()
    reports_directory = output_directory / "reports"
    licenses_directory = output_directory / "licenses"
    report_path = reports_directory / "source_collection_report.csv"
    index_path = reports_directory / "licenses_index.csv"
    archive_path = output_directory / "archive" / "Third_party_licenses_and_source.tar.gz"
    for directory in (reports_directory, licenses_directory, archive_path.parent):
        directory.mkdir(parents=True, exist_ok=True)

    try:
        scans = scan_images(args.syft, args.images, output_directory / "sboms")
    except (ValueError, RuntimeError) as error:
        print(f"::error::{error}", flush=True)
        return 1
    packages = select_packages(scans)
    license_records = collect_licenses(scans, licenses_directory)
    write_csv(
        index_path,
        ["Package", "Version", "Type", "Licenses", "Images", "Files", "Status"],
        [
            (
                r["name"], r["version"], r["type"], "; ".join(sorted(r["licenses"])),
                "; ".join(sorted(r["images"])), "; ".join(sorted(r["files"])),
                "copied" if r["files"] else "missing",
            )
            for r in license_records
        ],
    )

    with tempfile.TemporaryDirectory(prefix="collect-container-sources-") as staging:
        sources_directory = Path(staging)
        for package in packages:
            package["method"], package["reason"] = collect_source(package, sources_directory)
            status = "unavailable" if package["reason"] else "downloaded"
            print(f"[{status}] [{package['type']}] {package['name']} {package['version']}", flush=True)
        with tarfile.open(archive_path, "w:gz") as archive:
            archive.add(sources_directory, arcname="Third_party_source_code")
            archive.add(licenses_directory, arcname="Third_party_licenses")

    write_csv(
        report_path,
        ["Package", "Version", "Type", "Distro", "Components", "Licenses", "Images",
         "Downloaded", "Method", "Reason"],
        [
            (
                p["name"], p["version"], p["type"], p["distro"], "; ".join(sorted(p["components"])),
                "; ".join(sorted(p["licenses"])), "; ".join(sorted(p["images"])),
                "No" if p["reason"] else "Yes", p["method"], p["reason"],
            )
            for p in packages
        ],
    )

    failures = [p for p in packages if p["reason"]]
    write_github_files(
        {
            "archive_path": archive_path,
            "licenses_path": licenses_directory,
            "licenses_index_path": index_path,
            "report_path": report_path,
        },
        packages,
        failures,
        license_records,
    )

    print(f"Selected packages: {len(packages)}")
    print(f"Sources downloaded: {len(packages) - len(failures)}")
    print(f"Downloads unavailable: {len(failures)}")
    return 1 if failures and args.fail_on_download_error == "true" else 0


if __name__ == "__main__":
    raise SystemExit(main())
