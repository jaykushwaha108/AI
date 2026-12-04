/*
  ================================================================
   JARVIS ESP32 — PlatformIO AI Voice Assistant Client
  ================================================================
   Pinout (Exact as requested):
     - LED                : GPIO 18
     - OLED I2C SDA       : GPIO 21
     - OLED I2C SCL       : GPIO 22
     - I2S Mic (INMP441)  :
         * SCK (BCLK)     : GPIO 26
         * WS  (LRCLK)    : GPIO 25
         * SD  (DOUT)     : GPIO 32
         * L/R            : GND
     - I2S Amp (MAX98357A):
         * BCLK           : GPIO 14
         * LRCLK          : GPIO 27
         * DIN            : GPIO 33
     - Push to Talk Button: GPIO 19 (External button -> GND, INPUT_PULLUP)
         * Hold to Speak
     - WiFi Reset Button  : GPIO 23 (External button -> GND, INPUT_PULLUP)
         * Hold 5s to open WiFi Setup page

   Features:
     - 0.96" I2C OLED Display (SSD1306 128x64) Live Status
     - Auto Captive Portal (WiFiManager) with saved Server IP/Port
     - Full-duplex WebSocket audio streaming
     - AI IoT Smart LED control
  ================================================================
*/

#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <Wire.h>
#include <WebServer.h>
#include <DNSServer.h>
#include <ArduinoWebsockets.h>
#include <tiny_websockets/network/esp32/esp32_tcp.hpp>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <driver/i2s.h>
#include <memory>
#include <math.h>

using namespace websockets;

// SSL TcpClient for Render (wss:// on port 443) without hardcoded CA expiry issues
class InsecureSslTcpClient : public websockets::network::SecuredEsp32TcpClient {
public:
  InsecureSslTcpClient() {
    this->client.setInsecure();
  }
};

// ─────────────────── PIN DEFINITIONS ────────────────────────
#define LED_PIN       18    // Status / AI-controlled LED
#define BTN_PIN       23    // External WiFi Setup Button (Default HIGH, Press to GND 5s = Open WiFi Setup)
#define PTT_PIN       19    // External Push-to-Talk Button (Default HIGH, Press to GND = LOW)

// OLED Display (I2C — standard safe hardware I2C pins)
#define OLED_SDA      21
#define OLED_SCL      22
#define SCREEN_WIDTH 128
#define SCREEN_HEIGHT 64
#define OLED_RESET    -1

// I2S Microphone (INMP441)
#define I2S_MIC_PORT I2S_NUM_0
#define MIC_SCK       26
#define MIC_WS        25
#define MIC_DIN       32

// I2S Amplifier / Speaker (MAX98357A)
#define I2S_SPK_PORT I2S_NUM_1
#define SPK_SCK       14    // BCLK
#define SPK_WS        27    // LRCLK
#define SPK_DOUT      33    // DIN

// ─────────────────── AUDIO CONFIG ───────────────────────────
#define SAMPLE_RATE     16000
#define MIC_BUF_LEN     512     // Mono samples per WS packet (32ms)
#define AUDIO_RING_SIZE 61440   // 60 KB RAM ring buffer (~1.92s of 16kHz audio)
#define PREBUFFER_BYTES 20480   // Buffer 20 KB (~640ms) before starting speaker

// ─────────────────── CONFIG DEFAULTS ────────────────────────
#define AP_NAME        "Jarvis-Setup"
#define AP_PASS        "12345678"
#define SERVER_IP_MAX  64
#define RESET_HOLD_MS  5000   // Hold WiFi button (GPIO 23) 5 seconds -> Open WiFi Setup AP
#define MAX_RECORD_MS 15000   // Max PTT recording duration (15 seconds safety cap)

// ─────────────────── GLOBALS ────────────────────────────────
Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, OLED_RESET);
std::unique_ptr<WebsocketsClient> ws;
Preferences prefs;

bool wsConnected = false;
bool oledFound = false;
char serverIP[SERVER_IP_MAX] = "ai-wur3.onrender.com";
char serverPort[8]           = "443";
char serverToken[64]         = "";
unsigned long lastWsAttempt   = 0;
unsigned long lastWifiAttempt = 0;

enum State { IDLE, RECORDING, WAITING, PLAYING };
volatile State state = IDLE;
volatile bool aiLedState = false;
volatile int speakerVolume = 80;       // 0..100%
volatile uint16_t volumeScale = 183;   // 0..256 fixed-point perceptual gain

// Audio Jitter / Ring Buffer Globals (Dual-task safe)
portMUX_TYPE ringMux = portMUX_INITIALIZER_UNLOCKED;
SemaphoreHandle_t i2sSpkMutex = NULL;
static uint8_t audioRing[AUDIO_RING_SIZE];
volatile size_t ringHead = 0;
volatile size_t ringTail = 0;
volatile size_t ringCount = 0;
volatile bool playbackStarted = false;
volatile bool audioStreamEnded = false;
volatile bool oledReadyPending = false;
volatile uint32_t underrunCount = 0;

// Dedicated HTTP Music Stream state (pauses WS while playing so only 1 TLS socket is open)
volatile bool startHttpMusicPending = false;
char musicTitle[48] = "";
char musicPath[64]  = "/api/music/stream";

// ════════════════════════════════════════════════════════════
//  OLED DISPLAY HELPERS
// ════════════════════════════════════════════════════════════
void drawOledLine(int y, const char* text) {
  if (!text || strlen(text) == 0) return;
  char buf[22];
  strncpy(buf, text, 21);
  buf[21] = '\0';
  display.setCursor(0, y);
  display.print(buf);
}

void updateOled(const char* title, const char* line1 = "", const char* line2 = "", const char* line3 = "") {
  if (!oledFound) return;
  display.clearDisplay();

  // Header Bar
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(18, 2);
  display.print(F("JARVIS AI SYSTEM"));
  display.drawLine(0, 12, 127, 12, SSD1306_WHITE);

  // Content lines (clipped to 21 chars to prevent line overlap)
  drawOledLine(18, title);
  drawOledLine(30, line1);
  drawOledLine(42, line2);
  drawOledLine(54, line3);

  display.display();
}

void initOled() {
  Wire.begin(OLED_SDA, OLED_SCL);
  Wire.setClock(400000);
  if (display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    oledFound = true;
  } else if (display.begin(SSD1306_SWITCHCAPVCC, 0x3D)) {
    oledFound = true;
  }

  if (oledFound) {
    display.clearDisplay();
    display.setTextWrap(false);
    display.setTextSize(1);
    display.setTextColor(SSD1306_WHITE);
    updateOled("Booting...", "Initializing hardware", "Please wait...");
  } else {
    Serial.println(F("[OLED] Warning: Display not found on 0x3C or 0x3D!"));
  }
}

// ════════════════════════════════════════════════════════════
//  LED & SETTINGS HELPERS
//  (LED_PIN is strictly controlled ONLY by AI / Dashboard commands)
// ════════════════════════════════════════════════════════════
void ledSet(bool on) {
  aiLedState = on;
  digitalWrite(LED_PIN, on ? HIGH : LOW);
}

