# Proxmox cloud-image templates

`build_templates.py` turns distribution cloud images into Proxmox VE VM
templates. The templates are listed in `templates.toml`. The script uses only
the Python standard library and needs Python 3.11 or later, which PVE 8 and 9
already have.

## Setup (on the Proxmox node, as root)

```sh
apt install libguestfs-tools          # provides virt-customize
scp -r proxmox-templates root@pve:/root/
```

## Usage

```sh
./build_templates.py --dry-run             # show every command, change nothing
./build_templates.py                       # build templates whose VMID is free
./build_templates.py debian-13-generic-amd64 9001   # only these (name or VMID)
./build_templates.py --update              # also rebuild templates that are out of date
./build_templates.py --replace             # rebuild existing templates regardless
./build_templates.py -c other.toml --workdir /mnt/scratch
```

For each template the script:

1. with `--update`, stops here if the existing template is up to date (see
   below);
2. downloads the image and checks it against the published checksum;
3. runs virt-customize on it (installs qemu-guest-agent and clears the
   machine-id by default);
4. destroys the old template, but only with `--update` or `--replace`;
5. runs one `qm create` and `qm template`.

The VM's description records the build date, the source URL, the image
checksum and a fingerprint of the template's settings in `templates.toml`.

The exit status is 0 when every template was built or skipped, 1 when any
template failed, and 2 for a config or setup problem.

## Safety

- An existing VMID is skipped unless you pass `--update` or `--replace`.
- Even then, the script destroys a VMID only if it is a VM template
  on this node. A normal VM, a container, or a template on another cluster
  node is never touched.
- The old template is destroyed only after the new image has been downloaded,
  verified and customised.
- `qm destroy` refuses to remove a template that still has linked clones, so
  for those templates a rebuild fails rather than breaking the clones.

## How `--update` decides

`--update` treats the existing template's description as the record of what
it was built from. Before it downloads anything, it fetches the small
`checksum_url` file and compares two things with that record:

- the published checksum of the image;
- a fingerprint of the template's settings: `name`, `url`, `storage`,
  `customize` and the merged `vm` options.

If both match, the template is reported as `up to date` and nothing is
downloaded or changed. If either differs, the template is rebuilt, and the log
says which one changed. A template with no `checksum_url` is downloaded and
then compared by hash. The download is wasted when the image has not
changed, but the template is still left alone.

Templates built before the fingerprint existed have none recorded, so the
first `--update` run rebuilds each of them once.

A template that still has linked clones cannot be destroyed. Once its image
changes, `--update` logs it as FAILED on every run until the clones are gone.

## Daily refresh with cron

A check costs only one small checksum file per template, so it can run daily.
Create `/etc/cron.d/pve-templates`:

```cron
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
30 4 * * * root flock -n /run/pve-templates.lock /root/proxmox-templates/build_templates.py --update >> /var/log/pve-templates.log 2>&1
```

The `PATH` line is needed because cron's default path does not include
`/usr/sbin`, where `qm` lives. `flock -n` skips a run if the previous one is
still going.

## Adding a template

Add a `[[template]]` block with `vmid`, `name`, `url` and, if the distribution
publishes one, `checksum_url`. Both GNU (`SHA512SUMS`) and BSD (`*.CHECKSUM`)
checksum files work. Any `qm create` option can go in `[defaults.vm]` or a
template's own `[template.vm]` table. See the comments in `templates.toml`.
