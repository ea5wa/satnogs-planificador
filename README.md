# SatNOGS Planificador

Programa observaciones en una estación de [SatNOGS Network](https://network.satnogs.org) a partir de una lista de satélites y transmisores. Incluye:

- **`satnogs_gui.py`**: aplicación con ventanas para Windows.
- **`satnogs_scheduler.py`**: script de línea de comandos, pensado para dejarlo funcionando solo en una Raspberry Pi.

Proyecto personal, no oficial de SatNOGS ni de Libre Space Foundation.

## Aplicación de Windows

Requiere Python 3.10 o posterior.

```powershell
pip install -r requirements.txt
python satnogs_gui.py
```

1. Escribe el número de tu estación y tu API Key (en tu perfil de SatNOGS Network) y pulsa *Guardar ajustes*.
2. Busca un satélite, elige un transmisor y añádelo al buffer. *Usados en mi estación…* muestra los que ya ha observado tu estación.
3. *Calcular pases* enseña lo que se programaría, sin enviar nada.
4. *Encargar todas las observaciones* pide confirmación y las envía.

Los datos se guardan en `%APPDATA%\SatNOGS-Planificador`. **La API Key queda en texto plano en `ajustes.json`: no compartas ese archivo.**

`python satnogs_gui.py --auto` programa el buffer guardado sin abrir ventanas ni pedir confirmación.

### Crear el .exe

```powershell
pip install pyinstaller
python -m PyInstaller --onefile --windowed --name SatNOGS-Planificador --collect-data skyfield satnogs_gui.py
```

## Script y Raspberry Pi

Edita `satelites.yaml` con tu estación y tus satélites.

```bash
python satnogs_scheduler.py                       # simulación, no envía nada
python satnogs_scheduler.py --transmisores 25544  # transmisores de un satélite
python satnogs_scheduler.py --schedule            # programa (necesita SATNOGS_API_TOKEN)
```

`sudo ./install_rpi.sh` lo instala como temporizador de systemd, cada 6 horas. El instalador no se ha probado todavía en una Raspberry Pi real.

## Cómo elige los pases

- No pisa las observaciones ya programadas en la estación.
- Si dos pases se solapan, gana el de mayor prioridad y después el de mayor elevación.
- Descarta los pases de menos de 180 s, el mínimo que admite SatNOGS.
- La aplicación de Windows planifica como máximo a 48 h y omite por defecto los transmisores marcados como infractores de frecuencia. El script no aplica estas dos reglas.

Los transmisores y los TLE vienen de SatNOGS DB, con CelesTrak como alternativa para los TLE.