void normalizeServerConfig() {
  String host = String(serverIP);
  host.trim();
  bool isHttps = host.startsWith("https://") || host.startsWith("wss://");
  if (host.startsWith("https://")) host.remove(0, 8);
  else if (host.startsWith("http://")) host.remove(0, 7);
  else if (host.startsWith("wss://")) host.remove(0, 6);
  else if (host.startsWith("ws://")) host.remove(0, 5);

  int slashIdx = host.indexOf('/');
  if (slashIdx != -1) host = host.substring(0, slashIdx);

  int colonIdx = host.indexOf(':');
  if (colonIdx != -1) {
    String portPart = host.substring(colonIdx + 1);
    host = host.substring(0, colonIdx);
    if (portPart.length() > 0) {
      portPart.toCharArray(serverPort, 8);
    }
  }

  if (isHttps || host.endsWith(".onrender.com")) {
    if (atoi(serverPort) == 8000 || strlen(serverPort) == 0) {
      strcpy(serverPort, "443");
    }
  }

  host.toCharArray(serverIP, SERVER_IP_MAX);
}

void saveServerConfig() {
  normalizeServerConfig();
  prefs.begin("jarvis", false);
  prefs.putString("ip",    serverIP);
  prefs.putString("port",  serverPort);
  prefs.putString("token", serverToken);
  prefs.end();
}

String urlEncode(const char* str) {
  String out;
  if (!str) return out;
  for (size_t i = 0; str[i] != '\0'; i++) {
    char c = str[i];
    if (isalnum((unsigned char)c) || c == '-' || c == '_' || c == '.' || c == '~') {
      out += c;
    } else {
      char buf[4];
      snprintf(buf, sizeof(buf), "%%%02X", (unsigned char)c);
      out += buf;
    }
  }
  return out;
}

void setSpeakerVolume(int pct, bool saveToPrefs = true) {
  pct = constrain(pct, 0, 100);
  speakerVolume = pct;
  // Perceptual loudness curve: pow(pct/100, 1.5) mapped to 0..256
  float gain = powf((float)pct / 100.0f, 1.5f);
  volumeScale = (uint16_t)roundf(gain * 256.0f);
  if (saveToPrefs) {
    prefs.begin("jarvis", false);
    prefs.putInt("vol", pct);
    prefs.end();
  }
  Serial.printf("[Audio] Volume set to %d%% (scale=%u/256)\n", pct, (unsigned)volumeScale);
}

void loadSpeakerVolume() {
  prefs.begin("jarvis", true);
  int pct = prefs.getInt("vol", 80);
  prefs.end();
  setSpeakerVolume(pct, false);
}

void loadServerConfig() {
  prefs.begin("jarvis", true);
  String ip    = prefs.getString("ip",    serverIP);
  String port  = prefs.getString("port",  serverPort);
  String token = prefs.getString("token", "");
  prefs.end();
  if (ip == "192.168.1.100" || ip.length() == 0) {
    ip = "ai-wur3.onrender.com";
    port = "443";
  }
  ip.toCharArray(serverIP, SERVER_IP_MAX);
  port.toCharArray(serverPort, 8);
  token.toCharArray(serverToken, sizeof(serverToken));
  normalizeServerConfig();
}

void saveWiFiCreds(const String& ssid, const String& pass) {
  if (ssid.length() == 0) return;
  prefs.begin("jarvis", false);
  prefs.putString("ssid", ssid);
  prefs.putString("pass", pass);
  prefs.end();
  Serial.printf("[WiFi] Saved credentials to Flash -> SSID: %s\n", ssid.c_str());
}

void loadWiFiCreds(String& ssid, String& pass) {
  prefs.begin("jarvis", true);
  ssid = prefs.getString("ssid", "");
  pass = prefs.getString("pass", "");
  prefs.end();
}

void clearWiFiCreds() {
  prefs.begin("jarvis", false);
  prefs.remove("ssid");
  prefs.remove("pass");
  prefs.end();
  Serial.println(F("[WiFi] Cleared saved SSID & Password from Flash."));
}

// ════════════════════════════════════════════════════════════
//  NATIVE WIFI SETUP PORTAL + 6-RETRY FLASH CREDENTIALS
// ════════════════════════════════════════════════════════════
String htmlEscape(const String& s) {
  String out;
  out.reserve(s.length() + 8);
  for (size_t i = 0; i < s.length(); i++) {
    char c = s[i];
    if (c == '&') out += F("&amp;");
    else if (c == '<') out += F("&lt;");
    else if (c == '>') out += F("&gt;");
    else if (c == '"') out += F("&quot;");
    else if (c == '\'') out += F("&#39;");
    else out += c;
  }
  return out;
}

String buildSetupPage(const String& netListHtml, const String& statusBanner = "") {
  String page;
  page.reserve(3200);
  page += F("<!DOCTYPE html><html><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'>");
  page += F("<title>Jarvis WiFi Setup</title><style>");
  page += F("*{box-sizing:border-box;font-family:system-ui,-apple-system,sans-serif}");
  page += F("body{background:#080808;color:#e8e8e8;margin:0;padding:18px;display:flex;justify-content:center}");
  page += F(".card{width:100%;max-width:420px;background:#141414;border:1px solid #262626;border-radius:14px;padding:20px}");
  page += F("h2{margin:0 0 4px;color:#D41514;letter-spacing:1.5px;font-size:20px}");
  page += F(".sub{font-size:12px;color:#777;margin-bottom:14px}");
  page += F(".banner{background:#1f0d0d;border:1px solid #D41514;color:#fca5a5;padding:10px;border-radius:8px;font-size:13px;margin-bottom:14px}");
  page += F(".nets{max-height:175px;overflow-y:auto;background:#0d0d0d;border:1px solid #242424;border-radius:8px;margin-bottom:14px}");
  page += F(".net{display:flex;justify-content:space-between;padding:10px 12px;border-bottom:1px solid #1d1d1d;cursor:pointer;font-size:13px}");
  page += F(".net:hover{background:#1e1e1e}.net:last-child{border-bottom:none}");
  page += F("label{display:block;font-size:11px;color:#888;text-transform:uppercase;letter-spacing:1px;margin:10px 0 5px}");
  page += F("input{width:100%;padding:11px;background:#0d0d0d;border:1px solid #2a2a2a;color:#fff;border-radius:8px;font-size:14px;outline:none}");
  page += F("input:focus{border-color:#D41514}");
  page += F(".row{display:flex;gap:10px;margin-top:16px}");
  page += F("button,a.btn{flex:1;text-align:center;text-decoration:none;padding:12px;border:none;border-radius:8px;font-size:14px;font-weight:700;cursor:pointer}");
  page += F(".primary{background:#D41514;color:#fff}.ghost{background:#242424;color:#ccc}");
  page += F("</style></head><body><div class='card'>");
  page += F("<h2>JARVIS WIFI SETUP</h2><div class='sub'>Select a nearby 2.4GHz WiFi or enter details below</div>");
  if (statusBanner.length() > 0) {
    page += F("<div class='banner'>"); page += statusBanner; page += F("</div>");
  }
  page += F("<div class='nets'>"); page += netListHtml; page += F("</div>");
  page += F("<form method='POST' action='/save'>");
  page += F("<label>WiFi Name (SSID)</label><input id='ssid' name='ssid' required placeholder='Select above or type SSID'>");
  page += F("<label>WiFi Password</label><input name='pass' type='password' placeholder='Enter WiFi password'>");
  page += F("<label>Server Host / IP</label><input name='host' value='"); page += htmlEscape(String(serverIP)); page += F("'>");
  page += F("<label>Server Port</label><input name='port' value='"); page += htmlEscape(String(serverPort)); page += F("'>");
  page += F("<label>API Token (Optional)</label><input name='token' value='"); page += htmlEscape(String(serverToken)); page += F("' placeholder='Leave empty if auth disabled'>");
  page += F("<div class='row'><a class='btn ghost' href='/?scan=1'>Scan Again</a><button class='btn primary' type='submit'>Connect &amp; Save</button></div>");
  page += F("</form></div><script>function pick(s){document.getElementById('ssid').value=s;}</script></body></html>");
  return page;
}

