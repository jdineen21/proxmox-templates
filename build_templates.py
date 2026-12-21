#!/usr/bin/env python3
"""Build Proxmox VE VM templates from distribution cloud images.

Run on a Proxmox VE node as root. The templates are defined in a TOML file
(templates.toml next to this script by default). Only the Python standard
library is used; it needs Python 3.11+, which PVE 8 and later ship.

For each template:
  1. with --update, compare the published checksum and the template's config
     with what the existing template records it was built from, and stop
     there if neither has changed;
  2. download the cloud image into a temporary directory and verify it against
     the distribution's published checksum;
  3. customise the image with virt-customize (from libguestfs-tools);
  4. with --replace or --update, destroy the existing template that has the
     same VMID (only if it really is a template, and on this node);
  5. create the VM with one `qm create` and convert it to a template.

Everything that can fail on its own (download, checksum, customisation) runs
before the old template is touched. The temporary directory is always removed,
and a VM left half-built by a failed step is destroyed, so a failed run can
simply be repeated.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("pve-templates")

DEFAULT_CONFIG = Path(__file__).resolve().with_name("templates.toml")
HTTP_TIMEOUT = 60  # seconds without data before a download is abandoned
HASH_BY_LENGTH = {64: "sha256", 96: "sha384", 128: "sha512"}

# The two layouts distributions publish checksums in:
#   GNU coreutils:  <hex>  <file>               (Debian SHA512SUMS)
#   BSD tag style:  SHA256 (<file>) = <hex>     (Rocky *.CHECKSUM)
CHECKSUM_PATTERNS = (
    re.compile(r"^(?P<hash>[0-9a-fA-F]{64,128}) [ *](?P<file>.+)$"),
    re.compile(r"^[A-Z0-9-]+ \((?P<file>.+)\) = (?P<hash>[0-9a-fA-F]{64,128})$"),
)

# What a template's description records about its build (see qm_create_args).
# The "image: " label is optional because older builds wrote the bare checksum.
RECORDED_IMAGE = re.compile(r"^(?:image: )?((?:sha256|sha384|sha512):[0-9a-f]+)[ \t]*$", re.MULTILINE)
RECORDED_CONFIG = re.compile(r"^config: ([0-9a-f]{16})[ \t]*$", re.MULTILINE)


class BuildError(Exception):
    """A build step failed; the message says which and why."""


@dataclass
class Template:
    vmid: int
    name: str
    url: str
    checksum_url: str | None
    storage: str
    customize: list[str]
    vm_options: dict[str, str]

    @property
    def image_name(self) -> str:
        return Path(urlparse(self.url).path).name


@dataclass
class Guest:
    vmid: int
    kind: str  # "qemu" or "lxc"
    node: str
    name: str
    is_template: bool


# --------------------------------------------------------------------------
# Configuration


def qm_value(value: object) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def load_templates(path: Path) -> list[Template]:
    """Read the TOML config. Each [[template]] is layered over [defaults]:
    scalar keys override, [vm] tables merge key by key, and `customize`
    lists are appended to the default list."""
    with path.open("rb") as f:
        config = tomllib.load(f)

    defaults = config.get("defaults", {})
    templates = []
    for index, entry in enumerate(config.get("template", []), start=1):
        missing = [key for key in ("vmid", "name", "url") if key not in entry]
        if missing:
            raise ValueError(f"[[template]] #{index} is missing {', '.join(missing)}")

        vm = {**defaults.get("vm", {}), **entry.get("vm", {})}
        template = Template(
            vmid=int(entry["vmid"]),
            name=str(entry["name"]),
            url=str(entry["url"]),
            checksum_url=entry.get("checksum_url"),
            storage=str(entry.get("storage", defaults.get("storage", "local-lvm"))),
            customize=[str(arg) for arg in [*defaults.get("customize", []), *entry.get("customize", [])]],
            # An empty string drops an option inherited from [defaults.vm].
            vm_options={key: qm_value(value) for key, value in vm.items() if value != ""},
        )
        if not any("{image}" in value for value in template.vm_options.values()):
            raise ValueError(f"template {template.name}: no vm option imports the image "
                             f'(e.g. scsi0 = "{{storage}}:0,import-from={{image}}")')
        templates.append(template)

    for attr in ("vmid", "name"):
        values = [getattr(t, attr) for t in templates]
        duplicates = sorted({str(v) for v in values if values.count(v) > 1})
        if duplicates:
            raise ValueError(f"duplicate template {attr}: {', '.join(duplicates)}")
    return templates


def config_fingerprint(template: Template) -> str:
    """A short hash of every setting that shapes the built template, so that
    --update notices when its entry in the config file has been edited."""
    recipe = {"name": template.name, "url": template.url, "storage": template.storage,
              "customize": template.customize, "vm_options": template.vm_options}
    return hashlib.sha256(json.dumps(recipe, sort_keys=True).encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# Running commands


def run(cmd: list[str], dry_run: bool = False) -> None:
    """Run a command that changes something, with its output going straight
    to the terminal so long steps (virt-customize) show their progress."""
    log.info("%s$ %s", "[dry-run] " if dry_run else "", shlex.join(cmd))
    if dry_run:
        return
    returncode = subprocess.run(cmd).returncode
    if returncode != 0:
        # The full command was logged above; name just enough of it here.
        raise BuildError(f"{shlex.join(cmd[:3])} exited with status {returncode}")


def query(cmd: list[str]) -> str:
    """Run a read-only command and return its standard output."""
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise BuildError(f"{shlex.join(cmd)} failed: {result.stderr.strip()}")
    return result.stdout


def find_guest(vmid: int) -> Guest | None:
    """Look up a VMID across the whole cluster, containers included: `qm`
    alone would only see VMs on this node, but VMIDs are cluster-wide."""
    resources = json.loads(query(
        ["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"]))
    for r in resources:
        if r.get("vmid") == vmid:
            return Guest(vmid, r.get("type", "?"), r.get("node", "?"),
                         r.get("name", ""), bool(r.get("template")))
    return None


def read_description(guest: Guest) -> str:
    config = json.loads(query(["pvesh", "get", f"/nodes/{guest.node}/qemu/{guest.vmid}/config",
                               "--output-format", "json"]))
    return config.get("description", "")


def recorded_fingerprints(description: str) -> tuple[str | None, str | None]:
    """The image checksum and config fingerprint a template was built from,
    as written into its description by qm_create_args; None if absent."""
    image = RECORDED_IMAGE.search(description)
    config = RECORDED_CONFIG.search(description)
    return (image[1] if image else None, config[1] if config else None)


# --------------------------------------------------------------------------
# Downloading


def parse_checksums(text: str) -> dict[str, str]:
    sums = {}
    for line in text.splitlines():
        for pattern in CHECKSUM_PATTERNS:
            if match := pattern.match(line.strip()):
                sums[match["file"]] = match["hash"].lower()
                break
    return sums


def expected_checksum(template: Template) -> str | None:
    if not template.checksum_url:
        log.warning("no checksum_url for %s; the download will not be verified", template.name)
        return None
    with urllib.request.urlopen(template.checksum_url, timeout=HTTP_TIMEOUT) as response:
        sums = parse_checksums(response.read().decode("utf-8", "replace"))
    digest = sums.get(template.image_name)
    if digest is None:
        raise BuildError(f"{template.checksum_url} has no checksum for {template.image_name}")
    if len(digest) not in HASH_BY_LENGTH:
        raise BuildError(f"unrecognised {len(digest)}-digit checksum for {template.image_name}")
    return digest


def tag_checksum(hexdigest: str) -> str:
    """Return "<algorithm>:<hex>", the form download() returns and a
    template's description records."""
    return f"{HASH_BY_LENGTH[len(hexdigest)]}:{hexdigest}"


