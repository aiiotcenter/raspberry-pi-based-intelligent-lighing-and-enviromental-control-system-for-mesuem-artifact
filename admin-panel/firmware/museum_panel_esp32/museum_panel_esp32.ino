/*
  Smart Museum Showcase - ESP32 (admin panel version, USB + Wi-Fi)

  Reads the real sensors on the model, runs the lamp on its own and sends one
  JSON line per second to the panel:
    - over USB (Serial, 115200) when the cable is plugged into the computer
    - over Wi-Fi (UDP) when it is on the phone hotspot, e.g. on a powerbank
  The panel finds the ESP32 by itself, so IP addresses never need to be typed.
  The ESP32 keeps running in automatic mode even when no panel is listening.

  Wiring (unchanged since 8 December):
    LED  (with 220 ohm resistor)  -> G25
    PIR  HC-SR501 OUT             -> G26   (VCC -> V5, GND -> blue rail)
    LDR  module SIG/AO            -> G34   (VCC -> red rail, GND -> blue rail)
    DHT22 DATA                    -> G27   (VCC -> red rail, GND -> blue rail)

  Library: "DHT sensor library" (Adafruit) - already installed. WiFi is built in.
  Board: "ESP32 Dev Module" (esp32 by Espressif, version 3.x)
*/

#include <DHT.h>
#include <WiFi.h>
#include <WiFiUdp.h>

// ---------------- Wi-Fi (phone hotspot). ESP32 only sees 2.4 GHz networks.
// WIFI_NAME and WIFI_PASSWORD live in secrets.h, which is not committed.
// Copy secrets.example.h to secrets.h and fill in your hotspot name and password.
#include "secrets.h"
const uint16_t DATA_PORT    = 4210;   // ESP32 -> panel (measurements)
const uint16_t COMMAND_PORT = 4211;   // panel -> ESP32 (commands and "PANEL" hello)

// ---------------- pins
const int LED_PIN = 25;
const int PIR_PIN = 26;
const int LDR_PIN = 34;
const int DHT_PIN = 27;

#define DHT_TYPE DHT22
DHT dht(DHT_PIN, DHT_TYPE);

// ---------------- settings (can be changed from the panel)
int dimBrightness  = 10;            // lamp % when nobody is there
int fullBrightness = 100;           // lamp % when a visitor is present
unsigned long holdMs = 10000;       // how long the lamp stays up after motion
int lightLimit     = 100;           // dim the lamp if LDR light % goes above this (100 = off)
unsigned long pirFilterMs = 300;    // PIR must stay HIGH this long to count as motion

// ---------------- state
int lamp = 10;                      // current brightness %
int manual = -1;                    // -1 = automatic, 0..100 = set from the panel
unsigned long lastMotion = 0;
unsigned long pirHighSince = 0;
unsigned long lastReading = 0;
unsigned long lastSend = 0;
float temperature = NAN, humidity = NAN;
bool dhtError = false;
String serialLine = "";

WiFiUDP udp;
bool udpStarted = false;
IPAddress panelIp;                  // learned from the panel's "PANEL" hello
unsigned long panelSeen = 0;

void writeLamp(int pct) {
  pct = constrain(pct, 0, 100);
  ledcWrite(LED_PIN, map(pct, 0, 100, 0, 255));   // esp32 core 3.x
}

int lightPercent(int raw) {
  // In the 8 December test the raw value went up with more light. If it is reversed, use "100 - ".
  return map(raw, 0, 4095, 0, 100);
}

void numberField(char* buf, size_t size, const char* name, float value) {
  if (isnan(value)) snprintf(buf, size, "\"%s\":null,", name);
  else snprintf(buf, size, "\"%s\":%.1f,", name, value);
}

// returns true if the command was understood
bool handleCommand(String k) {
  k.trim();
  if (k.length() == 0) return false;
  String up = k; up.toUpperCase();

  if (up == "PANEL") {               // hello from the panel, not a command
    return false;
  } else if (up == "AUTO") {
    manual = -1;
  } else if (up.startsWith("LAMP ")) {
    manual = constrain(k.substring(5).toInt(), 0, 100);
  } else if (up.startsWith("SET ")) {
    // e.g. SET DIM 10 | SET FULL 100 | SET HOLD 10 | SET LIMIT 80 | SET FILTER 300
    String rest = up.substring(4);
    int space = rest.indexOf(' ');
    if (space < 0) { Serial.println("{\"error\":\"bad SET format\"}"); return false; }
    String name = rest.substring(0, space);
    long value = rest.substring(space + 1).toInt();
    if (name == "DIM")          dimBrightness = constrain(value, 0, 100);
    else if (name == "FULL")    fullBrightness = constrain(value, 0, 100);
    else if (name == "HOLD")    holdMs = (unsigned long)constrain(value, 1, 3600) * 1000UL;
    else if (name == "LIMIT")   lightLimit = constrain(value, 0, 100);
    else if (name == "FILTER")  pirFilterMs = (unsigned long)constrain(value, 0, 5000);
    else { Serial.println("{\"error\":\"unknown setting\"}"); return false; }
  } else if (up == "STATUS") {
    lastSend = 0;
    return true;
  } else {
    Serial.println("{\"error\":\"unknown command\"}");
    return false;
  }
  Serial.print("{\"ok\":\""); Serial.print(k); Serial.println("\"}");
  return true;
}

