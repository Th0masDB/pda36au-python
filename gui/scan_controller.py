import sys
import time
import threading
import csv
import io
from collections import deque
from contextlib import suppress
from pathlib import Path

import numpy as np


# ---------------------------------------------------------
# Hoofdmap toevoegen aan Python-pad
# ---------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(ROOT))

from config import I2C_BUS, DAC_ADDRESS

# ---------------------------------------------------------
# Simulatie of echte hardware
# ---------------------------------------------------------

SIMULATIE = "--sim" in sys.argv or "--simulatie" in sys.argv
PDA_CONNECTED = "--PDACon" in sys.argv


if SIMULATIE and not PDA_CONNECTED:
    # DAC en PDA simuleren
    from simulation import SMBus, i2c_msg, PDA36AU

elif SIMULATIE and PDA_CONNECTED:
    # DAC simuleren, echte PDA gebruiken
    from simulation import SMBus, i2c_msg
    from pda36au import PDA36AU

else:
    # Echte DAC en echte PDA
    from smbus2 import SMBus, i2c_msg
    from pda36au import PDA36AU


GAIN_DB_OPTIONS = tuple(range(0, 71, 10))
LIVE_AVERAGE_WINDOWS = (0.5, 1, 2, 5, 10, 30, 60)
DEFAULT_LIVE_AVERAGE_WINDOW = 1
current_gain_db = None
gain_busy = False


# ---------------------------------------------------------
# Gegevens van de huidige scan
# ---------------------------------------------------------

punten = []
scan_y_unit = None
scan_settings = None
scan_gain_db = None
scan_background = {"value": None, "sigma": None, "y_unit": "", "settings": None, "gain_db": None,
                   "status": "Geen achtergrondscan", "points": 0}

status = "Gereed"
running = False
error = ""

lock = threading.Lock()
dac_lock = threading.Lock()
stop_event = threading.Event()
live_stop_event = threading.Event()
live_running = False
live_status = "Gereed"
live_error = ""
live_block = {"block": None, "data": [], "analog_data": [],
              "x_unit": "sample", "y_unit": "", "gain_db": None, "sequence": 0}
live_average_history = deque()
background = {"value": None, "sigma": None, "y_unit": "", "target": 0, "blocks": 0,
              "gain_db": None, "sum": 0.0, "samples": 0, "status": "Geen achtergrondmeting"}


def configure_gain(gain_db: int | None = None) -> int | None:
    """Lees de actieve PDA-gain uit en stel die desgewenst eerst in."""
    global current_gain_db, gain_busy
    if gain_db is not None and (type(gain_db) is not int or gain_db not in GAIN_DB_OPTIONS):
        raise ValueError("Kies een PDA-gain van 0 tot 70 dB in stappen van 10 dB.")

    with lock:
        if running or live_running:
            raise RuntimeError("Stop eerst de scan en de live PDA-meting.")
        if gain_busy:
            raise RuntimeError("Wacht tot de PDA-gain is uitgelezen of ingesteld.")
        gain_busy = True

    actual = None
    try:
        with PDA36AU() as pda:
            if gain_db is not None:
                pda.set_gain_db(gain_db)
            actual = pda.get_gain_db()
    except Exception as exc:
        action = "uitlezen" if gain_db is None else "instellen"
        raise RuntimeError(f"Fout bij het {action} van de PDA-gain ({exc})") from exc
    finally:
        with lock:
            current_gain_db = actual
            gain_busy = False

    if gain_db is not None and actual != gain_db:
        readback = "een onbekende gain" if actual is None else f"{actual} dB"
        raise RuntimeError(f"De PDA geeft {readback} terug bij een gevraagde gain van {gain_db} dB.")
    return actual


