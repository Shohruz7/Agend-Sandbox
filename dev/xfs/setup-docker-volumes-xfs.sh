#!/bin/sh
# Put Docker's volume directory on XFS mounted with project quotas, so sandboxd's per-sandbox
# workspace volumes get a hard size (ADR 0005). Used by the Lima dev VM (`make vm-up`) and CI.
# Run as root on Linux. Idempotent.
#
#   setup-docker-volumes-xfs.sh auto              # the one spare disk (the Lima extra disk)
#   setup-docker-volumes-xfs.sh /dev/vdc          # a spare block device
#   setup-docker-volumes-xfs.sh /xfs.img 8G       # a file, created at that size (CI)
#
# Safety: a block device is formatted only if it has no filesystem signature at all, or is
# already XFS. Anything else is refused, never overwritten.
set -eu

target=${1:?usage: $0 <block device | image file> [size for a new file]}
size=${2:-}
mnt=/var/lib/docker/volumes
# No `nodev`: Docker's quota control uses a device node (backingFsBlockDev) inside this
# filesystem, and the kernel refuses device nodes on a nodev mount ("no quota support").
# Sandboxes can't make device nodes anyway (no CAP_MKNOD, Docker's device rules).
opts=prjquota,nosuid

if findmnt -n -o FSTYPE,OPTIONS "$mnt" 2>/dev/null | grep -q '^xfs .*prjquota'; then
  if findmnt -n -o OPTIONS "$mnt" | grep -qw nodev; then  # an earlier version of this script
    systemctl stop docker.socket docker.service
    mount -o remount,dev "$mnt"
    sed -i "s|$mnt xfs prjquota,nosuid,nodev|$mnt xfs $opts|" /etc/fstab
    systemctl reset-failed docker.service docker.socket 2>/dev/null || true
    systemctl start docker
  fi
  echo "$mnt is already XFS with prjquota"
  findmnt "$mnt"
  exit 0
fi
command -v mkfs.xfs >/dev/null || { apt-get update -qq && apt-get install -y -qq xfsprogs; }

# auto: the single whole disk with no partitions, nothing mounted, and no filesystem or XFS.
if [ "$target" = auto ]; then
  found=""
  for d in $(lsblk -dnpo NAME,TYPE | awk '$2 == "disk" {print $1}'); do
    [ "$(lsblk -nro NAME "$d" | wc -l)" -eq 1 ] || continue
    [ -z "$(lsblk -nro MOUNTPOINT "$d" | tr -d '[:space:]')" ] || continue
    t=$(blkid -o value -s TYPE "$d" || true)
    [ -z "$t" ] || [ "$t" = xfs ] || continue
    found="$found $d"
  done
  set -- $found
  [ "$#" -eq 1 ] || { echo "auto: need exactly one spare disk, found:${found:- none}" >&2; exit 1; }
  target=$1
fi

if [ -b "$target" ]; then
  fstype=$(blkid -o value -s TYPE "$target" || true)
  if [ -z "$fstype" ]; then
    if blkid -p "$target" >/dev/null 2>&1; then
      echo "$target has a partition table or signature; refusing to format it" >&2
      exit 1
    fi
    mkfs.xfs -q "$target"
  elif [ "$fstype" != xfs ]; then
    echo "$target holds a $fstype filesystem; refusing to format it" >&2
    exit 1
  fi
  mountopts=$opts
else
  if [ ! -e "$target" ]; then
    [ -n "$size" ] || { echo "size required to create $target" >&2; exit 1; }
    fallocate -l "$size" "$target"
    mkfs.xfs -q "$target"
  fi
  mountopts=loop,$opts
fi

systemctl stop docker.socket docker.service 2>/dev/null || true
mkdir -p "$mnt"
# Keep Docker's volume metadata: copy it onto the new filesystem first.
tmp=$(mktemp -d)
cp -a "$mnt"/. "$tmp"/ 2>/dev/null || true
mount -o "$mountopts" "$target" "$mnt"
cp -a "$tmp"/. "$mnt"/ 2>/dev/null || true
rm -rf "$tmp"
if [ -b "$target" ] && ! grep -q " $mnt " /etc/fstab; then
  echo "UUID=$(blkid -o value -s UUID "$target") $mnt xfs $opts 0 0" >> /etc/fstab
fi
systemctl reset-failed docker.service docker.socket 2>/dev/null || true
systemctl start docker
findmnt "$mnt"