void handleWifi() {
  if (WiFi.status() != WL_CONNECTED) { udpStarted = false; return; }
  if (!udpStarted) {
    udp.begin(COMMAND_PORT);
    udpStarted = true;
    Serial.print("{\"wifi_connected\":\""); Serial.print(WiFi.localIP()); Serial.println("\"}");
  }
  int size = udp.parsePacket();
  while (size > 0) {
    char buf[96];
    int n = udp.read(buf, sizeof(buf) - 1);
    buf[max(n, 0)] = 0;
    String msg(buf);
    msg.trim();
    // any packet from the panel tells us where the panel is
    panelIp = udp.remoteIP();
    panelSeen = millis();
    handleCommand(msg);
    size = udp.parsePacket();
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(PIR_PIN, INPUT_PULLDOWN);   // a loose wire must not read as random HIGH
  analogSetPinAttenuation(LDR_PIN, ADC_11db);
  dht.begin();
  ledcAttach(LED_PIN, 5000, 8);       // 5 kHz, 8-bit PWM
  writeLamp(lamp);

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_NAME, WIFI_PASSWORD);   // does not block: the lamp works even without Wi-Fi
  Serial.println("{\"started\":1}");
}

void loop() {
  unsigned long now = millis();

  // 0) commands from USB (line by line) and from Wi-Fi
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') { handleCommand(serialLine); serialLine = ""; }
    else if (serialLine.length() < 80) serialLine += c;
  }
  handleWifi();

  // 1) motion (filtered): PIR must stay HIGH for pirFilterMs to count
  bool pirRaw = digitalRead(PIR_PIN) == HIGH;
  if (!pirRaw) pirHighSince = 0;
  else if (pirHighSince == 0) pirHighSince = now | 1;
  bool motion = pirRaw && (now - pirHighSince) >= pirFilterMs;
  if (motion) lastMotion = now;
  bool visitor = lastMotion != 0 && (now - lastMotion) < holdMs;

  // 2) light
  int raw = analogRead(LDR_PIN);      // 0..4095
  int light = lightPercent(raw);

  // 3) target brightness
  int target;
  if (manual >= 0) {
    target = manual;
  } else {
    target = visitor ? fullBrightness : dimBrightness;
    if (light > lightLimit) target = max(0, min(target, lamp - 1));
  }

  // 4) smooth fade (one step every 30 ms)
  if (lamp < target) lamp++;
  else if (lamp > target) lamp--;
  writeLamp(lamp);

  // 5) DHT22 can be read at most every 2 seconds
  if (now - lastReading >= 2000 || lastReading == 0) {
    lastReading = now;
    float t = dht.readTemperature();
    float h = dht.readHumidity();
    dhtError = isnan(t) || isnan(h);
    if (!isnan(t)) temperature = t;
    if (!isnan(h)) humidity = h;
  }

  // 6) one JSON line per second, to USB and Wi-Fi
  if (now - lastSend >= 1000 || lastSend == 0) {
    lastSend = now;
    char tBuf[32], hBuf[32], line[400];
    numberField(tBuf, sizeof(tBuf), "temperature", temperature);
    numberField(hBuf, sizeof(hBuf), "humidity", humidity);
    bool wifiOk = WiFi.status() == WL_CONNECTED;
    snprintf(line, sizeof(line),
             "{%s%s\"dht_error\":%d,\"ldr_raw\":%d,\"light\":%d,\"pir\":%d,\"pir_raw\":%d,\"visitor\":%d,"
             "\"lamp\":%d,\"target\":%d,\"mode\":\"%s\",\"dim\":%d,\"full\":%d,"
             "\"hold\":%lu,\"limit\":%d,\"uptime\":%lu,\"wifi\":%d,\"rssi\":%d}",
             tBuf, hBuf, dhtError ? 1 : 0, raw, light, motion ? 1 : 0, pirRaw ? 1 : 0, visitor ? 1 : 0,
             lamp, target, manual >= 0 ? "manual" : "auto", dimBrightness, fullBrightness,
             holdMs / 1000UL, lightLimit, now / 1000UL, wifiOk ? 1 : 0, wifiOk ? (int)WiFi.RSSI() : 0);
    Serial.println(line);

    if (wifiOk && udpStarted) {
      // to the panel directly if we know it, otherwise to everyone on the hotspot
      bool panelKnown = panelSeen != 0 && (now - panelSeen) < 15000;
      udp.beginPacket(panelKnown ? panelIp : WiFi.broadcastIP(), DATA_PORT);
      udp.print(line);
      udp.endPacket();
    }
  }

  delay(30);
}