def start_background(aantal_blokken=1):
    """Meet de achtergrond zelfstandig of via de al actieve live uitlezing."""
    global live_running, live_status, live_error
    aantal_blokken = int(aantal_blokken)
    if not 1 <= aantal_blokken <= 100:
        raise ValueError("Kies 1 tot 100 achtergrondblokken.")
    with lock:
        if running or gain_busy or (live_running and live_stop_event.is_set()):
            return False
        if background["target"]:
            return False
        background.update(target=aantal_blokken, blocks=0, sum=0.0, samples=0, mean=0.0, m2=0.0,
                          status="Achtergrond meten...")
        standalone = not live_running
        if standalone:
            live_stop_event.clear()
            live_average_history.clear()
            live_running = True
            live_status = "PDA verbinden voor achtergrondmeting..."
            live_error = ""
    if standalone:
        threading.Thread(target=_read_live, kwargs={"background_only": True}, daemon=True).start()
    return True


def clear_background():
    with lock:
        background.update(value=None, sigma=None, y_unit="", gain_db=None, target=0, blocks=0,
                          sum=0.0, samples=0, status="Geen achtergrondmeting")


def _finite_sample_stats(values):
    finite = np.isfinite(values)
    return float(np.sum(values, where=finite, dtype=np.float64)), int(np.count_nonzero(finite))


def publish_live_block(block, *, update_scan_unit=False):
    """Bewaar het nieuwste meetblok en houd de blokstatistieken bij."""
    global scan_y_unit

    measured_at = time.monotonic()
    unit = getattr(block, "y_unit", "gesimuleerd")
    detector_sum, detector_count = _finite_sample_stats(block.detector)
    analog_sum, analog_count = _finite_sample_stats(block.analog)
    with lock:
        if unit != live_block["y_unit"] or current_gain_db != live_block["gain_db"]:
            live_average_history.clear()
        live_average_history.append((measured_at, detector_sum, detector_count, analog_sum, analog_count))
        cutoff = measured_at - LIVE_AVERAGE_WINDOWS[-1]
        while live_average_history[0][0] < cutoff:
            live_average_history.popleft()
        live_block.update(block=block, data=None, analog_data=None,
                          x_unit=getattr(block, "x_unit", "sample"),
                          y_unit=unit, gain_db=current_gain_db,
                          sequence=live_block["sequence"] + 1)
        if update_scan_unit:
            scan_y_unit = unit
        if background["target"]:
            if background["blocks"] and unit != background["measurement_unit"]:
                background.update(target=0, status="Achtergrondmeting afgebroken: eenheid gewijzigd")
                return
            values = np.asarray(block.detector)
            finite = values[np.isfinite(values)]
            # Combineer blokstatistieken stabiel, zonder alle samples te bewaren.
            if finite.size:
                block_mean = float(np.mean(finite))
                delta = block_mean - background["mean"]
                count = background["samples"] + finite.size
                background["m2"] += (float(np.sum((finite - block_mean) ** 2))
                                     + delta ** 2 * background["samples"] * finite.size / count)
                background["mean"] += delta * finite.size / count
            background["measurement_unit"] = unit
            background["sum"] += float(np.sum(finite))
            background["samples"] += int(finite.size)
            background["blocks"] += 1
            background["status"] = f'Achtergrond meten: {background["blocks"]}/{background["target"]} blokken'
            if background["blocks"] >= background["target"]:
                if background["samples"]:
                    background["value"] = background["sum"] / background["samples"]
                    background["sigma"] = (float(np.sqrt(max(0.0, background["m2"])
                                                          / (background["samples"] - 1)))
                                           if background["samples"] > 1 else None)
                    background["y_unit"] = unit
                    background["gain_db"] = current_gain_db
                    background["status"] = f'Achtergrond gemeten ({background["blocks"]} blokken)'
                else:
                    background["status"] = "Achtergrondmeting mislukt: geen geldige samples"
                background["target"] = 0


def start_live():
    """Start PDA-uitlezing zonder de DAC te openen of te wijzigen."""
    global live_running, live_status, live_error
    with lock:
        if running or live_running or gain_busy:
            return False
        live_stop_event.clear()
        live_average_history.clear()
        live_running = True
        live_status = "PDA verbinden..."
        live_error = ""
    threading.Thread(target=_read_live, daemon=True).start()
    return True


