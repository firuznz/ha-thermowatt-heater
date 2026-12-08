import sys, json, time, uuid, os, requests, threading, datetime
from zoneinfo import ZoneInfo
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

# --- CONFIGURATION ---
# Credentials come from the environment (run.sh) so they don't show up in the process list.
# argv is still accepted for running the script by hand.
EMAIL = os.getenv("TW_EMAIL") or (sys.argv[1] if len(sys.argv) > 1 else None)
PASSWORD = os.getenv("TW_PASSWORD") or (sys.argv[2] if len(sys.argv) > 2 else None)
CONFIG_FILE = "/data/thermowatt_config.json" if os.path.exists("/data") else "thermowatt_config.json"
MQTT_HOST = os.getenv("MQTT_HOST", "core-mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", 1883))
MQTT_USER = os.getenv("MQTT_USER")
MQTT_PASS = os.getenv("MQTT_PASSWORD")
ELEMENT_WATTS = int(os.getenv("ELEMENT_WATTS", "3000"))
AVAIL_TOPIC = "thermowatt/bridge/availability"
FAILS_BEFORE_OFFLINE = 3
REFRESH_MIN_GAP = 60  # seconds between manual refreshes
KNOWN_CMDS = {"9": "Manual", "3": "Eco", "17": "Auto", "65": "Holiday", "16": "Off"}


def _today():
    """Local date for the daily request counter. HA passes its time zone to add-ons as TZ."""
    try:
        return datetime.datetime.now(ZoneInfo(os.getenv("TZ") or "UTC")).date().isoformat()
    except Exception:
        return datetime.date.today().isoformat()