String scanNetworksHtml() {
  int n = WiFi.scanNetworks(false, false);
  if (n <= 0) {
    return F("<div class='net' style='color:#777'>No WiFi networks found. Tap Scan Again.</div>");
  }
  String html;
  for (int i = 0; i < n && i < 15; i++) {
    String s = WiFi.SSID(i);
    if (s.length() == 0) continue;
    String esc = htmlEscape(s);
    html += F("<div class='net' data-ssid='"); html += esc; html += F("' onclick='pick(this.dataset.ssid)'><span>&#128246; "); html += esc; html += F("</span><span style='color:#888'>");
    html += String(WiFi.RSSI(i)); html += F(" dBm</span></div>");
  }
  WiFi.scanDelete();
  return html;
}

bool runSetupPortal(int timeoutSec = 0) {
  Serial.println(F("========================================"));
  Serial.println(F("  Jarvis Setup Hotspot Active!"));
  Serial.printf ("  SSID: %s | PASS: %s\n", AP_NAME, AP_PASS);
  Serial.println(F("  Open browser: http://192.168.4.1"));
  Serial.println(F("========================================"));

  WiFi.disconnect(false);
  WiFi.mode(WIFI_AP_STA);
  WiFi.setSleep(false);
  WiFi.softAP(AP_NAME, AP_PASS);
  delay(200);

  char apLine[32], passLine[32];
  snprintf(apLine, sizeof(apLine), "WiFi: %s", AP_NAME);
  snprintf(passLine, sizeof(passLine), "Pass: %s", AP_PASS);
  updateOled("Setup Hotspot ON", apLine, passLine, "Open: 192.168.4.1");

  String cachedNets = scanNetworksHtml();
  DNSServer dnsServer;
  dnsServer.start(53, "*", WiFi.softAPIP());

  WebServer portal(80);
  bool portalConnected = false;

  portal.on("/", HTTP_GET, [&]() {
    if (portal.hasArg("scan") || cachedNets.length() == 0) {
      cachedNets = scanNetworksHtml();
    }
    portal.send(200, "text/html", buildSetupPage(cachedNets));
  });

  // Captive portal triggers for Android / iOS / Windows
  auto sendMain = [&]() {
    portal.send(200, "text/html", buildSetupPage(cachedNets));
  };
  portal.on("/generate_204", HTTP_GET, sendMain);
  portal.on("/hotspot-detect.html", HTTP_GET, sendMain);
  portal.on("/ncsi.txt", HTTP_GET, sendMain);
  portal.onNotFound([&]() {
    portal.sendHeader("Location", String("http://") + WiFi.softAPIP().toString() + "/", true);
    portal.send(302, "text/plain", "");
  });

  portal.on("/save", HTTP_POST, [&]() {
    String ssid  = portal.arg("ssid");
    String pass  = portal.arg("pass");
    String host  = portal.arg("host");
    String port  = portal.arg("port");
    String token = portal.arg("token");
    ssid.trim();
    token.trim();

    if (ssid.length() == 0) {
      portal.send(200, "text/html", buildSetupPage(cachedNets, "Please enter a valid WiFi name (SSID)."));
      return;
    }

    if (host.length() > 0) host.toCharArray(serverIP, SERVER_IP_MAX);
    if (port.length() > 0) port.toCharArray(serverPort, 8);
    token.toCharArray(serverToken, sizeof(serverToken));
    saveServerConfig();

    char ssidLine[32];
    snprintf(ssidLine, sizeof(ssidLine), "SSID: %.20s", ssid.c_str());
    updateOled("Testing WiFi...", ssidLine, "Connecting...", "Please wait");
    Serial.printf("[Portal] Trying to connect to SSID: %s\n", ssid.c_str());

    WiFi.disconnect(false);
    delay(200);
    WiFi.begin(ssid.c_str(), pass.length() > 0 ? pass.c_str() : NULL);

    unsigned long startMs = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - startMs < 15000) {
      delay(250);
    }

    if (WiFi.status() == WL_CONNECTED) {
      // Save explicitly BEFORE shutting down AP so Flash always remembers!
      saveWiFiCreds(ssid, pass);

      String okHtml = F("<!DOCTYPE html><html><body style='background:#080808;color:#22c55e;font-family:system-ui;padding:30px;text-align:center'>");
      okHtml += F("<h2>&#9989; Connected!</h2><p style='color:#ccc'>ESP32 connected to <b>"); okHtml += htmlEscape(ssid); okHtml += F("</b></p>");
      okHtml += F("<p style='color:#888'>IP: "); okHtml += WiFi.localIP().toString(); okHtml += F("<br>Closing Jarvis-Setup Hotspot...</p></body></html>");
      portal.send(200, "text/html", okHtml);
      delay(900);
      portalConnected = true;
    } else {
      WiFi.disconnect(false);
      updateOled("Wrong Password?", apLine, passLine, "Try again on phone");
      Serial.println(F("[Portal] Connection failed. Keeping portal open."));
      cachedNets = scanNetworksHtml();
      portal.send(200, "text/html", buildSetupPage(cachedNets, "Failed to connect! Check password & make sure WiFi is 2.4GHz."));
    }
  });

  portal.begin();
  unsigned long portalStart = millis();

  while (!portalConnected) {
    dnsServer.processNextRequest();
    portal.handleClient();
    if (timeoutSec > 0 && (millis() - portalStart) > (unsigned long)timeoutSec * 1000UL) {
      Serial.println(F("[Portal] Timed out waiting for user."));
      break;
    }
    delay(5);
  }

  portal.stop();
  dnsServer.stop();
  WiFi.softAPdisconnect(true);
  delay(200);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  return portalConnected;
}