def _read_live(background_only=False):
    global live_running, live_status, live_error, current_gain_db
    try:
        with PDA36AU() as pda:
            gain = pda.get_gain_db()
            with lock:
                current_gain_db = gain
            pda.start_continuous(free_run=True)
            try:
                with lock:
                    live_status = "Achtergrond meten" if background_only else "Live meten"
                while not live_stop_event.is_set():
                    with lock:
                        measuring_background = bool(background["target"])
                        if background_only and not measuring_background:
                            live_stop_event.set()
                            break
                    block = pda.read_block(timeout=1.0, latest=not measuring_background)
                    if live_stop_event.is_set():
                        break
                    publish_live_block(block)
                    if not measuring_background:
                        live_stop_event.wait(0.05)
            finally:
                pda.stop_continuous()
        with lock:
            live_status = "Gestopt"
    except Exception as exc:
        with lock:
            live_error = f"{type(exc).__name__}: {exc}"
            live_status = "Fout tijdens live meting"
    finally:
        with lock:
            live_running = False
            if background["target"]:
                background.update(target=0, status="Achtergrondmeting afgebroken")


def stop_live():
    live_stop_event.set()


def _format_live_samples(values, x):
    values = np.asarray(values)
    if x is None:
        x = np.arange(len(values), dtype=float)

    length = min(len(x), len(values))
    values = values[:length]
    samples = np.column_stack((x[:length], values)).astype(float, copy=False).tolist()
    for index in np.flatnonzero(~np.isfinite(values)):
        samples[index][1] = None
    return samples


def _live_averages(window_seconds):
    if not live_average_history:
        return None, None

    # Gebruik het nieuwste meetblok als eindpunt zodat de waarden na stoppen zichtbaar blijven.
    cutoff = live_average_history[-1][0] - window_seconds
    detector_sum = analog_sum = 0.0
    detector_count = analog_count = 0
    for entry in reversed(live_average_history):
        measured_at, detector_total, detector_samples, analog_total, analog_samples = entry
        if measured_at < cutoff:
            break
        detector_sum += detector_total
        detector_count += detector_samples
        analog_sum += analog_total
        analog_count += analog_samples

    detector_average = detector_sum / detector_count if detector_count else None
    analog_average = analog_sum / analog_count if analog_count else None
    return detector_average, analog_average


def get_live_data(average_window=DEFAULT_LIVE_AVERAGE_WINDOW):
    with lock:
        detector_average, analog_average = _live_averages(average_window)
        snapshot = {**live_block, "running": live_running, "scanning": running,
                    "status": "Scannen (live PDA-data)" if running else live_status,
                    "error": live_error, "current_gain_db": current_gain_db, "gain_busy": gain_busy,
                    "detector_average": detector_average, "analog_average": analog_average,
                    "background": {key: background[key] for key in
                                   ("value", "sigma", "y_unit", "gain_db", "target", "status")}}

    block = snapshot.pop("block")
    if snapshot["data"] is None:
        x = getattr(block, "x", None)
        samples = {"data": _format_live_samples(block.detector, x),
                   "analog_data": _format_live_samples(block.analog, x)}
        snapshot.update(samples)
        with lock:
            if live_block["sequence"] == snapshot["sequence"]:
                live_block.update(samples)
    return snapshot


# ---------------------------------------------------------
# DAC instellen
# ---------------------------------------------------------

def set_dac(bus, value):
    """Zet de DAC op een waarde tussen 0 en 4095."""

    value = max(0, min(4095, value))

    byte1 = (value >> 8) & 0x0F
    byte2 = value & 0xFF

    msg = i2c_msg.write(
        DAC_ADDRESS,
        [byte1, byte2],
    )

    bus.i2c_rdwr(msg)