class MyThermowattBridge:
    API_KEY = "YVjArWssxKH631jv1dnnWOTr6gijsSAGz7rQJ4hJoUNRffxYvbQaMbePBEZalena"
    BASE_URL = "https://myapp-connectivity.com/api/v1"
    POLL_INTERVAL = max(60, int(os.getenv("POLL_INTERVAL", "300")))  # seconds; cloud has a daily request quota
    STATUS_LOG_INTERVAL = 300  # 5 minutes

    def __init__(self):
        self.config = self._load_config()
        # Create a SINGLE session instance - this preserves cookies from AWS load balancers
        self.session = requests.Session()
        self.mqtt_client = mqtt.Client(CallbackAPIVersion.VERSION2)
        if MQTT_USER: self.mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)
        
        # Polling state
        self.poll_count = 0
        self.success_count = 0
        self.error_count = 0
        self.last_status_log_time = time.time()
        self.rate_limit_backoff = 0  # 0 = no backoff, 1 = 20s, 2 = 40s, 3+ = 60s
        self.current_poll_interval = self.POLL_INTERVAL
        # Extra state
        self.wake = threading.Event()
        self.last_refresh = 0
        self.consecutive_failures = 0
        self.available = None
        # Daily request counter survives restarts (kept in the config file)
        self.req_day = self.config.get("req_day") or _today()
        self.req_count = self.config.get("req_count", 0) if self.req_day == _today() else 0
        self.dev_state = {}  # serial -> {'t': last poll time, 'heating': bool}
        self.unknown_cmds = set()  # mode codes already warned about
        # The polling loop and MQTT commands (paho's thread) share one HTTP session whose
        # headers are rewritten on every request - only one request at a time
        self.lock = threading.RLock()
        # MQTT last will: entities go unavailable if the bridge dies
        self.mqtt_client.will_set(AVAIL_TOPIC, 'offline', retain=True)

    def _load_config(self):
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
                if 'devices' not in config:
                    config['devices'] = {}
                return config
        return {"device_uuid": str(uuid.uuid4()), "access_token": None, "refresh_token": None, "devices": {}}

    def _save_config(self):
        self.config["req_day"], self.config["req_count"] = self.req_day, self.req_count
        with open(CONFIG_FILE, 'w') as f: json.dump(self.config, f)

    def _reset_headers(self):
        """Reset headers like their ResetHeaders() - keeps Authorization, removes others, then adds app/platform/version/lang"""
        # Keep Authorization if it exists
        auth_header = self.session.headers.get("Authorization")
        
        # Clear all headers
        self.session.headers.clear()
        
        # Restore Authorization if it was there
        if auth_header:
            self.session.headers["Authorization"] = auth_header
        
        # Add required headers (exactly like their C# code)
        self.session.headers.update({
            "app": "MyThermowatt",
            "platform": "iOS",
            "version": "3.14",
            "lang": "en"
        })

    def _count_request(self):
        today = _today()
        if today != self.req_day:
            self.req_day, self.req_count = today, 0
        self.req_count += 1

    def _update_auth(self, access, refresh):
        self.config.update({"access_token": access, "refresh_token": refresh})
        self.session.headers["Authorization"] = f"Bearer {access}"
        self._save_config()

    # TLS certificates are verified (requests' default). The API's certificate is a normal
    # Amazon-issued one; turning verification off would expose the login to anyone on the path.
    HTTP_TIMEOUT = 30  # seconds - a hung request must not freeze polling (and hold the lock)

    def login(self):
        """Login using the SAME session instance to preserve cookies"""
        with self.lock:
            self._reset_headers()
            self.session.headers["x-api-key"] = self.API_KEY

            payload = {"username": EMAIL, "password": PASSWORD, "device_id": self.config["device_uuid"]}
            self._count_request()
            r = self.session.post(f"{self.BASE_URL}/login", json=payload, timeout=self.HTTP_TIMEOUT)
            r.raise_for_status()
            res = r.json()['result']
            self._update_auth(res['accessToken'], res['refreshToken'])

    def refresh_session(self):
        """Refresh token using the SAME session instance"""
        with self.lock:
            self._reset_headers()
            self.session.headers["x-api-key"] = self.API_KEY

            payload = {"username": EMAIL, "refreshToken": self.config["refresh_token"]}
            self._count_request()
            r = self.session.post(f"{self.BASE_URL}/refresh", json=payload, timeout=self.HTTP_TIMEOUT)
            if r.status_code == 200:
                res = r.json()['result']
                self._update_auth(res['accessToken'], res['refreshToken'])
                return True
            return False

    def request(self, method, endpoint, serial=None, **kwargs):
        """Make request using the SAME session instance - preserves cookies"""
        with self.lock:
            self._reset_headers()

            url = f"{self.BASE_URL}{endpoint}"
            if serial:
                self.session.headers["seriale"] = serial

            self._count_request()
            resp = self.session.request(method, url, timeout=self.HTTP_TIMEOUT, **kwargs)

            # Handle 401 - try refresh
            if resp.status_code == 401:
                if self.refresh_session():
                    # Retry with refreshed token
                    self._reset_headers()
                    if serial:
                        self.session.headers["seriale"] = serial
                    self._count_request()
                    resp = self.session.request(method, url, timeout=self.HTTP_TIMEOUT, **kwargs)

            return resp

    def command(self, method, endpoint, serial, **kwargs):
        """Send a command and say whether the cloud accepted it (2xx)."""
        try:
            resp = self.request(method, endpoint, serial=serial, **kwargs)
        except requests.RequestException as e:
            print(f"[CMD] {endpoint} failed for {serial}: {e}")
            return False
        if resp.ok:
            return True
        print(f"[CMD] {endpoint} rejected for {serial}: HTTP {resp.status_code} {resp.text[:200]}")
        return False

    def publish_discovery(self, serial, name):
        # Water Heater entity
        topic = f"homeassistant/water_heater/{serial}/config"
        payload = {
            "unique_id": f"thermowatt_{serial}_v314",
            # name None: the entity takes the device name, e.g. "Hot Water"
            "name": None,
            "temp_unit": "C", 
            "min_temp": 50,
            "max_temp": 70,
            "availability_topic": AVAIL_TOPIC,
            "optimistic": True,  
            "current_temperature_topic": f"P/{serial}/STATUS",
            "current_temperature_template": "{{ value_json.result.T_Avg | default(0) | float }}",
            "temperature_state_topic": f"P/{serial}/STATUS",
            "temperature_state_template": "{{ value_json.result.T_SetPoint | default(0) | float }}",
            "temperature_command_topic": f"P/{serial}/CMD/TEMP",
            "mode_state_topic": f"P/{serial}/STATUS",
            "mode_state_template": (
                "{% set cmd = value_json.result.Cmd | default(0) | int %}"
                "{% if cmd == 9 %}Manual"
                "{% elif cmd == 3 %}Eco"
                "{% elif cmd == 17 %}Auto"
                "{% elif cmd == 65 %}Holiday"
                "{% elif cmd == 16 %}Off"
                # Unknown code: not one of `modes`, so HA keeps the last mode and logs it,
                # instead of claiming "Off". The bridge log names the code too.
                "{% else %}Unknown ({{ cmd }}){% endif %}"
            ),
            "mode_command_topic": f"P/{serial}/CMD/MODE",
            "modes": ["Off", "Eco", "Manual", "Auto", "Holiday"],
            "json_attributes_topic": f"P/{serial}/STATUS",
            "json_attributes_template": "{{ value_json.result | tojson }}",
            "device": {"identifiers": [f"tw_{serial}"], "manufacturer": "Thermowatt", "name": name}
        }
        self.mqtt_client.publish(topic, json.dumps(payload), retain=True)
        
        # Binary Sensor for Heating Status (flame icon indicator)
        heating_topic = f"homeassistant/binary_sensor/{serial}/heating/config"
        heating_payload = {
            "unique_id": f"thermowatt_{serial}_heating",
            "name": "Heating",
            "state_topic": f"P/{serial}/STATUS",
            "value_template": "{{ 'true' if (value_json.result.WaterHeaterSts | int(0)) % 2 == 1 else 'false' }}",
            "device_class": "heat",
            "availability_topic": AVAIL_TOPIC,
            "payload_on": "true",
            "payload_off": "false",
            "icon": "mdi:fire",
            "device": {
                "identifiers": [f"tw_{serial}"],
                "manufacturer": "Thermowatt",
                "name": name
            }
        }
        self.mqtt_client.publish(heating_topic, json.dumps(heating_payload), retain=True)
        self._publish_extra_discovery(serial, name)

    def _publish_extra_discovery(self, serial, name):
        device = {"identifiers": [f"tw_{serial}"], "manufacturer": "Thermowatt", "name": name}
        bridge_topic = f"P/{serial}/BRIDGE"
        sensors = {
            "power": {"name": "Power", "state_topic": bridge_topic,
                      "value_template": "{{ value_json.power_w }}", "unit_of_measurement": "W",
                      "device_class": "power", "state_class": "measurement"},
            "energy": {"name": "Energy", "state_topic": bridge_topic,
                       "value_template": "{{ value_json.energy_kwh }}", "unit_of_measurement": "kWh",
                       "device_class": "energy", "state_class": "total_increasing",
                       "suggested_display_precision": 2},
            "tank_temperature": {"name": "Tank temperature", "state_topic": f"P/{serial}/STATUS",
                       "value_template": "{{ value_json.result.T_Avg | float(0) }}", "unit_of_measurement": "°C",
                       "device_class": "temperature", "state_class": "measurement"},
            "api_requests_today": {"name": "API requests today", "state_topic": bridge_topic,
                       "value_template": "{{ value_json.requests_today }}", "state_class": "total_increasing",
                       "entity_category": "diagnostic", "icon": "mdi:cloud-sync"},
            # Raw WaterHeaterSts bit field, to help decode bits we don't know yet (e.g. 64)
            "status_code": {"name": "Status code", "state_topic": f"P/{serial}/STATUS",
                       "value_template": "{{ value_json.result.WaterHeaterSts | int(0) }}",
                       "entity_category": "diagnostic", "icon": "mdi:numeric"},
        }
        for key, cfg in sensors.items():
            cfg.update({"unique_id": f"thermowatt_{serial}_{key}", "device": device})
            if key != "api_requests_today":
                cfg["availability_topic"] = AVAIL_TOPIC
            self.mqtt_client.publish(f"homeassistant/sensor/{serial}/{key}/config", json.dumps(cfg), retain=True)
        # On when the heater reports any error code; the codes are its attributes
        problem = {"name": "Problem", "unique_id": f"thermowatt_{serial}_problem",
                   "state_topic": f"P/{serial}/STATUS", "device_class": "problem",
                   "value_template": "{{ 'ON' if (value_json.result.VolatileErrors | int(0)) != 0 "
                                     "or (value_json.result.NonVolatileErrors | int(0)) != 0 else 'OFF' }}",
                   "json_attributes_topic": f"P/{serial}/STATUS",
                   "json_attributes_template": "{{ {'volatile_errors': value_json.result.VolatileErrors, "
                                               "'non_volatile_errors': value_json.result.NonVolatileErrors} | tojson }}",
                   "availability_topic": AVAIL_TOPIC, "entity_category": "diagnostic", "device": device}
        self.mqtt_client.publish(f"homeassistant/binary_sensor/{serial}/problem/config", json.dumps(problem), retain=True)
        # Anti-legionella (antibacterial) cycle: bit 3 (8) of WaterHeaterSts. Seen as 41 = 32 + 8 + 1
        # while the tank was taken to ~67 C for about 2 h; normal heating is 33. Jinja has no
        # bitwise operators, hence // and %.
        antibac = {"name": "Antibacterial cycle", "unique_id": f"thermowatt_{serial}_antibacterial",
                   "state_topic": f"P/{serial}/STATUS", "icon": "mdi:bacteria-outline",
                   "value_template": "{{ 'ON' if (value_json.result.WaterHeaterSts | int(0)) // 8 % 2 == 1 else 'OFF' }}",
                   "availability_topic": AVAIL_TOPIC, "device": device}
        self.mqtt_client.publish(f"homeassistant/binary_sensor/{serial}/antibacterial/config", json.dumps(antibac), retain=True)
        button = {"name": "Refresh", "unique_id": f"thermowatt_{serial}_refresh",
                  "command_topic": f"P/{serial}/CMD/REFRESH", "payload_press": "PRESS",
                  "icon": "mdi:refresh", "device": device}
        self.mqtt_client.publish(f"homeassistant/button/{serial}/refresh/config", json.dumps(button), retain=True)

    def _set_available(self, ok):
        if ok != self.available:
            self.available = ok
            self.mqtt_client.publish(AVAIL_TOPIC, 'online' if ok else 'offline', retain=True)

    def _update_energy(self, serial, heating):
        """Trapezoid estimate: element is either fully on (ELEMENT_WATTS) or off."""
        now = time.time()
        dev = self.config['devices'].setdefault(serial, {})
        prev = self.dev_state.get(serial)
        if prev is not None:
            # cap the gap so a long outage can't add a huge made-up chunk
            dt = min(now - prev['t'], self.current_poll_interval + 60)
            on_fraction = (int(prev['heating']) + int(heating)) / 2
            dev['energy_kwh'] = dev.get('energy_kwh', 0.0) + ELEMENT_WATTS * on_fraction * dt / 3_600_000
        self.dev_state[serial] = {'t': now, 'heating': heating}
        self._publish_bridge(serial)

    def _publish_bridge(self, serial):
        dev = self.config['devices'].get(serial, {})
        heating = self.dev_state.get(serial, {}).get('heating', False)
        self.mqtt_client.publish(f"P/{serial}/BRIDGE", json.dumps({
            "power_w": ELEMENT_WATTS if heating else 0,
            "energy_kwh": round(dev.get('energy_kwh', 0.0), 4),
            "requests_today": self.req_count,
        }), retain=True)

    def on_mqtt_message(self, client, userdata, msg):
        """Local HA -> REST API (Commands)"""
        try:
            payload = msg.payload.decode()
            parts = msg.topic.split('/')
            if len(parts) < 2:
                return
            sn = parts[1]
            
            device_config = self.config.get('devices', {}).get(sn, {})
            if not device_config:
                print(f"⚠️  Unknown device serial: {sn}")
                return
            
            if f"P/{sn}/CMD/REFRESH" in msg.topic:
                if time.time() - self.last_refresh >= REFRESH_MIN_GAP:
                    self.last_refresh = time.time()
                    print(f"[CMD] Manual refresh requested for {sn}")
                    self.wake.set()
                else:
                    print("[CMD] Refresh ignored (pressed again within 60s)")
                return

            current_fav = device_config.get("last_setpoint", 60)
            plain = {"headers": {"Content-Type": "text/plain"}, "data": ""}

            # Each command: (endpoint, request kwargs, status fields to show straight away).
            # HA is only updated if the cloud accepted the command; otherwise it re-polls,
            # so HA shows the real state instead of the one that was asked for.
            if f"P/{sn}/CMD/TEMP" in msg.topic:
                temp = int(float(payload))
                print(f"[CMD] Setting Temperature to {temp}C for {sn}...")
                cmd = ("/manual", {"json": {"T_SetPoint": temp}}, {"T_SetPoint": str(temp)})
            elif f"P/{sn}/CMD/MODE" in msg.topic:
                print(f"[CMD] Setting Mode to {payload} for {sn}...")
                if payload == "Holiday":
                    until = (datetime.datetime.now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
                    print(f"[CMD] Holiday until {until}")
                cmd = {
                    "Manual": ("/manual", {"json": {"T_SetPoint": current_fav}}, {"Cmd": "9", "T_SetPoint": str(current_fav)}),
                    "Eco": ("/eco", plain, {"Cmd": "3"}),
                    "Auto": ("/auto", plain, {"Cmd": "17"}),
                    "Holiday": ("/holiday", {"json": {"end_date": until}}, {"Cmd": "65"}) if payload == "Holiday" else None,
                    "Off": ("/off", plain, {"Cmd": "16"}),
                }.get(payload)
                if cmd is None:
                    print(f"[CMD] Unknown mode '{payload}' - ignored")
                    return
            else:
                return

            endpoint, kwargs, overrides = cmd
            if self.command("POST", endpoint, sn, **kwargs):
                print(f"[CMD] OK: {endpoint} for {sn}")
                if "TEMP" in msg.topic:
                    device_config["last_setpoint"] = int(overrides["T_SetPoint"])
                    self.config['devices'][sn] = device_config
                self._inject_fake_status(sn, overrides)
            else:
                self.wake.set()  # re-poll now so HA drops the optimistic value
            self._save_config()
        except Exception as e:
            print(f"MQTT Cmd Error: {e}")

    def _inject_fake_status(self, serial, overrides):
        """Immediately updates HA state to prevent flipping while cloud syncs"""
        try:
            r = self.request("GET", "/status", serial=serial)
            r.raise_for_status()
            status = r.json()
            mqtt_status = status.get('result', {})
            for k, v in overrides.items():
                mqtt_status[k] = str(v)
            # Compute and add heating status (bit 0 of WaterHeaterSts)
            water_heater_sts = int(mqtt_status.get('WaterHeaterSts', 0))
            mqtt_status['heating'] = (water_heater_sts & 1) != 0
            # Publish the full response format (with 'result' wrapper) to match HA templates
            self.mqtt_client.publish(f"P/{serial}/STATUS", json.dumps(status), retain=True)
        except Exception as e:
            print(f"⚠️  Status injection failed for {serial}: {e}")

    def poll_status(self, serial):
        """Poll status for a device - returns (success, status_code)"""
        try:
            r = self.request("GET", "/status", serial=serial)
            status_code = r.status_code
            
            if status_code == 200:
                # Parse JSON and add computed heating status
                status_data = r.json()
                if 'result' in status_data:
                    water_heater_sts = int(status_data['result'].get('WaterHeaterSts', 0))
                    # Heating is active if bit 0 is set (matches manufacturer's app logic)
                    status_data['result']['heating'] = (water_heater_sts & 1) != 0
                    self._update_energy(serial, status_data['result']['heating'])
                    cmd = str(status_data['result'].get('Cmd', ''))
                    if cmd not in KNOWN_CMDS and cmd not in self.unknown_cmds:
                        self.unknown_cmds.add(cmd)
                        print(f"⚠️  Unknown mode code Cmd={cmd} for {serial} - HA keeps showing the last known mode")
                
                # Publish to MQTT with computed field
                self.mqtt_client.publish(f"P/{serial}/STATUS", json.dumps(status_data), retain=True)
                return (True, status_code)
            else:
                # Return status code for handling in main loop
                return (False, status_code)
        except Exception as e:
            print(f"Poll error for {serial}: {e}")
            return (False, None)

    def log_status_summary(self):
        """Log polling statistics every 5 minutes"""
        elapsed = time.time() - self.last_status_log_time
        if elapsed >= self.STATUS_LOG_INTERVAL:
            print(f"[STATUS] Polled {self.poll_count} times, got {self.success_count} x 200, {self.error_count} errors")
            self.poll_count = 0
            self.success_count = 0
            self.error_count = 0
            self.last_status_log_time = time.time()

    def run(self):
        print("--- BOOT SEQUENCE START ---")
        
        # 1. Credentials Check
        if not EMAIL or not PASSWORD:
            print("FAILED: Step 1 - Missing EMAIL/PASSWORD in addon config.")
            sys.exit(1)
        print("OK: Step 1 - Credentials present.")

        # 2 & 3. MQTT Check
        try:
            self.mqtt_client.connect(MQTT_HOST, MQTT_PORT, 60)
            print("OK: Step 2 & 3 - Connected and authenticated with local MQTT.")
        except Exception as e:
            print(f"FAILED: Step 2/3 - MQTT Connection Error: {e}")
            sys.exit(1)

        # 4. Backend Login (using the SAME session that will be used for polling)
        try:
            self.login()
            print("OK: Step 4 - Logged in to Thermowatt backend.")
        except Exception as e:
            print(f"FAILED: Step 4 - Backend authentication failed: {e}")
            sys.exit(1)

        # 5. Discover Heaters
        try:
            r = self.request("GET", "/user-info")
            devices = r.json().get('result', {}).get('termostati', [])
            if not devices: raise Exception("Zero devices returned")
            
            if 'devices' not in self.config:
                self.config['devices'] = {}
            
            print(f"OK: Step 5 - Found {len(devices)} thermostats.")
            
            for dev in devices:
                serial = dev['seriale']
                name = dev.get('nome', 'Boiler')
                
                if serial not in self.config['devices']:
                    self.config['devices'][serial] = {"name": name, "last_setpoint": 60}
                else:
                    self.config['devices'][serial]["name"] = name
                
                self.publish_discovery(serial, name)
                self.mqtt_client.subscribe(f"P/{serial}/CMD/#")
                print(f"🌉 Bridge active for: {name} ({serial})")
            
            self._save_config()
            
        except Exception as e:
            print(f"FAILED: Step 5 - Could not retrieve thermostat list: {e}")
            sys.exit(1)

        print("OK: Step 6 - Booted successfully.")
        
        # Setup local MQTT message handler for commands
        self.mqtt_client.on_message = self.on_mqtt_message
        self.mqtt_client.loop_start()
        
        print(f"OK: Step 7 - Starting polling loop (interval: {self.POLL_INTERVAL}s).")
        
        # Main polling loop
        while True:
            try:
                rate_limited = False
                
                # Poll all devices
                for serial in self.config.get('devices', {}).keys():
                    self.poll_count += 1
                    success, status_code = self.poll_status(serial)
                    
                    if success:
                        self.success_count += 1
                        self.consecutive_failures = 0
                        self._set_available(True)
                        # Reset backoff on success
                        if self.rate_limit_backoff > 0:
                            self.rate_limit_backoff = 0
                            self.current_poll_interval = self.POLL_INTERVAL
                    else:
                        self.error_count += 1
                        self.consecutive_failures += 1
                        if self.consecutive_failures >= FAILS_BEFORE_OFFLINE:
                            self._set_available(False)
                        if status_code == 429:
                            # Rate limited - implement exponential backoff
                            rate_limited = True
                            self.rate_limit_backoff += 1
                            # Daily quota hit: back off hard (double each time, up to 1 hour)
                            self.current_poll_interval = min(3600, max(self.POLL_INTERVAL, self.current_poll_interval) * 2)
                            print(f"[RATE LIMIT] 429 received, backing off to {self.current_poll_interval}s interval")
                            break  # Exit device loop, will sleep below
                        elif status_code is not None:
                            # Any other error - re-login
                            print(f"[ERROR] Got status {status_code}, re-logging in...")
                            try:
                                self.login()
                            except Exception as e:
                                print(f"[ERROR] Re-login failed: {e}")
                
                # Log status summary every 5 minutes
                self.log_status_summary()
                
                self._save_config()  # persists the energy total
                # Sleep for current interval; a Refresh button press wakes us early
                self.wake.wait(self.current_poll_interval)
                self.wake.clear()
                
            except KeyboardInterrupt:
                print("Stopping...")
                break
            except Exception as e:
                print(f"[ERROR] Polling loop error: {e}")
                # Try to re-login on any unexpected error
                try:
                    self.login()
                except Exception as e2:
                    print(f"[ERROR] Re-login failed: {e2}")
                time.sleep(self.current_poll_interval)
        
        self.mqtt_client.disconnect()

if __name__ == "__main__":
    bridge = MyThermowattBridge()
    bridge.run()
