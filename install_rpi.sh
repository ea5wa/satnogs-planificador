#!/usr/bin/env bash
# Instalador del programador automático SatNOGS en Raspberry Pi (Raspberry Pi OS / Debian).
# Uso:  sudo ./install_rpi.sh
# Se ejecuta como servicio systemd con temporizador; no toca el contenedor Docker de satnogs.
set -euo pipefail

DEST=/opt/satnogs-scheduler
ENVFILE=/etc/satnogs-scheduler.env
SRC="$(cd "$(dirname "$0")" && pwd)"
INTERVAL="${INTERVAL:-6h}"   # cada cuánto se ejecuta (p.ej. sudo INTERVAL=4h ./install_rpi.sh)

if [ "$(id -u)" -ne 0 ]; then
  echo "Ejecuta con sudo: sudo $0" >&2
  exit 1
fi

echo "==> Instalando dependencias del sistema"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-numpy python3-requests python3-yaml

echo "==> Copiando archivos a $DEST"
mkdir -p "$DEST"
install -m 0755 "$SRC/satnogs_scheduler.py" "$DEST/"
# No sobrescribir la lista de satélites si ya existe
if [ ! -f "$DEST/satelites.yaml" ]; then
  install -m 0644 "$SRC/satelites.yaml" "$DEST/"
else
  echo "    $DEST/satelites.yaml ya existe, se conserva"
fi

echo "==> Creando entorno Python (usa numpy del sistema, más rápido en la Pi)"
python3 -m venv --system-site-packages "$DEST/venv"
"$DEST/venv/bin/pip" install -q --upgrade skyfield

echo "==> Token de SatNOGS Network"
if [ ! -f "$ENVFILE" ]; then
  read -r -s -p "Pega tu API Key de network.satnogs.org (no se mostrará): " TOKEN
  echo
  umask 077
  printf 'SATNOGS_API_TOKEN=%s\n' "$TOKEN" > "$ENVFILE"
  chmod 600 "$ENVFILE"
else
  echo "    $ENVFILE ya existe, se conserva"
fi

echo "==> Estación SatNOGS"
if grep -q '^SATNOGS_STATION_ID=' "$ENVFILE" || grep -qE '^station_id: *[0-9]+' "$DEST/satelites.yaml"; then
  echo "    Ya está configurada, se conserva"
else
  STATION=""
  while ! [[ "$STATION" =~ ^[1-9][0-9]*$ ]]; do
    read -r -p "Número de tu estación (network.satnogs.org/stations/NÚMERO): " STATION
  done
  printf 'SATNOGS_STATION_ID=%s\n' "$STATION" >> "$ENVFILE"
fi

echo "==> Creando usuario de servicio"
id satnogs-sched >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin satnogs-sched

echo "==> Instalando servicio y temporizador systemd (cada $INTERVAL)"
cat > /etc/systemd/system/satnogs-scheduler.service <<EOF
[Unit]
Description=Programador automático de observaciones SatNOGS
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=satnogs-sched
EnvironmentFile=$ENVFILE
WorkingDirectory=$DEST
ExecStart=$DEST/venv/bin/python $DEST/satnogs_scheduler.py --schedule
Nice=10
EOF

cat > /etc/systemd/system/satnogs-scheduler.timer <<EOF
[Unit]
Description=Ejecuta el programador SatNOGS cada $INTERVAL

[Timer]
OnBootSec=5min
OnUnitActiveSec=$INTERVAL
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now satnogs-scheduler.timer

echo
echo "==> Prueba en simulación (no programa nada):"
STATION="$(sed -n 's/^SATNOGS_STATION_ID=//p' "$ENVFILE")"
sudo -u satnogs-sched env SATNOGS_STATION_ID="$STATION" "$DEST/venv/bin/python" "$DEST/satnogs_scheduler.py" || true

cat <<EOF

Instalado.
  Editar satélites:   sudo nano $DEST/satelites.yaml
  Ejecutar ya:        sudo systemctl start satnogs-scheduler.service
  Ver registro:       journalctl -u satnogs-scheduler -n 50
  Próxima ejecución:  systemctl list-timers satnogs-scheduler.timer
EOF