def set_manual_dac(value):
    """Schrijf een DAC-waarde buiten een scan, ook tijdens live uitlezen."""
    if not isinstance(value, (int, float)) or not 0 <= value <= 4095 or value != int(value):
        raise ValueError("Voer een gehele DAC-waarde van 0 tot 4095 in.")
    code = int(value)

    with dac_lock:
        with lock:
            if running:
                raise RuntimeError("Stop eerst de scan om de DAC handmatig in te stellen.")
        try:
            with SMBus() as bus:
                bus.open(I2C_BUS)
                set_dac(bus, code)
        except OSError as exc:
            raise RuntimeError("DAC niet bereikbaar. Controleer de I²C-bus en aansluiting.") from exc
    return code


# ---------------------------------------------------------
# PDA meten
# ---------------------------------------------------------

def meet_gemiddelde(pda, aantal_blokken, update_scan_unit=True):
    """Bereken het detector- en DAC-gemiddelde uit dezelfde PDA-blokken."""
    detector_total = 0.0
    feedback_total = 0.0
    samples = 0

    for _ in range(aantal_blokken):
        if stop_event.is_set():
            break

        block = pda.read_block()
        publish_live_block(block, update_scan_unit=update_scan_unit)
        detector = np.asarray(block.detector)
        feedback = np.asarray(block.analog)
        detector_total += float(detector.sum(dtype=np.float64))
        feedback_total += float(feedback.sum(dtype=np.float64))
        samples += detector.size

    if not samples:
        return float("nan"), float("nan")
    return detector_total / samples, feedback_total / samples


# ---------------------------------------------------------
# Cavity scan
# ---------------------------------------------------------

def scan_cavity(
    step=50,
    delay=0.001,
    aantal_blokken=1,
    achtergrond=False,
):
    """Voer één volledige cavity scan uit."""

    global status
    global running
    global error
    global scan_y_unit, scan_settings, scan_gain_db, current_gain_db

    settings = (int(step), float(delay), int(aantal_blokken))
    if not 1 <= step <= 4095 or delay < 0 or not 1 <= aantal_blokken <= 100:
        raise ValueError("Ongeldige scaninstellingen")
    background_points = []

    # Laat een handmatige DAC-instelling voltooien voordat een scan start.
    with dac_lock, lock:

        if running or live_running or gain_busy:
            return

        if not achtergrond:
            punten.clear()
            scan_y_unit = None
            scan_settings = settings
            scan_gain_db = None
        else:
            scan_background.update(status="Achtergrond scannen...", points=0)

        live_average_history.clear()
        status = "Achtergrond scannen..." if achtergrond else "Scannen..."
        running = True
        error = ""

    stop_event.clear()

    bus = None

    try:
        # I2C-bus openen
        bus = SMBus(I2C_BUS)

        # PDA openen
        with PDA36AU() as pda:

            gain = pda.get_gain_db()
            with lock:
                current_gain_db = gain
                if not achtergrond:
                    scan_gain_db = gain

            # Continuous mode één keer starten
            pda.start_continuous()

            try:
                # DAC van 0 tot 4095
                for dac_value in range(
                    0,
                    4096,
                    step,
                ):

                    # Stopknop controleren
                    if stop_event.is_set():

                        with lock:
                            status = "Scan gestopt"

                        break

                    # DAC instellen
                    set_dac(
                        bus,
                        dac_value,
                    )

                    # Eventueel wachten
                    if delay > 0:
                        time.sleep(delay)

                    # Detector en DAC-feedback meten
                    detector, feedback = meet_gemiddelde(
                        pda,
                        aantal_blokken, update_scan_unit=not achtergrond,
                    )

                    # Meetpunt opslaan
                    with lock:

                        if achtergrond:
                            background_points.append(detector)
                            scan_background["points"] = len(background_points)
                        else:
                            punten.append([float(dac_value), detector, feedback])

            except BaseException:
                with suppress(Exception):
                    set_dac(bus, 0)
                raise

            pda.stop_continuous()
            set_dac(bus, 0)

        # Alleen "klaar" melden wanneer
        # de scan niet handmatig gestopt is
        if not stop_event.is_set():

            with lock:

                status = "Scan klaar" if gain is None else f"Scan klaar - gain {gain} dB"
                if achtergrond:
                    values = np.asarray(background_points)
                    values = values[np.isfinite(values)]
                    if values.size >= 2:
                        scan_background.update(value=float(np.mean(values)),
                                               sigma=float(np.std(values, ddof=1)),
                                               y_unit=live_block["y_unit"], settings=settings, gain_db=gain,
                                               status="Achtergrondscan klaar")
                        status = "Achtergrondscan klaar"
                    else:
                        scan_background["status"] = "Achtergrondscan mislukt: minder dan twee geldige punten"
                        status = scan_background["status"]

    except Exception as exc:

        with lock:

            error = (
                f"{type(exc).__name__}: {exc}"
            )

            status = "Fout tijdens scan"

        # Bij een fout proberen de DAC
        # alsnog terug naar nul te zetten
        if bus is not None:

            try:
                set_dac(
                    bus,
                    0,
                )

            except Exception:
                pass

    finally:

        # I2C-bus sluiten
        if bus is not None:

            close = getattr(
                bus,
                "close",
                None,
            )

            if callable(close):

                try:
                    close()

                except Exception:
                    pass

        with lock:
            if achtergrond and (stop_event.is_set() or error):
                scan_background["status"] = "Achtergrondscan afgebroken; vorige referentie behouden"
            running = False

        stop_event.clear()