bool tryConnectSavedWiFi(const String& ssid, const String& pass, int maxAttempts = 6) {
  if (ssid.length() == 0) return false;

  Serial.printf("[WiFi] Loaded from Flash -> SSID: %s (Trying %d times)\n", ssid.c_str(), maxAttempts);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.persistent(true);

  for (int attempt = 1; attempt <= maxAttempts; attempt++) {
    char ssidLine[32], tryLine[32];
    snprintf(ssidLine, sizeof(ssidLine), "SSID: %.20s", ssid.c_str());
    snprintf(tryLine, sizeof(tryLine), "Try %d/%d...", attempt, maxAttempts);
    updateOled("Connecting WiFi...", ssidLine, tryLine, "Hold D23 5s = Setup");
    Serial.printf("[WiFi] Attempt %d/%d -> %s\n", attempt, maxAttempts, ssid.c_str());

    if (attempt > 1) {
      WiFi.disconnect(false);
      delay(300);
    }
    WiFi.begin(ssid.c_str(), pass.length() > 0 ? pass.c_str() : NULL);

    // Wait up to 6.5 seconds per attempt (13 x 500ms)
    for (int w = 0; w < 13; w++) {
      if (WiFi.status() == WL_CONNECTED) {
        return true;
      }
      // Allow forcing portal anytime by holding WiFi button (GPIO 23) for 5s during retries
      if (digitalRead(BTN_PIN) == LOW) {
        unsigned long holdStart = millis();
        while (digitalRead(BTN_PIN) == LOW) {
          unsigned long elapsed = millis() - holdStart;
          if (elapsed >= RESET_HOLD_MS) {
            Serial.println(F("[WiFi] User forced Setup Portal during boot retries!"));
            clearWiFiCreds();
            return false;
          }
          int secLeft = (int)((RESET_HOLD_MS - elapsed + 999) / 1000);
          char cLine[32];
          snprintf(cLine, sizeof(cLine), "Keep holding: %ds...", secLeft);
          updateOled("WiFi Setup Trigger", cLine, "Release to cancel");
          delay(50);
        }
      }
      delay(500);
    }
  }
  Serial.println(F("[WiFi] All 6 connection attempts failed."));
  return false;
}

void setupWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.persistent(true);
  loadServerConfig();

  String savedSsid, savedPass;
  loadWiFiCreds(savedSsid, savedPass);

  // Require continuous 1.5s hold at power-on to wipe WiFi (prevents accidental glitches)
  pinMode(BTN_PIN, INPUT_PULLUP);
  pinMode(PTT_PIN, INPUT_PULLUP);
  if (digitalRead(BTN_PIN) == LOW) {
    unsigned long bootHold = millis();
    while (digitalRead(BTN_PIN) == LOW && millis() - bootHold < 1500) {
      delay(50);
    }
    if (millis() - bootHold >= 1500) {
      Serial.println(F("[WiFi] GPIO 23 held 1.5s at power-on -> Clearing saved WiFi!"));
      updateOled("WiFi Reset!", "Clearing saved WiFi", "Starting Setup AP...");
      clearWiFiCreds();
      savedSsid = "";
      savedPass = "";
    }
  }

  // Try connecting to saved WiFi 6 times BEFORE opening Jarvis-Setup Hotspot!
  bool connected = tryConnectSavedWiFi(savedSsid, savedPass, 6);

  if (!connected) {
    int portalTimeout = (savedSsid.length() > 0) ? 180 : 0;
    if (!runSetupPortal(portalTimeout)) {
      Serial.println(F("[WiFi] Portal timed out. Restarting to retry saved WiFi..."));
      updateOled("Retrying Saved...", "Restarting ESP32...");
      delay(1200);
      ESP.restart();
    }
  }

  Serial.println(F("[WiFi] Connected successfully!"));
  Serial.printf ("[WiFi] ESP32 IP: %s\n", WiFi.localIP().toString().c_str());
  Serial.printf ("[Server] Target: %s:%s\n", serverIP, serverPort);

  char ipLine[32];
  snprintf(ipLine, sizeof(ipLine), "IP: %s", WiFi.localIP().toString().c_str());
  char srvLine[80];
  snprintf(srvLine, sizeof(srvLine), "Srv: %s:%s", serverIP, serverPort);
  updateOled("WiFi Connected!", ipLine, srvLine, "Connecting Server...");
}

void openWiFiSetupPortal() {
  Serial.println(F("[Setup] Launching WiFi Setup Portal (AP Mode)..."));
  if (ws) {
    ws->close();
    ws.reset();
  }
  wsConnected = false;
  state = IDLE;

  updateOled("WiFi Setup Mode", "Clearing old WiFi...", "Starting Hotspot...");
  clearWiFiCreds();

  if (runSetupPortal(0)) {
    char ipLine[32];
    snprintf(ipLine, sizeof(ipLine), "IP: %s", WiFi.localIP().toString().c_str());
    updateOled("WiFi Connected!", ipLine, "Portal Closed!", "Connecting Server...");
    Serial.println(F("[Setup] New WiFi connected & portal closed!"));
    lastWsAttempt = 0;
  } else {
    ESP.restart();
  }
}

// ════════════════════════════════════════════════════════════
//  I2S MIC & SPEAKER SETUP
// ════════════════════════════════════════════════════════════
void setupMic() {
  i2s_config_t cfg = {
    .mode                 = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX),
    .sample_rate          = SAMPLE_RATE,
    .bits_per_sample      = I2S_BITS_PER_SAMPLE_32BIT,
    .channel_format       = I2S_CHANNEL_FMT_RIGHT_LEFT, // Read both slots (fixes ESP32 IDF L/R swap!)
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags     = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count        = 8,
    .dma_buf_len          = 256,
    .use_apll             = false,
    .tx_desc_auto_clear   = false,
    .fixed_mclk           = 0
  };
  i2s_pin_config_t pins = {
    .bck_io_num   = MIC_SCK,
    .ws_io_num    = MIC_WS,
    .data_out_num = I2S_PIN_NO_CHANGE,
    .data_in_num  = MIC_DIN
  };
  i2s_driver_install(I2S_MIC_PORT, &cfg, 0, NULL);
  i2s_set_pin(I2S_MIC_PORT, &pins);
  i2s_zero_dma_buffer(I2S_MIC_PORT);
}

void setupSpeaker() {
  i2s_config_t cfg = {
    .mode                 = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX),
    .sample_rate          = SAMPLE_RATE,
    .bits_per_sample      = I2S_BITS_PER_SAMPLE_16BIT,
    .channel_format       = I2S_CHANNEL_FMT_ONLY_LEFT,
    .communication_format = I2S_COMM_FORMAT_STAND_I2S,
    .intr_alloc_flags     = ESP_INTR_FLAG_LEVEL1,
    .dma_buf_count        = 8,
    .dma_buf_len          = 512,  // 256ms hardware DMA buffer (smooth!)
    .use_apll             = false,
    .tx_desc_auto_clear   = true,
    .fixed_mclk           = 0
  };
  i2s_pin_config_t pins = {
    .bck_io_num   = SPK_SCK,
    .ws_io_num    = SPK_WS,
    .data_out_num = SPK_DOUT,
    .data_in_num  = I2S_PIN_NO_CHANGE
  };
  i2s_driver_install(I2S_SPK_PORT, &cfg, 0, NULL);
  i2s_set_pin(I2S_SPK_PORT, &pins);
  i2s_zero_dma_buffer(I2S_SPK_PORT);
}

