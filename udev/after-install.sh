#!/bin/sh
# Run by the .deb and .pkg.tar.zst after installing or upgrading.
#
# The package ships /usr/lib/udev/rules.d/70-czur.rules, which lets any local user
# open the scanner. udev reads a rule when a device is plugged in, so without this
# a scanner that is already connected would stay locked until it is replugged.
# Everything is best effort: a chroot, a container or a system without udev must
# never fail the installation over it.
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 || true
    udevadm trigger --subsystem-match=usb --attr-match=idVendor=04fc \
        --attr-match=idProduct=1101 >/dev/null 2>&1 || true
fi
exit 0
