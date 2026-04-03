from flask import Flask, request, jsonify, render_template
import serial
import serial.tools.list_ports
import threading
import time
import json
from collections import deque
from pathlib import Path

app = Flask(__name__)

CONFIG_FILE = Path('ui_config.json')
MAX_LOG = 500
SERIAL_TIMEOUT = 0.10
RADIO_IDS = ['vhf', 'uhf']

DEFAULT_CONFIG = {
    'radio_port': '',
    'rf_port': '',
    'radio_baud': 115200,
    'rf_baud': 115200,
    'presets': ['CQ CQ DE IVAN', 'TEST TEST', 'SOS', 'DE IVAN K'],
    'radios': {
        'vhf': {'wpm': 15, 'tone': 700, 'text': 'CQ CQ DE IVAN', 'ptt': False, 'busy': False},
        'uhf': {'wpm': 15, 'tone': 700, 'text': 'CQ CQ DE IVAN', 'ptt': False, 'busy': False},
    },
}

config_lock = threading.Lock()
serial_lock = threading.Lock()
log_lock = threading.Lock()

radio_ser = None
rf_ser = None
radio_reader_thread = None
rf_reader_thread = None
radio_reader_running = False
rf_reader_running = False
logs = deque(maxlen=MAX_LOG)

state = {
    'radio': {'connected': False, 'port': '', 'baud': 115200, 'active_radio': None},
    'rf': {'connected': False, 'port': '', 'baud': 115200, 'raw': 0, 'smooth': 0, 'peak': 0, 'age_s': None, 'present': False, 'last_ts': 0.0},
    'radios': {
        'vhf': {'ptt': False, 'busy': False, 'wpm': 15, 'tone': 700, 'text': 'CQ CQ DE IVAN'},
        'uhf': {'ptt': False, 'busy': False, 'wpm': 15, 'tone': 700, 'text': 'CQ CQ DE IVAN'},
    },
}


def log(msg: str):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line)
    with log_lock:
        logs.append(line)


def clamp_int(value, default, min_value, max_value):
    try:
        n = int(value)
    except Exception:
        return default
    return max(min_value, min(max_value, n))


def normalize_text(text: str) -> str:
    return str(text).strip().replace('|', '/')


def deep_copy_default():
    return json.loads(json.dumps(DEFAULT_CONFIG))


def load_config():
    if not CONFIG_FILE.exists():
        cfg = deep_copy_default()
        save_config(cfg)
        return cfg
    try:
        return {**deep_copy_default(), **json.loads(CONFIG_FILE.read_text(encoding='utf-8'))}
    except Exception:
        return deep_copy_default()


def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding='utf-8')


cfg = load_config()
state['radio']['port'] = cfg.get('radio_port', '')
state['radio']['baud'] = cfg.get('radio_baud', 115200)
state['rf']['port'] = cfg.get('rf_port', '')
state['rf']['baud'] = cfg.get('rf_baud', 115200)
for rid in RADIO_IDS:
    state['radios'][rid]['wpm'] = clamp_int(cfg.get('radios', {}).get(rid, {}).get('wpm', 15), 15, 5, 60)
    state['radios'][rid]['tone'] = clamp_int(cfg.get('radios', {}).get(rid, {}).get('tone', 700), 700, 200, 2000)
    state['radios'][rid]['text'] = cfg.get('radios', {}).get(rid, {}).get('text', 'CQ CQ DE IVAN')


def list_ports():
    out = []
    for p in serial.tools.list_ports.comports():
        out.append({'device': p.device, 'description': p.description or '', 'hwid': p.hwid or ''})
    return out


def guess_ports():
    ports = list_ports()
    radio_guess = cfg.get('radio_port', '')
    rf_guess = cfg.get('rf_port', '')
    # crude but useful. Humans love randomness in /dev names.
    acm = [p['device'] for p in ports if 'ttyACM' in p['device']]
    usb = [p['device'] for p in ports if 'ttyUSB' in p['device']]
    if not radio_guess:
        radio_guess = acm[0] if acm else (usb[0] if usb else '')
    if not rf_guess:
        candidates = [p for p in acm + usb if p != radio_guess]
        rf_guess = candidates[0] if candidates else ''
    return {'radio_port': radio_guess, 'rf_port': rf_guess, 'ports': ports}