// ════════════════════════════════════════════════════════════
//  AUDIO RING BUFFER & DEDICATED FREERTOS PLAYBACK TASK
// ════════════════════════════════════════════════════════════
void resetAudioRing() {
  portENTER_CRITICAL(&ringMux);
  ringHead = 0;
  ringTail = 0;
  ringCount = 0;
  playbackStarted = false;
  audioStreamEnded = false;
  underrunCount = 0;
  portEXIT_CRITICAL(&ringMux);
}

void pushAudioRing(const uint8_t* data, size_t len) {
  size_t offset = 0;
  while (offset < len && state == PLAYING) {
    portENTER_CRITICAL(&ringMux);
    size_t freeSpace = AUDIO_RING_SIZE - ringCount;
    if (freeSpace > 0) {
      size_t toWrite = len - offset;
      if (toWrite > freeSpace) toWrite = freeSpace;
      size_t firstPart = AUDIO_RING_SIZE - ringHead;
      if (firstPart > toWrite) firstPart = toWrite;

      memcpy(audioRing + ringHead, data + offset, firstPart);
      if (toWrite > firstPart) {
        memcpy(audioRing, data + offset + firstPart, toWrite - firstPart);
      }
      ringHead = (ringHead + toWrite) % AUDIO_RING_SIZE;
      ringCount += toWrite;
      offset += toWrite;
    }
    portEXIT_CRITICAL(&ringMux);

    if (offset < len) {
      // Buffer temporarily full (3s ahead); wait briefly for playback task to drain
      vTaskDelay(pdMS_TO_TICKS(5));
    }
  }
}

void safeZeroSpeakerDma() {
  if (i2sSpkMutex) xSemaphoreTake(i2sSpkMutex, portMAX_DELAY);
  i2s_zero_dma_buffer(I2S_SPK_PORT);
  if (i2sSpkMutex) xSemaphoreGive(i2sSpkMutex);
}

void audioPlaybackTask(void* param) {
  static uint8_t txChunk[2048];
  for (;;) {
    if (state != PLAYING) {
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }

    size_t countSnap = 0;
    bool endedSnap = false;
    bool startedSnap = false;

    portENTER_CRITICAL(&ringMux);
    countSnap = ringCount;
    endedSnap = audioStreamEnded;
    if (!playbackStarted && (countSnap >= PREBUFFER_BYTES || (endedSnap && countSnap >= 2))) {
      playbackStarted = true;
    }
    startedSnap = playbackStarted;
    portEXIT_CRITICAL(&ringMux);

    if (!startedSnap) {
      if (endedSnap && countSnap < 2) {
        // Stream ended with 0 or 1 trailing odd byte before prebuffer threshold
        resetAudioRing();
        state = IDLE;
        digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
        oledReadyPending = true;
      } else {
        vTaskDelay(pdMS_TO_TICKS(5));
      }
      continue;
    }

    if (countSnap < 2) {
      if (endedSnap) {
        // Drain 256ms hardware DMA tail cleanly and discard any trailing 1 odd byte
        vTaskDelay(pdMS_TO_TICKS(280));
        safeZeroSpeakerDma();
        uint32_t drops = underrunCount;
        resetAudioRing();
        state = IDLE;
        digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
        oledReadyPending = true;
        Serial.printf("[Audio] Playback complete. Underruns=%lu\n", (unsigned long)drops);
      } else {
        // Wait for at least 2 bytes (1 full 16-bit PCM sample) to preserve alignment
        if (countSnap == 0) underrunCount++;
        vTaskDelay(pdMS_TO_TICKS(4));
      }
      continue;
    }

    size_t toCopy = (countSnap > sizeof(txChunk)) ? sizeof(txChunk) : countSnap;
    toCopy &= ~((size_t)1); // Strictly even bytes for 16-bit PCM alignment
    portENTER_CRITICAL(&ringMux);
    size_t firstPart = AUDIO_RING_SIZE - ringTail;
    if (firstPart > toCopy) firstPart = toCopy;
    memcpy(txChunk, audioRing + ringTail, firstPart);
    if (toCopy > firstPart) {
      memcpy(txChunk + firstPart, audioRing, toCopy - firstPart);
    }
    ringTail = (ringTail + toCopy) % AUDIO_RING_SIZE;
    ringCount -= toCopy;
    portEXIT_CRITICAL(&ringMux);

    // Apply digital volume scaling (0..256 fixed-point)
    uint16_t scale = volumeScale;
    if (scale == 0) {
      memset(txChunk, 0, toCopy);
    } else if (scale != 256) {
      int16_t* samples = (int16_t*)txChunk;
      size_t numSamples = toCopy / 2;
      for (size_t i = 0; i < numSamples; i++) {
        samples[i] = (int16_t)(((int32_t)samples[i] * scale) >> 8);
      }
    }

    size_t written = 0;
    if (i2sSpkMutex) xSemaphoreTake(i2sSpkMutex, portMAX_DELAY);
    i2s_write(I2S_SPK_PORT, txChunk, toCopy, &written, portMAX_DELAY);
    if (i2sSpkMutex) xSemaphoreGive(i2sSpkMutex);
  }
}

