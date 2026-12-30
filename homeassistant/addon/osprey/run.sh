#!/bin/sh
set -eu

# Supervisor stores validated add-on options here.  Python is used instead of
# jq/bashio so the image remains usable with both the HA builder and root builds.
OPTIONS=/data/options.json
if [ ! -r "$OPTIONS" ]; then
  echo "Osprey: /data/options.json is missing" >&2
  exit 1
fi

get_option() {
  python3 - "$OPTIONS" "$1" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    value = json.load(f).get(sys.argv[2], "")
if isinstance(value, bool):
    print("true" if value else "false")
else:
    print(value)
PY
}

# Empty: Osprey detects the host's LAN address and the setup wizard, opened
# from the sidebar, asks to confirm it.
HOST=$(get_option advertised_host)

# Supervisor mounts /data root-owned at run time, so the state directory is
# made here, as root, and the controller then runs as the unprivileged user.
install -d -o osprey -g osprey -m 0750 /data/osprey
# The wizard writes its configuration and generated secrets here.
export OSPREY_CONFIG_FILE=/data/osprey/osprey.json

# The sidebar console reaches Osprey through the Supervisor's ingress proxy,
# which has this fixed address; Home Assistant has already signed that user in.
export OSPREY_TRUSTED_INGRESS_PEER=172.30.32.2

# Optional password for the console on the direct port (the Web UI link).
PASSWORD=$(get_option admin_password)
if [ -n "$PASSWORD" ]; then
  umask 077
  printf '%s' "$PASSWORD" > /data/osprey/admin-password
  chown osprey:osprey /data/osprey/admin-password
  export OSPREY_ADMIN_PASSWORD_FILE=/data/osprey/admin-password
else
  rm -f /data/osprey/admin-password
fi
unset PASSWORD

# ONVIF and RTSP credentials. Left empty, a new install generates and logs them
# once (stored in /data/osprey); an existing install stays anonymous until set.
for SERVICE in ONVIF RTSP; do
  LOWER=$(printf '%s' "$SERVICE" | tr '[:upper:]' '[:lower:]')
  SECRET=$(get_option "${LOWER}_password")
  USER_NAME=$(get_option "${LOWER}_username")
  if [ -n "$SECRET" ]; then
    (umask 077; printf '%s' "$SECRET" > "/data/osprey/${LOWER}-password")
    chown osprey:osprey "/data/osprey/${LOWER}-password"
    export "OSPREY_${SERVICE}_USERNAME=${USER_NAME:-osprey}"
    export "OSPREY_${SERVICE}_PASSWORD_FILE=/data/osprey/${LOWER}-password"
  else
    rm -f "/data/osprey/${LOWER}-password"
  fi
done
unset SECRET
# auto: new installs are secure, existing ones keep their behaviour.
SECURITY=$(get_option security)
[ "$SECURITY" = "auto" ] || export OSPREY_SECURITY="$SECURITY"

# Upgrade path: add-on builds before the rename kept the control certificate as
# cuckoo.pem. The camera trusts that certificate, so keep using it.
CERT=/data/osprey/osprey.pem
if [ ! -e "$CERT" ] && [ -e /data/osprey/cuckoo.pem ]; then
  CERT=/data/osprey/cuckoo.pem
fi

# Optional Assist: the image-quality helper (docs/assist.md) as a second process.
# Osprey opens its token door; Assist reads /data/assist/osprey-assist.json, which
# assist-config.py builds from the options, the Supervisor's MQTT broker and the
# user's /config/osprey-assist.json.
if [ "$(get_option assist)" = "true" ]; then
  export OSPREY_ASSIST_TOKEN_FILE=/data/osprey/assist-token
  install -d -o osprey -g osprey -m 0700 /data/assist
  # The Supervisor's MQTT broker, if the Mosquitto app (or another) is installed. The password goes
  # straight to a 0600 file; assist-config.py only ever sees the file's name.
  rm -f /data/assist/mqtt.json /data/assist/mqtt-password
  if [ -n "${SUPERVISOR_TOKEN:-}" ]; then
    (umask 077; python3 - /data/assist "${OSPREY_SUPERVISOR_URL:-http://supervisor}" <<'PY' || true
import json, os, sys, urllib.request
request = urllib.request.Request(sys.argv[2] + "/services/mqtt", headers={"Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"]})
try:
    with urllib.request.urlopen(request, timeout=5) as reply:
        data = json.load(reply).get("data") or {}
except (OSError, ValueError):
    sys.exit(0)
if data.get("host"):
    keep = {k: data[k] for k in ("host", "port", "username", "ssl") if k in data}
    with open(sys.argv[1] + "/mqtt.json", "w", encoding="utf-8") as handle:
        json.dump(keep, handle)
    with open(sys.argv[1] + "/mqtt-password", "w", encoding="utf-8") as handle:
        handle.write(str(data.get("password") or ""))
PY
    )
  fi
  if python3 /opt/osprey/assist-config.py "$OPTIONS" /data/assist /data/osprey; then
    chown -R osprey:osprey /data/assist
    (
      # Assist needs the token Osprey writes on its first start; retry until it exists.
      while :; do
        if [ -s /data/osprey/assist-token ]; then
          /usr/bin/setpriv --reuid=osprey --regid=osprey --init-groups \
            env OSPREY_ASSIST_CONFIG=/data/assist/osprey-assist.json \
            python3 -m osprey.assist.cli run || true
        fi
        sleep 10
      done
    ) &
  else
    echo "Osprey: Assist is on but its config could not be built; starting without it" >&2
  fi
fi

set -- /usr/bin/setpriv --reuid=osprey --regid=osprey --init-groups \
  python3 -m osprey.main \
  --cert "$CERT" \
  --name "$(get_option camera_name)" \
  --tracks "$(get_option tracks)" \
  --onvif-port "$(get_option onvif_port)" \
  --rtsp-port "$(get_option rtsp_port)" \
  --control-port 7442 --ingest-port 7550 --snapshot-port 7444

[ -n "$HOST" ] && set -- "$@" --host "$HOST"
CAMERA_IP=$(get_option camera_ip)
CAMERA_MAC=$(get_option camera_mac)
[ -n "$CAMERA_IP" ] && set -- "$@" --expected-camera-ip "$CAMERA_IP"
[ -n "$CAMERA_MAC" ] && set -- "$@" --expected-camera-mac "$CAMERA_MAC"
[ "$(get_option announce)" = "false" ] && set -- "$@" --no-announce
exec "$@"