def update_radio_config(radio, *, text=None, wpm=None, tone=None):
    with config_lock:
        if text is not None:
            cfg['radios'][radio]['text'] = str(text).strip()
            state['radios'][radio]['text'] = str(text).strip()
        if wpm is not None:
            wpm = clamp_int(wpm, 15, 5, 60)
            cfg['radios'][radio]['wpm'] = wpm
            state['radios'][radio]['wpm'] = wpm
        if tone is not None:
            tone = clamp_int(tone, 700, 200, 2000)
            cfg['radios'][radio]['tone'] = tone
            state['radios'][radio]['tone'] = tone
        save_config(cfg)


def send_radio_line(line: str):
    global radio_ser
    if not state['radio']['connected'] or radio_ser is None or not radio_ser.is_open:
        raise RuntimeError('Arduino de radio no conectado')
    payload = (line.strip() + '\n').encode('utf-8')
    with serial_lock:
        radio_ser.write(payload)
        radio_ser.flush()
    log(f'RADIO TX {line}')


def parse_radio_line(line: str):
    line = line.strip()
    if not line:
        return
    log(f'RADIO RX {line}')
    parts = line.split('|')
    head = parts[0].upper()
    if head in ('DUAL', 'READY', 'BOOT'):
        return
    if head in ('VHF', 'UHF'):
        radio = head.lower()
        if len(parts) >= 2:
            code = parts[1].upper()
            if code == 'PTT' and len(parts) >= 3:
                state['radios'][radio]['ptt'] = (parts[2].upper() == 'ON')
            elif code in ('TX_BEGIN', 'SEND_PARSED'):
                state['radio']['active_radio'] = radio
                state['radios'][radio]['busy'] = True
            elif code in ('TX_END', 'TX_ABORT', 'STOPPED'):
                state['radios'][radio]['busy'] = False
                if state['radio']['active_radio'] == radio:
                    state['radio']['active_radio'] = None
            elif code == 'STATUS':
                for part in parts[2:]:
                    if '=' not in part:
                        continue
                    k, v = part.split('=', 1)
                    k = k.upper()
                    if k == 'PTT':
                        state['radios'][radio]['ptt'] = (v == '1')
                    elif k == 'TEXT':
                        state['radios'][radio]['text'] = v
                    elif k == 'WPM':
                        state['radios'][radio]['wpm'] = clamp_int(v, state['radios'][radio]['wpm'], 5, 60)
                    elif k == 'TONE':
                        state['radios'][radio]['tone'] = clamp_int(v, state['radios'][radio]['tone'], 200, 2000)
        return


def parse_rf_line(line: str):
    line = line.strip()
    if not line:
        return
    log(f'RF RX {line}')
    raw = smooth = peak = None
    if line.startswith('RF|'):
        for part in line.split('|')[1:]:
            if '=' not in part:
                continue
            k, v = part.split('=', 1)
            k = k.upper()
            if k == 'RAW':
                raw = clamp_int(v, 0, 0, 1023)
            elif k == 'SMOOTH':
                smooth = clamp_int(v, 0, 0, 1023)
            elif k == 'PEAK':
                peak = clamp_int(v, 0, 0, 1023)
    else:
        # legacy detector lines: raw=12 smooth=9
        for token in line.replace(',', ' ').split():
            if token.startswith('raw='):
                raw = clamp_int(token.split('=', 1)[1], 0, 0, 1023)
            elif token.startswith('smooth='):
                smooth = clamp_int(token.split('=', 1)[1], 0, 0, 1023)
            elif token.startswith('peak='):
                peak = clamp_int(token.split('=', 1)[1], 0, 0, 1023)
    if raw is None and smooth is None and peak is None:
        return
    if raw is not None:
        state['rf']['raw'] = raw
    if smooth is not None:
        state['rf']['smooth'] = smooth
    if peak is not None:
        state['rf']['peak'] = peak
    else:
        state['rf']['peak'] = max(state['rf']['peak'], state['rf']['smooth'])
    state['rf']['last_ts'] = time.time()
    state['rf']['present'] = True