// ════════════════════════════════════════════════════════════
//  WEBSOCKET CLIENT
// ════════════════════════════════════════════════════════════
void onWsMessage(WebsocketsMessage msg) {
  if (msg.isBinary()) {
    if (state == PLAYING) {
      pushAudioRing((const uint8_t*)msg.c_str(), msg.length());
    }
    return;
  }

  StaticJsonDocument<768> doc;
  if (deserializeJson(doc, msg.data()) != DeserializationError::Ok) return;
  const char* type = doc["type"] | "";

  if (strcmp(type, "status") == 0) {
    const char* txt = doc["text"] | "";
    Serial.printf("[Status] %s\n", txt);
    if (strcmp(txt, "Thinking...") == 0) {
      state = WAITING;
      updateOled("Thinking...", "Processing query...", "Groq AI active", aiLedState ? "LED: ON" : "LED: OFF");
    } else if (strcmp(txt, "Ready") == 0) {
      state = IDLE;
      digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
      updateOled("Status: Ready", "Hold PTT to talk", "Server: Connected", aiLedState ? "LED: ON" : "LED: OFF");
    } else {
      // Handle "Error!" or any unexpected status so device never stays stuck in WAITING
      state = IDLE;
      digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
      char foot[32];
      snprintf(foot, sizeof(foot), "LED:%s | Vol:%d%%", aiLedState ? "ON" : "OFF", (int)speakerVolume);
      updateOled("Server Notice", txt, "Hold PTT to talk", foot);
    }
  } else if (strcmp(type, "audio_start") == 0) {
    const char* textSnippet = doc["text"] | "";
    Serial.printf("[Jarvis Speaking] %s...\n", textSnippet);
    oledReadyPending = false;
    state = IDLE;
    resetAudioRing();
    safeZeroSpeakerDma();
    state = PLAYING;
    updateOled("Speaking...", textSnippet, "Buffering audio...", aiLedState ? "LED: ON" : "LED: OFF");
  } else if (strcmp(type, "audio_end") == 0) {
    Serial.println(F("[Audio] Stream received completely. Draining buffer..."));
    portENTER_CRITICAL(&ringMux);
    audioStreamEnded = true;
    if (!playbackStarted && ringCount > 0) {
      playbackStarted = true;
    }
    portEXIT_CRITICAL(&ringMux);
  } else if (strcmp(type, "iot") == 0) {
    const char* action = doc["action"] | "";
    if (strcmp(action, "led") == 0) {
      const char* ledstate = doc["state"] | "off";
      bool on = (strcmp(ledstate, "on") == 0);
      ledSet(on);
      Serial.printf("[IoT] LED State -> %s\n", ledstate);
      char foot[32];
      snprintf(foot, sizeof(foot), "LED:%s | Vol:%d%%", on ? "ON" : "OFF", (int)speakerVolume);
      updateOled(on ? "IoT: LED ON" : "IoT: LED OFF", "Updated by AI", "Ready", foot);
    } else if (strcmp(action, "volume") == 0) {
      int level = doc["level"] | 80;
      setSpeakerVolume(level, true);
      char volLine[32], foot[32];
      snprintf(volLine, sizeof(volLine), "Level: %d%%", (int)speakerVolume);
      snprintf(foot, sizeof(foot), "LED:%s | Vol:%d%%", aiLedState ? "ON" : "OFF", (int)speakerVolume);
      updateOled("Speaker Volume", volLine, "Saved to ESP32", foot);
    } else if (strcmp(action, "play_http") == 0) {
      const char* t = doc["title"] | "Music";
      const char* p = doc["path"]  | "/api/music/stream";
      strncpy(musicTitle, t, sizeof(musicTitle) - 1);
      musicTitle[sizeof(musicTitle) - 1] = '\0';
      strncpy(musicPath, p, sizeof(musicPath) - 1);
      musicPath[sizeof(musicPath) - 1] = '\0';
      startHttpMusicPending = true;
    }
  }
}

void onWsEvent(WebsocketsEvent event, String data) {
  if (event == WebsocketsEvent::ConnectionOpened) {
    wsConnected = true;
    Serial.println(F("[WS] Connected to Jarvis Server!"));
    char foot[32];
    snprintf(foot, sizeof(foot), "LED:%s | Vol:%d%%", aiLedState ? "ON" : "OFF", (int)speakerVolume);
    updateOled("Server Connected!", "Status: Ready", "Hold PTT to talk", foot);
  } else if (event == WebsocketsEvent::ConnectionClosed) {
    wsConnected = false;
    state = IDLE;
    resetAudioRing();
    safeZeroSpeakerDma();
    Serial.println(F("[WS] Connection lost."));
    updateOled("Server Offline", "Retrying connection...", serverIP, "Status: Reconnecting");
  } else if (event == WebsocketsEvent::GotPing) {
    if (ws) ws->pong();
  }
}

void connectWS() {
  lastWsAttempt = millis();
  normalizeServerConfig();
  int port = atoi(serverPort);
  bool useSSL = (port == 443);

  String wsPath = "/ws";
  if (strlen(serverToken) > 0) {
    wsPath += "?token=" + urlEncode(serverToken);
  }

  Serial.printf("[WS] Connecting (%s) to %s:%d/ws...\n", useSSL ? "wss" : "ws", serverIP, port);

  ws.reset(useSSL
    ? new WebsocketsClient(std::make_shared<InsecureSslTcpClient>())
    : new WebsocketsClient());

  ws->onMessage(onWsMessage);
  ws->onEvent(onWsEvent);

  char statusLine[80];
  snprintf(statusLine, sizeof(statusLine), "%s:%d", serverIP, port);
  updateOled(useSSL ? "Connecting WSS..." : "Connecting WS...", statusLine, "Please wait...", "Hold D23 5s = Setup");

  if (!ws->connect(serverIP, port, wsPath.c_str())) {
    Serial.println(F("[WS] Failed to connect. Will retry in 4s..."));
    updateOled("WS Connect Failed", statusLine, "Retrying in 4s...", "Hold D23 5s = Setup");
  }
}

