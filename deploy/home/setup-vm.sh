#!/bin/bash
# One-time setup inside vm api (Atlas VM 3500), run as root via `qm guest exec`.
# Installs Docker and Tailscale. Releases come from Ops (ops.toml). Idempotent. The first run
# exits 3 with TAILSCALE_LOGIN_URL; approve it, then run again.
#
#   qm guest exec 3500 -- bash /root/girke-setup/setup-vm.sh
set -euo pipefail
umask 022
export DEBIAN_FRONTEND=noninteractive
test "$(hostname -s)" = girke-api

apt-get update -q
apt-get install -y -q --no-install-recommends ca-certificates curl git gnupg nftables \
  docker.io docker-cli docker-compose docker-buildx unattended-upgrades

install -d -m 0755 /usr/share/keyrings
curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg
curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list
apt-get update -q
apt-get install -y -q tailscale

# Guest firewall: nothing listens on eth0 except replies. The tailnet reaches
# only the edge (8080) through tailscale serve; ACLs limit that to Gate.
cat >/etc/nftables.conf <<'NFT'
#!/usr/sbin/nft -f
# Own table only: never flush Docker's rules.
table inet girke_guest
delete table inet girke_guest
table inet girke_guest {
    chain input {
        type filter hook input priority filter; policy drop;
        iifname "lo" accept
        ct state established,related accept
        iifname "tailscale0" tcp dport 8080 accept
        icmp type echo-request limit rate 5/second accept
    }
}
NFT
systemctl enable --now nftables

# Join the tailnet. No auth key: `tailscale up` prints a login URL that the Owner
# approves once in the admin console. Rerun this script after approval.
if [ "$(tailscale status --json | sed -n 's/^  "BackendState": "\(.*\)",$/\1/p')" != Running ]; then
  tailscale up --hostname=girke-api --advertise-tags=tag:girke-api --ssh=false --timeout=20s >/dev/null 2>&1 || true
  url=$(tailscale status --json | sed -n 's/^  "AuthURL": "\(.*\)",$/\1/p')
  echo "TAILSCALE_LOGIN_URL=$url"
  exit 3
fi
tailscale serve --bg --tcp=8080 tcp://127.0.0.1:8081

install -d -m 0750 /srv/girke-api
install -d -m 0755 /srv/girke-api/boards
echo "SETUP_DONE: put the database's .env at /srv/girke-api/.env (0600) and the Boards at /srv/girke-api/boards"