def radio_reader_loop():
    global radio_reader_running, radio_ser
    while radio_reader_running:
        try:
            if radio_ser is None or not radio_ser.is_open:
                time.sleep(0.2)
                continue
            raw = radio_ser.readline()
            if not raw:
                continue
            line = raw.decode('utf-8', errors='replace').strip()
            parse_radio_line(line)
        except Exception as e:
            log(f'ERR radio reader: {e}')
            time.sleep(0.3)


def rf_reader_loop():
    global rf_reader_running, rf_ser
    while rf_reader_running:
        try:
            if rf_ser is None or not rf_ser.is_open:
                time.sleep(0.2)
                continue
            raw = rf_ser.readline()
            if not raw:
                continue
            line = raw.decode('utf-8', errors='replace').strip()
            parse_rf_line(line)
        except Exception as e:
            log(f'ERR rf reader: {e}')
            time.sleep(0.3)


def start_radio_reader():
    global radio_reader_running, radio_reader_thread
    if radio_reader_running:
        return
    radio_reader_running = True
    radio_reader_thread = threading.Thread(target=radio_reader_loop, daemon=True)
    radio_reader_thread.start()


def stop_radio_reader():
    global radio_reader_running
    radio_reader_running = False


def start_rf_reader():
    global rf_reader_running, rf_reader_thread
    if rf_reader_running:
        return
    rf_reader_running = True
    rf_reader_thread = threading.Thread(target=rf_reader_loop, daemon=True)
    rf_reader_thread.start()


def stop_rf_reader():
    global rf_reader_running
    rf_reader_running = False


def connect_radio_serial(port: str, baud: int):
    global radio_ser
    if not port:
        raise RuntimeError('Elegí puerto de radio')
    disconnect_radio_serial()
    log(f'Conectando RADIO a {port} @ {baud}...')
    radio_ser = serial.Serial(port, baud, timeout=SERIAL_TIMEOUT)
    time.sleep(2.0)
    state['radio']['connected'] = True
    state['radio']['port'] = port
    state['radio']['baud'] = baud
    cfg['radio_port'] = port
    cfg['radio_baud'] = baud
    save_config(cfg)
    start_radio_reader()
    try:
        send_radio_line('STATUS')
    except Exception:
        pass


def disconnect_radio_serial():
    global radio_ser
    stop_radio_reader()
    try:
        if radio_ser is not None and radio_ser.is_open:
            try:
                send_radio_line('PTT|VHF|OFF')
                send_radio_line('PTT|UHF|OFF')
            except Exception:
                pass
            radio_ser.close()
    except Exception:
        pass
    radio_ser = None
    state['radio']['connected'] = False
    state['radio']['active_radio'] = None
    for rid in RADIO_IDS:
        state['radios'][rid]['ptt'] = False
        state['radios'][rid]['busy'] = False


def connect_rf_serial(port: str, baud: int):
    global rf_ser
    if not port:
        raise RuntimeError('Elegí puerto RF')
    disconnect_rf_serial()
    log(f'Conectando RF a {port} @ {baud}...')
    rf_ser = serial.Serial(port, baud, timeout=SERIAL_TIMEOUT)
    time.sleep(2.0)
    state['rf']['connected'] = True
    state['rf']['port'] = port
    state['rf']['baud'] = baud
    cfg['rf_port'] = port
    cfg['rf_baud'] = baud
    save_config(cfg)
    start_rf_reader()


def disconnect_rf_serial():
    global rf_ser
    stop_rf_reader()
    try:
        if rf_ser is not None and rf_ser.is_open:
            rf_ser.close()
    except Exception:
        pass
    rf_ser = None
    state['rf']['connected'] = False
    state['rf']['present'] = False
    state['rf']['age_s'] = None


def refresh_ages():
    if state['rf']['last_ts']:
        state['rf']['age_s'] = round(max(0.0, time.time() - state['rf']['last_ts']), 3)
        if state['rf']['age_s'] > 3.0:
            state['rf']['present'] = False
    else:
        state['rf']['age_s'] = None
        state['rf']['present'] = False


@app.route('/')
def index():
    return render_template('index.html', config=cfg)


@app.route('/api/ports')
def api_ports():
    guess = guess_ports()
    return jsonify({'ok': True, **guess})


