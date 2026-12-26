"""Live Arduino USB -> MQTT publisher, or MQTT -> InfluxDB collector.

Run each mode in a separate process. Only the publisher opens the USB port.
No simulated measurements are generated.
"""
import argparse
import csv
import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt
import serial
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / '.env')
TOPIC = os.getenv('MQTT_TOPIC', 'freenove/light/raw')
LOG = logging.getLogger('sensor')

def parse_reading(raw):
    value = int(raw.strip())
    if not 0 <= value <= 1023:
        raise ValueError('ADC reading outside 0–1023')
    return value

def mqtt_connection(name, on_message=None):
    connected = threading.Event()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=name)
    def on_connect(client, userdata, flags, reason, properties):
        if not reason.is_failure:
            if on_message:
                client.subscribe(TOPIC, qos=1)
            connected.set()
            LOG.info('MQTT connected: %s',name)
    client.on_connect = on_connect
    if on_message:
        client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=10)
    client.connect(os.getenv('MQTT_HOST', '127.0.0.1'), int(os.getenv('MQTT_PORT', '1883')), 30)
    client.loop_start()
    if not connected.wait(10):
        client.loop_stop()
        raise RuntimeError('MQTT connection timeout')
    return client

def publish(port):
    client = mqtt_connection('freenove-usb-publisher')
    try:
        while True:
            try:
                with serial.Serial(port,115200,timeout=1) as board:
                    LOG.info('USB connected: %s at 115200 baud',port)
                    time.sleep(2)  # UNO resets when the port opens.
                    board.reset_input_buffer()
                    samples = 0
                    last_status = time.monotonic()
                    last_sample = time.monotonic()
                    warned = False
                    while True:
                        raw = board.readline(64)
                        if not raw:
                            if time.monotonic()-last_sample > 5 and not warned:
                                LOG.warning('No sensor readings for 5 seconds')
                                warned = True
                            continue
                        try:
                            value = parse_reading(raw)
                        except ValueError:
                            LOG.warning('Ignored malformed serial line: %r',raw)
                            continue
                        last_sample = time.monotonic()
                        warned = False
                        payload = {'raw':value,'timestamp':datetime.now(timezone.utc).isoformat(),
                                   'device':'freenove-v4.1','port':port,'source':'physical_usb'}
                        result = client.publish(TOPIC,json.dumps(payload),qos=1,retain=False)
                        if result.rc != mqtt.MQTT_ERR_SUCCESS:
                            LOG.warning('MQTT unavailable; reading was not published')
                        samples += 1
                        if time.monotonic()-last_status >= 5:
                            LOG.info('Published %d physical readings; latest=%d',samples,value)
                            last_status = time.monotonic()
            except serial.SerialException as error:
                LOG.warning('USB unavailable: %s; retrying in 3 seconds',error)
                time.sleep(3)
    finally:
        client.disconnect()
        client.loop_stop()

def collect():
    token = os.getenv('INFLUXDB_WRITE_TOKEN')
    if not token:
        raise ValueError('Set INFLUXDB_WRITE_TOKEN in your local .env file')
    pending = queue.Queue(maxsize=10000)
    def on_message(client, userdata, message):
        try:
            reading = json.loads(message.payload)
            value = parse_reading(str(reading['raw']))
            timestamp = datetime.fromisoformat(reading['timestamp'])
            if timestamp.tzinfo is None or reading['source'] != 'physical_usb':
                raise ValueError('Missing physical source or UTC offset')
            pending.put_nowait((value,timestamp))
        except (ValueError,KeyError,TypeError,queue.Full):
            LOG.exception('Rejected MQTT measurement')
    client = mqtt_connection('freenove-influx-collector',on_message)
    data_dir = ROOT/'data'
    data_dir.mkdir(exist_ok=True)
    csv_path = data_dir / ('light_'+datetime.now().strftime('%Y%m%d_%H%M%S')+'.csv')
    LOG.info('CSV: %s',csv_path)
    try:
        with InfluxDBClient(url=os.getenv('INFLUXDB_URL', 'http://127.0.0.1:8086'), token=token, org=os.getenv('INFLUXDB_ORG', 'Freenove')) as database, csv_path.open('x',newline='') as csv_file:
            writer = database.write_api(write_options=SYNCHRONOUS)
            csv_writer = csv.writer(csv_file)
            csv_writer.writerow(['timestamp_utc','raw_adc','source'])
            count = 0
            while True:
                value,timestamp = pending.get()
                csv_writer.writerow([timestamp.isoformat(),value,'physical_usb'])
                csv_file.flush()
                point = Point('light').tag('device','freenove-v4.1').field('raw',value).time(timestamp,WritePrecision.NS)
                stored = False
                for attempt in range(3):
                    try:
                        writer.write(bucket=os.getenv('INFLUXDB_BUCKET', 'light_readings'),record=point)
                        stored = True
                        break
                    except Exception:
                        LOG.exception('Database write failed; sample is saved in CSV')
                        time.sleep(1)
                if not stored:
                    LOG.error('Database retries exhausted; retained in CSV only')
                    continue
                count += 1
                if count % 50 == 0:
                    LOG.info('Stored %d physical readings; latest=%d',count,value)
    finally:
        client.disconnect()
        client.loop_stop()

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['publisher','collector'])
    parser.add_argument('--port',default=os.getenv('SERIAL_PORT', 'COM5'))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    try:
        publish(args.port) if args.mode == 'publisher' else collect()
    except KeyboardInterrupt:
        LOG.info('Stopped')