// ════════════════════════════════════════════════════════════
//  AUDIO RECORDING & TRANSMISSION (Hold to speak)
//  Returns false if held >= 7 seconds (WiFi Setup Reset trigger)
// ════════════════════════════════════════════════════════════
bool recordAndSend() {
  if (!wsConnected || !ws) {
    return true;
  }

  Serial.println(F("[MIC] Recording started... (Release PTT GPIO19 to send)"));
  state = RECORDING;
  updateOled("Listening...", "Speak into mic...", "Release btn to send");

  ws->send("{\"type\":\"start_audio\"}");

  // Static buffers keep loopTask stack safe alongside WiFiClientSecure TLS
  static int32_t rawBuf[MIC_BUF_LEN * 2];
  static int16_t pcmBuf[MIC_BUF_LEN];

  // Flush initial DMA startup transient
  size_t bytesRead = 0;
  i2s_zero_dma_buffer(I2S_MIC_PORT);
  i2s_read(I2S_MIC_PORT, rawBuf, sizeof(rawBuf), &bytesRead, 100 / portTICK_PERIOD_MS);

  int32_t dc0 = 0, dc1 = 0;
  bool dcInit = false;
  int32_t sessionMaxPeak = 0;
  int chunkCount = 0;
  unsigned long recStart = millis();

  while (digitalRead(PTT_PIN) == LOW) {
    if (millis() - recStart >= MAX_RECORD_MS) {
      Serial.println(F("[MIC] Max recording duration reached (15s). Sending..."));
      break;
    }
    if (!wsConnected || WiFi.status() != WL_CONNECTED) {
      Serial.println(F("[MIC] Connection lost mid-recording. Aborting."));
      break;
    }

    bytesRead = 0;
    i2s_read(I2S_MIC_PORT, rawBuf, sizeof(rawBuf), &bytesRead, pdMS_TO_TICKS(200));
    if (bytesRead == 0) {
      if (ws) ws->poll();
      continue;
    }
    int frames = bytesRead / 8; // Stereo 32-bit = 8 bytes per frame
    if (frames <= 0) continue;

    // Shift >> 14 preserves 18-bit headroom and prevents DC clipping
    if (!dcInit) {
      int64_t sum0 = 0, sum1 = 0;
      for (int i = 0; i < frames; i++) {
        sum0 += (rawBuf[2 * i] >> 14);
        sum1 += (rawBuf[2 * i + 1] >> 14);
      }
      dc0 = (int32_t)(sum0 / frames);
      dc1 = (int32_t)(sum1 / frames);
      dcInit = true;
    }

    // Pick whichever I2S slot (L or R) actually carries audio variation
    int32_t min0 = INT32_MAX, max0 = INT32_MIN;
    int32_t min1 = INT32_MAX, max1 = INT32_MIN;
    for (int i = 0; i < frames; i++) {
      int32_t s0 = rawBuf[2 * i] >> 14;
      int32_t s1 = rawBuf[2 * i + 1] >> 14;
      if (s0 < min0) min0 = s0;
      if (s0 > max0) max0 = s0;
      if (s1 < min1) min1 = s1;
      if (s1 > max1) max1 = s1;
    }
    int32_t range0 = max0 - min0;
    int32_t range1 = max1 - min1;
    int activeSlot = (range1 > range0) ? 1 : 0;

    int32_t chunkPeak = 0;
    for (int i = 0; i < frames; i++) {
      int32_t rawVal = rawBuf[2 * i + activeSlot] >> 14;
      int32_t& dc = (activeSlot == 0) ? dc0 : dc1;
      dc = (dc * 63 + rawVal) / 64;   // Remove INMP441 DC offset
      int32_t ac = (rawVal - dc) * 4; // Clean voice gain after DC removal
      ac = constrain(ac, -32768, 32767);
      pcmBuf[i] = (int16_t)ac;
      int32_t a = abs(ac);
      if (a > chunkPeak) chunkPeak = a;
    }
    if (chunkPeak > sessionMaxPeak) sessionMaxPeak = chunkPeak;

    chunkCount++;
    if (chunkCount % 6 == 1) {
      Serial.printf("[MIC] Slot=%d R0=%ld R1=%ld Peak=%ld\n",
                    activeSlot, (long)range0, (long)range1, (long)chunkPeak);
    }

    ws->sendBinary((const char*)pcmBuf, frames * 2);
    ws->poll();
  }

  if (wsConnected && ws) {
    ws->send("{\"type\":\"end_audio\"}");
  }
  digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);

  Serial.printf("[MIC] Done (%d chunks, maxPeak=%ld)\n", chunkCount, (long)sessionMaxPeak);
  if (!wsConnected || WiFi.status() != WL_CONNECTED) {
    state = IDLE;
    updateOled("Disconnected!", "Lost connection", "Reconnecting...");
    return true;
  }
  if (sessionMaxPeak < 80) {
    state = IDLE;
    Serial.println(F("[MIC] WARNING: Zero/silent mic signal! Check SD=32 SCK=26 WS=25 VDD=3.3V"));
    updateOled("No Mic Signal!", "Peak=0 (Silence)", "Check D32/D26/D25", "VDD=3.3V L/R=GND");
    return true;
  }

  state = WAITING;
  updateOled("Thinking...", "Processing audio...", "Whisper + Groq AI");
  return true;
}

// ════════════════════════════════════════════════════════════
//  PTT (GPIO 19) & 5-SECOND WIFI SETUP BUTTON (GPIO 23) CHECK
// ════════════════════════════════════════════════════════════
void checkHoldForWiFiSetup() {
  // 1. External Push-to-Talk Button (GPIO 19: default HIGH, pressed to GND = LOW)
  if (digitalRead(PTT_PIN) == LOW) {
    delay(30); // Debounce
    if (digitalRead(PTT_PIN) == LOW) {
      if (WiFi.status() == WL_CONNECTED && wsConnected && state == IDLE) {
        recordAndSend();
      } else {
        while (digitalRead(PTT_PIN) == LOW) delay(20);
      }
      return;
    }
  }

  // 2. External WiFi Setup Button (GPIO 23: default HIGH, pressed to GND 5s = Open WiFi Setup)
  if (digitalRead(BTN_PIN) != LOW) return;
  delay(40); // Debounce
  if (digitalRead(BTN_PIN) != LOW) return;

  unsigned long holdStart = millis();
  int lastSecShown = -1;
  while (digitalRead(BTN_PIN) == LOW) {
    unsigned long elapsed = millis() - holdStart;
    if (elapsed >= RESET_HOLD_MS) {
      openWiFiSetupPortal();
      return;
    }
    int secLeft = (int)((RESET_HOLD_MS - elapsed + 999) / 1000);
    if (secLeft != lastSecShown) {
      lastSecShown = secLeft;
      char countLine[32];
      snprintf(countLine, sizeof(countLine), "Keep holding: %ds...", secLeft);
      updateOled("WiFi Setup Trigger", countLine, "Creates Jarvis-Setup", "Release to cancel");
      Serial.printf("[Setup] %s\n", countLine);
    }
    delay(50);
  }

  // Released early before 5 seconds
  updateOled("Setup Cancelled", "Resuming...", serverIP);
}