@app.route('/api/connect_all', methods=['POST'])
def api_connect_all():
    data = request.get_json(force=True, silent=True) or {}
    radio_port = str(data.get('radio_port', '')).strip() or guess_ports()['radio_port']
    rf_port = str(data.get('rf_port', '')).strip() or guess_ports()['rf_port']
    radio_baud = clamp_int(data.get('radio_baud', 115200), 115200, 1200, 2000000)
    rf_baud = clamp_int(data.get('rf_baud', 115200), 115200, 1200, 2000000)
    results = {}
    try:
        if radio_port:
            connect_radio_serial(radio_port, radio_baud)
            results['radio'] = True
    except Exception as e:
        results['radio_error'] = str(e)
    try:
        if rf_port:
            connect_rf_serial(rf_port, rf_baud)
            results['rf'] = True
    except Exception as e:
        results['rf_error'] = str(e)
    ok = bool(results.get('radio') or results.get('rf'))
    return jsonify({'ok': ok, **results})


@app.route('/api/connect_radio', methods=['POST'])
def api_connect_radio():
    data = request.get_json(force=True, silent=True) or {}
    connect_radio_serial(str(data.get('port', '')).strip(), clamp_int(data.get('baud', 115200), 115200, 1200, 2000000))
    return jsonify({'ok': True})


@app.route('/api/connect_rf', methods=['POST'])
def api_connect_rf():
    data = request.get_json(force=True, silent=True) or {}
    connect_rf_serial(str(data.get('port', '')).strip(), clamp_int(data.get('baud', 115200), 115200, 1200, 2000000))
    return jsonify({'ok': True})


@app.route('/api/disconnect_radio', methods=['POST'])
def api_disconnect_radio():
    disconnect_radio_serial()
    return jsonify({'ok': True})


@app.route('/api/disconnect_rf', methods=['POST'])
def api_disconnect_rf():
    disconnect_rf_serial()
    return jsonify({'ok': True})


@app.route('/api/status')
def api_status():
    refresh_ages()
    try:
        if state['radio']['connected']:
            send_radio_line('STATUS')
    except Exception as e:
        log(f'ERR STATUS poll: {e}')
    return jsonify({'ok': True, 'radio': state['radio'], 'rf': state['rf'], 'radios': state['radios']})


@app.route('/api/send', methods=['POST'])
def api_send():
    data = request.get_json(force=True, silent=True) or {}
    radio = str(data.get('radio', '')).strip().lower()
    text = str(data.get('text', '')).strip()
    wpm = clamp_int(data.get('wpm', 15), 15, 5, 60)
    tone = clamp_int(data.get('tone', 700), 700, 200, 2000)
    if radio not in RADIO_IDS:
        return jsonify({'ok': False, 'error': 'radio inválida'}), 400
    if not text:
        return jsonify({'ok': False, 'error': 'texto vacío'}), 400
    update_radio_config(radio, text=text, wpm=wpm, tone=tone)
    send_radio_line(f'SEND|{radio.upper()}|{wpm}|{tone}|{normalize_text(text)}')
    return jsonify({'ok': True})


@app.route('/api/stop', methods=['POST'])
def api_stop():
    data = request.get_json(force=True, silent=True) or {}
    radio = str(data.get('radio', '')).strip().lower()
    if radio not in RADIO_IDS:
        return jsonify({'ok': False, 'error': 'radio inválida'}), 400
    send_radio_line(f'STOP|{radio.upper()}')
    return jsonify({'ok': True})


@app.route('/api/ptt', methods=['POST'])
def api_ptt():
    data = request.get_json(force=True, silent=True) or {}
    radio = str(data.get('radio', '')).strip().lower()
    mode = str(data.get('state', '')).strip().upper()
    if radio not in RADIO_IDS:
        return jsonify({'ok': False, 'error': 'radio inválida'}), 400
    if mode not in ('ON', 'OFF'):
        return jsonify({'ok': False, 'error': 'state inválido'}), 400
    send_radio_line(f'PTT|{radio.upper()}|{mode}')
    return jsonify({'ok': True})


@app.route('/api/log')
def api_log():
    with log_lock:
        return jsonify({'ok': True, 'log': list(logs)})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