# ---------------------------------------------------------
# Functies voor de GUI
# ---------------------------------------------------------

def clear_scan_background():
    with lock:
        if running:
            return False
        scan_background.update(value=None, sigma=None, y_unit="", settings=None, gain_db=None,
                               status="Geen achtergrondscan", points=0)
    return True


def get_status():
    """
    Geef alleen kleine statusinformatie terug.

    De meetpunten worden hier NIET gekopieerd.
    Daardoor blijft dit snel.
    """

    with lock:
        displayed_gain = current_gain_db if scan_settings is None else scan_gain_db
        background_compatible = (
            (scan_settings is None or scan_settings == scan_background["settings"])
            and displayed_gain == scan_background["gain_db"]
        )
        return {
            "status": status,
            "running": running,
            "live_running": live_running,
            "current_gain_db": current_gain_db,
            "gain_busy": gain_busy,
            "error": error,
            "aantal_punten": len(punten),
            "y_unit": scan_y_unit,
            "background": dict(scan_background),
            "settings": scan_settings,
            "background_compatible": background_compatible,
        }


def get_points(*, include_feedback=False):
    """
    Geef de detectorpunten terug, desgewenst met DAC-feedback erbij.

    Deze functie gebruiken we alleen wanneer
    de grafiek echt bijgewerkt moet worden.
    """

    with lock:

        return list(punten) if include_feedback else [point[:2] for point in punten]


def export_scan_csv():
    """Exporteer een consistente momentopname, ook bij een lopende scan."""
    with lock:
        rows = [list(point) for point in punten]
        unit = scan_y_unit or ""
        baseline = (scan_background["value"]
                    if scan_background["y_unit"] == unit
                    and scan_background["gain_db"] == scan_gain_db
                    and scan_background["settings"] == scan_settings else None)
        sigma = scan_background["sigma"] if baseline is not None else None
        lower = baseline - 2 * sigma if sigma is not None else ""
        upper = baseline + 2 * sigma if sigma is not None else ""
    if not rows:
        raise ValueError("Er zijn nog geen scanmeetpunten om te exporteren.")
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["dac_waarde", "detectorsignaal", "eenheid", "baseline",
                     "sigma", "baseline_min_2sigma", "baseline_plus_2sigma", "dac_feedback"])
    for dac, signal, feedback in rows:
        writer.writerow([dac, signal if np.isfinite(signal) else "", unit,
                         baseline if baseline is not None else "",
                         sigma if sigma is not None else "", lower, upper,
                         feedback if np.isfinite(feedback) else ""])
    return output.getvalue().encode("utf-8-sig")


def stop_scan():
    """Vraag de scan om te stoppen."""

    stop_event.set()
