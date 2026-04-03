# Dual Morse + RF (2 Arduinos)

## Arquitectura

- **Arduino radio**: controla PTT/audio morse para VHF/UHF.
- **Arduino RF**: detector dedicado en `A0`.
- **PC**: corre un solo `app.py` en puerto `5000`.
- **UI**: una sola página, un solo estado, menos circo.

## Pinout Arduino RADIO

- VHF PTT = `D6`
- VHF AUDIO = `D7`
- UHF PTT = `D8`
- UHF AUDIO = `D9`

## Pinout Arduino RF

- Detector RF = `A0`

## Instalar

```bash
pip install flask pyserial
python3 app.py
```

Abrir en navegador:

```text
http://localhost:5000
```

## Flujo

1. Cargar `radio_controller.ino` al Arduino conectado a radios.
2. Cargar `rf_detector.ino` al Arduino detector.
3. Enchufar ambos por USB.
4. Abrir la UI y conectar cada puerto por separado.

## Endpoints principales

- `GET /api/ports`
- `GET /api/status`
- `POST /api/connect_radio`
- `POST /api/connect_rf`
- `POST /api/disconnect_radio`
- `POST /api/disconnect_rf`
- `POST /api/send`
- `POST /api/stop`
- `POST /api/ptt`

## Notas

- El vumetro RF es **general**, no separado por banda, porque el detector sigue siendo una sola entrada.
- El backend acepta también el formato viejo del detector: `raw=12 smooth=9`.
- Si los puertos cambian, la UI refresca la lista cada 5 segundos. La informática sigue siendo adorablemente primitiva.