def download(url: str, dest: Path, expected: str | None) -> str:
    """Download url to dest, hashing as it streams. Raises BuildError if the
    hash does not match `expected`. Returns the hash as "<algorithm>:<hex>"."""
    algorithm = HASH_BY_LENGTH[len(expected)] if expected else "sha256"
    digest = hashlib.new(algorithm)
    show_progress = sys.stderr.isatty()
    log.info("downloading %s", url)
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as response, dest.open("wb") as out:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        while chunk := response.read(1 << 20):
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if show_progress:
                percent = f" ({100 * done // total}%)" if total else ""
                print(f"\r  {done >> 20} MiB{percent}", end="", file=sys.stderr, flush=True)
    if show_progress:
        print(file=sys.stderr)

    actual = digest.hexdigest()
    if expected and actual != expected:
        raise BuildError(f"{algorithm} mismatch for {dest.name}: expected {expected}, got {actual}")
    log.info("downloaded %s, %d MiB, %s %s", dest.name, done >> 20, algorithm,
             "verified" if expected else "NOT verified")
    return tag_checksum(actual)


# --------------------------------------------------------------------------
# Building


def qm_create_args(template: Template, image: Path, checksum: str) -> list[str]:
    # --update reads the image: and config: lines back (recorded_fingerprints).
    options = {
        "name": template.name,
        "description": f"Built {datetime.date.today()} by {Path(__file__).name}"
                       f" from {template.url}\n\n"
                       f"image: {checksum}\nconfig: {config_fingerprint(template)}",
        **template.vm_options,
    }
    args = []
    for key, value in options.items():
        value = value.replace("{storage}", template.storage).replace("{image}", str(image))
        args += [f"--{key}", value]
    return args


def why_stale(what: str, recorded: str | None, current: str) -> list[str]:
    """[] if the recorded value matches the current one, else [the reason]."""
    if recorded == current:
        return []
    return [f"{what} changed" if recorded else f"no {what} recorded"]


