#!/usr/bin/env bash
set -euo pipefail
# Exclusive to disposable demo guests, invoked by sudo over the management link.
address=$1
peer=$2
kernel_release=$(uname -r)
dnf -y install "kernel-modules-$kernel_release" gcc-c++ rdma-core libibverbs-utils libibverbs-devel librdmacm-devel iproute ethtool NetworkManager
modprobe mlx5_ib
modprobe rdma_ucm
modprobe ib_uverbs
interfaces=()
for path in /sys/class/net/*; do
  [[ -f $path/device/vendor ]] || continue
  [[ $(cat "$path/device/vendor") == 0x15b3 ]] || continue
  [[ $(basename "$(readlink -f "$path/device/driver")") == mlx5_core ]] || continue
  interfaces+=("${path##*/}")
done
[[ ${#interfaces[@]} == 1 ]] || { echo "Expected one NVIDIA mlx5 guest NIC; found ${#interfaces[@]}" >&2; exit 1; }
nic=${interfaces[0]}
[[ $(ip -4 route show default | awk '{print $5; exit}') != "$nic" ]] || { echo 'Data NIC is the default route' >&2; exit 1; }
profile=roce-poc-vf
if ! nmcli -t -f NAME connection show | grep -Fx "$profile" >/dev/null; then
  nmcli con add type ethernet con-name "$profile" ifname "$nic" ipv4.method manual ipv4.addresses "$address" ipv4.never-default yes ipv6.method disabled
fi
nmcli con modify "$profile" connection.interface-name "$nic" ipv4.addresses "$address" ipv4.never-default yes
nmcli con up "$profile"
ip -br addr show "$nic"
ip -4 route get "$peer" | grep -F "dev $nic " | grep -F "src ${address%/*}"
ethtool -i "$nic"
rdma link show
ibv_devices
g++ -std=c++23 -O2 -Wall -Wextra -I/opt/roce /opt/roce/rdma_write_demo.cpp -o /opt/roce/rdma-write.new -libverbs -lrdmacm -lmlx5
mv /opt/roce/rdma-write.new /opt/roce/rdma-write
printf '%s\n' "$nic" > /run/roce-poc-netdev