// ════════════════════════════════════════════════════════════
//  DEDICATED HTTP MUSIC STREAMER (Option 2)
//  Closes WS temporarily so ESP32 has plenty of heap for 1 TLS socket
// ════════════════════════════════════════════════════════════
void runHttpMusicStream() {
  Serial.printf("[MUSIC] Starting HTTP stream: %s -> %s\n", musicTitle, musicPath);
  if (ws) {
    ws->close();
    ws.reset();
  }
  wsConnected = false;

  normalizeServerConfig();
  int port = atoi(serverPort);
  bool useSSL = (port == 443);

  std::unique_ptr<WiFiClient> client(useSSL ? (WiFiClient*)new WiFiClientSecure() : new WiFiClient());
  if (useSSL) {
    ((WiFiClientSecure*)client.get())->setInsecure();
  }
  client->setTimeout(10000);

  updateOled("Loading Music...", musicTitle, "Connecting stream...", "Hold PTT to Stop");
  if (!client->connect(serverIP, port)) {
    Serial.println(F("[MUSIC] HTTP connect failed!"));
    updateOled("Music Failed!", "Server unreachable", "Reconnecting AI...");
    delay(800);
    connectWS();
    return;
  }

  String reqPath = String(musicPath);
  if (strlen(serverToken) > 0 && reqPath.indexOf("token=") == -1) {
    reqPath += (reqPath.indexOf('?') >= 0 ? "&token=" : "?token=") + urlEncode(serverToken);
  }

  client->print(String("GET ") + reqPath + " HTTP/1.1\r\n" +
                "Host: " + serverIP + "\r\n" +
                "User-Agent: JarvisESP32/2.0\r\n" +
                "Connection: close\r\n\r\n");

  // Read HTTP headers & detect Transfer-Encoding: chunked
  bool isChunked = false;
  int httpStatus = 0;
  unsigned long hdrStart = millis();
  while (client->connected() && millis() - hdrStart < 10000) {
    String line = client->readStringUntil('\n');
    line.trim();
    if (line.startsWith("HTTP/")) {
      int sp = line.indexOf(' ');
      if (sp > 0) httpStatus = line.substring(sp + 1).toInt();
    }
    String low = line;
    low.toLowerCase();
    if (low.indexOf("transfer-encoding:") >= 0 && low.indexOf("chunked") >= 0) {
      isChunked = true;
    }
    if (line.length() == 0) break; // End of headers
  }

  if (httpStatus >= 400 || httpStatus == 0) {
    Serial.printf("[MUSIC] HTTP status=%d, aborting.\n", httpStatus);
    client->stop();
    updateOled("Music Error", "Stream not ready", "Reconnecting AI...");
    delay(800);
    connectWS();
    return;
  }

  Serial.printf("[MUSIC] Streaming (HTTP %d, chunked=%d)\n", httpStatus, (int)isChunked);
  state = IDLE;
  resetAudioRing();
  safeZeroSpeakerDma();
  state = PLAYING;
  updateOled("Playing Music", musicTitle, "Press PTT to Stop", aiLedState ? "LED: ON" : "LED: OFF");

  static uint8_t httpBuf[1024];
  uint8_t oddByte = 0;
  bool hasOddByte = false;
  size_t chunkRemaining = 0;
  bool userStopped = false;
  unsigned long lastDataMs = millis();

  while (state == PLAYING) {
    // Instant stop when user presses PTT (GPIO 19)
    if (digitalRead(PTT_PIN) == LOW) {
      delay(30);
      if (digitalRead(PTT_PIN) == LOW) {
        userStopped = true;
        Serial.println(F("[MUSIC] Stopped by PTT button."));
        break;
      }
    }

    int avail = client->available();
    if (avail <= 0) {
      if (!client->connected() || millis() - lastDataMs > 10000) break;
      delay(2);
      continue;
    }
    lastDataMs = millis();

    if (isChunked && chunkRemaining == 0) {
      String szLine = client->readStringUntil('\n');
      int semi = szLine.indexOf(';');
      if (semi >= 0) szLine = szLine.substring(0, semi); // Strip optional chunk extensions
      szLine.trim();
      if (szLine.length() == 0) continue;
      chunkRemaining = (size_t)strtoul(szLine.c_str(), NULL, 16);
      if (chunkRemaining == 0) break; // End of chunked stream
      avail = client->available();    // Refresh available bytes after consuming chunk header
      if (avail <= 0) {
        delay(1);
        continue;
      }
    }

    size_t maxCap = sizeof(httpBuf) - (hasOddByte ? 1 : 0);
    size_t toRead = min((size_t)avail, isChunked ? min(chunkRemaining, maxCap) : maxCap);
    if (toRead == 0) { delay(1); continue; }
    size_t offset = hasOddByte ? 1 : 0;
    if (hasOddByte) { httpBuf[0] = oddByte; hasOddByte = false; }
    int got = client->read(httpBuf + offset, toRead);
    if (got > 0) {
      if (isChunked) chunkRemaining -= got;
      size_t total = offset + got;
      if (total & 1) {
        oddByte = httpBuf[total - 1];
        hasOddByte = true;
        total--;
      }
      if (total > 0) pushAudioRing(httpBuf, total);
    }
  }

  client->stop();
  if (userStopped) {
    state = IDLE;
    resetAudioRing();
    safeZeroSpeakerDma();
    while (digitalRead(PTT_PIN) == LOW) delay(20);
  } else {
    // Natural end of song: let remaining ring buffer drain cleanly
    portENTER_CRITICAL(&ringMux);
    audioStreamEnded = true;
    if (!playbackStarted && ringCount >= 2) playbackStarted = true;
    portEXIT_CRITICAL(&ringMux);
    unsigned long drainWait = millis();
    while (state == PLAYING && millis() - drainWait < 3000) {
      if (digitalRead(PTT_PIN) == LOW) {
        state = IDLE;
        resetAudioRing();
        safeZeroSpeakerDma();
        break;
      }
      delay(20);
    }
    if (state == PLAYING) {
      state = IDLE;
      resetAudioRing();
      safeZeroSpeakerDma();
    }
  }

  digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
  updateOled("Music Stopped", "Reconnecting AI...", "Please wait...");
  connectWS();
}

// ════════════════════════════════════════════════════════════
//  MAIN SETUP & LOOP
// ════════════════════════════════════════════════════════════
void setup() {
  Serial.begin(115200);
  delay(400);

  digitalWrite(LED_PIN, LOW);
  pinMode(LED_PIN, OUTPUT);
  ledSet(false);
  pinMode(BTN_PIN, INPUT_PULLUP);
  pinMode(PTT_PIN, INPUT_PULLUP);

  Serial.println(F("\n=========================================="));
  Serial.println(F("   JARVIS ESP32 — Booting (PlatformIO)    "));
  Serial.println(F("=========================================="));

  initOled();

  setupWiFi();
  loadSpeakerVolume();
  setupMic();
  setupSpeaker();
  i2sSpkMutex = xSemaphoreCreateMutex();
  xTaskCreatePinnedToCore(audioPlaybackTask, "AudioPlay", 4096, NULL, 2, NULL, 1);
  connectWS();

  Serial.println(F("[Ready] Hold PTT (GPIO 19) to talk | Hold WiFi Btn (GPIO 23) 5s for WiFi Setup!"));
}

void loop() {
  if (startHttpMusicPending) {
    startHttpMusicPending = false;
    runHttpMusicStream();
    return;
  }

  // Safe OLED update triggered by background AudioPlay task when speech finishes
  if (oledReadyPending) {
    oledReadyPending = false;
    char foot[32];
    snprintf(foot, sizeof(foot), "LED:%s | Vol:%d%%", aiLedState ? "ON" : "OFF", (int)speakerVolume);
    updateOled("Status: Ready", "Hold PTT to talk", "Server: Connected", foot);
  }

  // 1. Always check PTT & WiFi Setup buttons FIRST (works even if WiFi/WS is offline!)
  checkHoldForWiFiSetup();

  // 2. Non-blocking WiFi reconnect every 8s if dropped
  if (WiFi.status() != WL_CONNECTED) {
    if (millis() - lastWifiAttempt >= 8000 || lastWifiAttempt == 0) {
      lastWifiAttempt = millis();
      Serial.println(F("[WiFi] Disconnected! Reconnecting..."));
      updateOled("WiFi Lost!", "Reconnecting...", "Hold D23 5s = Setup");
      String s, p;
      loadWiFiCreds(s, p);
      if (s.length() > 0) {
        WiFi.begin(s.c_str(), p.length() > 0 ? p.c_str() : NULL);
      } else {
        WiFi.reconnect();
      }
    }
    delay(20);
    return;
  }

  // 3. Non-blocking WebSocket reconnect every 4s if offline
  if (!wsConnected) {
    if (millis() - lastWsAttempt >= 4000 || lastWsAttempt == 0) {
      connectWS();
    }
    delay(20);
    return;
  }

  if (ws) ws->poll();
  delay(state == PLAYING ? 1 : 10);
}