def build(template: Template, args: argparse.Namespace, local_node: str) -> str:
    """Build one template. Returns its status for the summary; raises BuildError."""
    vmid = str(template.vmid)

    if args.dry_run and not shutil.which("pvesh"):
        log.info("[dry-run] pvesh not found, assuming VMID %s is free", vmid)
        existing = None
    else:
        existing = find_guest(template.vmid)
    if existing:
        if not (args.replace or args.update):
            log.warning("VMID %s is already %s '%s'; skipping (use --update or --replace "
                        "to rebuild it)",
                        vmid, "the template" if existing.is_template else "used by", existing.name)
            return "skipped"
        if existing.kind != "qemu" or not existing.is_template:
            raise BuildError(f"VMID {vmid} belongs to {existing.kind} '{existing.name}', "
                             "which is not a template; refusing to destroy it")
        if existing.node != local_node:
            raise BuildError(f"template {vmid} is on node {existing.node}; "
                             "run this there to replace it")

    # With --update an existing template is rebuilt only if the published
    # checksum or the config differs from what its description records.
    check_current = bool(existing and args.update)
    # A dry run fetches no checksum file unless --update needs one to compare.
    expected = expected_checksum(template) if check_current or not args.dry_run else None

    if check_current:
        recorded_image, recorded_config = recorded_fingerprints(read_description(existing))
        stale = why_stale("config fingerprint", recorded_config, config_fingerprint(template))
        if expected:
            stale += why_stale("image checksum", recorded_image, tag_checksum(expected))
            if not stale:
                log.info("VMID %s is up to date", vmid)
                return "up to date"
            log.info("VMID %s needs rebuilding: %s", vmid, "; ".join(stale))
        # Without a published checksum, the image is compared after download.

    with tempfile.TemporaryDirectory(prefix=f"pve-template-{vmid}-", dir=args.workdir) as tmp:
        image = Path(tmp) / template.image_name
        if args.dry_run:
            if check_current and not expected:
                log.info("[dry-run] the image would be downloaded and compared with the one "
                         "VMID %s was built from", vmid)
            log.info("[dry-run] download %s to %s", template.url, image)
            checksum = "(not downloaded)"
        else:
            checksum = download(template.url, image, expected)
            if check_current and not expected:
                stale += why_stale("image checksum", recorded_image, checksum)
                if not stale:
                    log.info("VMID %s is up to date (the downloaded image is unchanged)", vmid)
                    return "up to date"
                log.info("VMID %s needs rebuilding: %s", vmid, "; ".join(stale))

        if template.customize:
            run(["virt-customize", "-a", str(image), *template.customize], args.dry_run)

        if existing:
            run(["qm", "destroy", vmid], args.dry_run)

        created = False
        try:
            run(["qm", "create", vmid, *qm_create_args(template, image, checksum)], args.dry_run)
            created = True
            run(["qm", "template", vmid], args.dry_run)
        except BuildError:
            if created:
                log.warning("destroying half-built VM %s", vmid)
                subprocess.run(["qm", "destroy", vmid])
            raise
    return "would build" if args.dry_run else "built"


def check_prerequisites(templates: list[Template]) -> list[str]:
    problems = []
    if os.geteuid() != 0:
        problems.append("must be run as root")
    tools = {"qm": "is this a Proxmox VE node?", "pvesh": "is this a Proxmox VE node?"}
    if any(t.customize for t in templates):
        tools["virt-customize"] = "install it with: apt install libguestfs-tools"
    problems += [f"{tool} not found ({hint})" for tool, hint in tools.items() if not shutil.which(tool)]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Proxmox VE VM templates from cloud images.")
    parser.add_argument("selection", nargs="*", metavar="NAME_OR_VMID",
                        help="templates to build (default: every template in the config)")
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG,
                        help="template definitions (default: %(default)s)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("-u", "--update", action="store_true",
                      help="also rebuild existing templates, but only those whose upstream image "
                           "or config has changed since they were built")
    mode.add_argument("-r", "--replace", action="store_true",
                      help="destroy and rebuild templates whose VMID already exists")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="print the commands that would run; download no images and change "
                             "nothing (with --update, still fetch checksum files to compare)")
    parser.add_argument("--workdir", type=Path, default=Path("/var/tmp"),
                        help="where images are downloaded and customised (default: %(default)s)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")

    try:
        templates = load_templates(args.config)
    except (OSError, ValueError, TypeError) as error:
        log.error("cannot load %s: %s", args.config, error)
        return 2

    if args.selection:
        known = {key: t.vmid for t in templates for key in (t.name, str(t.vmid))}
        unknown = [s for s in args.selection if s not in known]
        if unknown:
            parser.error(f"not in {args.config}: {', '.join(unknown)}")
        wanted = {known[s] for s in args.selection}
        templates = [t for t in templates if t.vmid in wanted]

    if not args.dry_run:
        problems = check_prerequisites(templates)
        for problem in problems:
            log.error("%s", problem)
        if problems:
            return 2

    local_node = socket.gethostname().split(".")[0]
    results = {}
    for template in templates:
        log.info("==> %s (VMID %d)", template.name, template.vmid)
        try:
            results[template.name] = build(template, args, local_node)
        except (BuildError, OSError) as error:
            log.error("%s failed: %s", template.name, error)
            results[template.name] = "FAILED"

    log.info("summary:")
    for name, status in results.items():
        log.info("  %-28s %s", name, status)
    return 1 if "FAILED" in results.values() else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
