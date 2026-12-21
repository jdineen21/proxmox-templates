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
./build_templates.py --replace             # rebuild existing templates
./build_templates.py -c other.toml --workdir /mnt/scratch
```

For each template the script:

1. downloads the image and checks it against the published checksum;
2. runs virt-customize on it (installs qemu-guest-agent and clears the
   machine-id by default);
3. destroys the old template, but only with `--replace`;
4. runs one `qm create` and `qm template`.

The VM's description records the build date, the source URL and the image
checksum.

The exit status is 0 when every template was built or skipped, 1 when any
template failed, and 2 for a config or setup problem.

## Safety

- An existing VMID is skipped unless you pass `--replace`.
- Even with `--replace`, the script destroys a VMID only if it is a VM template
  on this node. A normal VM, a container, or a template on another cluster
  node is never touched.
- The old template is destroyed only after the new image has been downloaded,
  verified and customised.
- `qm destroy` refuses to remove a template that still has linked clones, so
  for those templates `--replace` fails rather than breaking the clones.

## Monthly refresh with cron

```cron
0 4 1 * * root /root/proxmox-templates/build_templates.py --replace >> /var/log/pve-templates.log 2>&1
```

## Adding a template

Add a `[[template]]` block with `vmid`, `name`, `url` and, if the distribution
publishes one, `checksum_url`. Both GNU (`SHA512SUMS`) and BSD (`*.CHECKSUM`)
checksum files work. Any `qm create` option can go in `[defaults.vm]` or a
template's own `[template.vm]` table. See the comments in `templates.toml`.
