# Sourced by install-pc.yml after lane-b's guest.sh: the PC guest, an amd64 cloud image booted in QEMU with the job's
# user and key in a NoCloud seed (the image's documented first boot). Needs WORK (key, key.pub there) and EV.
# prepare_pc <image>: the image as the guest disk, grown to 24G (the image's cloud-init grows root on the first boot).
prepare_pc() { local pub
  qemu-img convert -O qcow2 "$1" "$WORK/pc.qcow2" && qemu-img resize -q "$WORK/pc.qcow2" 24G || return 1
  pub=$(cat "$WORK/key.pub") || return 1
  [[ $pub == ssh-* && $pub != *$'\n'* ]] || { echo "prepare_pc: the job's public key is not one ssh- line" >&2; return 1; }
  mkdir -p "$WORK/seed"
  printf 'instance-id: doc-run\nlocal-hostname: doc-run\n' > "$WORK/seed/meta-data"
  printf '#cloud-config\nusers:\n  - name: lhpc\n    groups: [sudo]\n    shell: /bin/bash\n    sudo: "ALL=(ALL) NOPASSWD:ALL"\n    lock_passwd: true\n    ssh_authorized_keys:\n      - %s\nssh_pwauth: false\n' \
    "$pub" > "$WORK/seed/user-data"
  genisoimage -quiet -o "$WORK/seed.iso" -V cidata -r -J "$WORK/seed/user-data" "$WORK/seed/meta-data"
}

# boot_pc: KVM when the runner offers it, else TCG (printed as kvm=); QEMU publishes its own pidfile, its state record
# says "launching" first (guest.sh stop_writer).
boot_pc() { local accel=tcg cpu=max
  [ -w /dev/kvm ] && { accel=kvm; cpu=host; }
  echo "kvm=$([ "$accel" = kvm ] && echo yes || echo no)" | tee -a "$EV/runner.txt"
  wstate "$WORK/qemu.pid" launching || return 1
  qemu-system-x86_64 -accel "$accel" -cpu "$cpu" -smp 3 -m 4G \
    -drive "file=$WORK/pc.qcow2,format=qcow2,if=virtio" -drive "file=$WORK/seed.iso,format=raw,media=cdrom" \
    -netdev user,id=n0,hostfwd=tcp:127.0.0.1:2222-:22 -device virtio-net-pci,netdev=n0 \
    -display none -serial "file:$EV/console.log" -daemonize -pidfile "$WORK/qemu.pid" 2>> "$WORK/qemu-launch.log"
}
