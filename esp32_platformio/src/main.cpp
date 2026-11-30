/*
  ================================================================
   JARVIS ESP32 — PlatformIO AI Voice Assistant Client
  ================================================================
   Pinout (Exact as requested):
     - LED                : GPIO 18
     - OLED I2C SDA       : GPIO 4
     - OLED I2C SCL       : GPIO 15
     - I2S Mic (INMP441)  :
         * SCK (BCLK)     : GPIO 26
         * WS  (LRCLK)    : GPIO 25
         * SD  (DOUT)     : GPIO 32
         * L/R            : GND
     - I2S Amp (MAX98357A):
         * BCLK           : GPIO 14
         * LRCLK          : GPIO 27
         * DIN            : GPIO 33
     - Push to Talk Button: GPIO 0 (On-board BOOT button)
         * Hold to Speak
         * Hold 6s to Reset WiFi config

   Features:
     - 0.96" I2C OLED Display (SSD1306 128x64) Live Status
     - Auto Captive Portal (WiFiManager) with saved Server IP/Port
     - Full-duplex WebSocket audio streaming
     - AI IoT Smart LED control
  ================================================================
*/

#include <Arduino.h>
#include <WiFi.h>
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
#include <time.h>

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
#define BTN_PIN        0    // ESP32 On-board BOOT Button (Press & hold = Speak)

// OLED Display (I2C)
#define OLED_SDA       4
#define OLED_SCL      15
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
#define AUDIO_RING_SIZE 65536   // 64 KB RAM ring buffer (~2.05s of 16kHz audio)
#define PREBUFFER_BYTES 24576   // Buffer 24 KB (~770ms) before starting speaker

// ─────────────────── CONFIG DEFAULTS ────────────────────────
#define AP_NAME        "Jarvis-Setup"
#define AP_PASS        "12345678"
#define SERVER_IP_MAX  64
#define RESET_HOLD_MS  7000   // Hold BOOT button 7 seconds -> Open WiFi Setup AP

// ─────────────────── GLOBALS ────────────────────────────────
Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, OLED_RESET);
std::unique_ptr<WebsocketsClient> ws;
Preferences prefs;

bool wsConnected = false;
bool oledFound = false;
char serverIP[SERVER_IP_MAX] = "ai-wur3.onrender.com";
char serverPort[8]           = "443";
unsigned long lastWsAttempt   = 0;
unsigned long lastWifiAttempt = 0;

enum State { IDLE, RECORDING, WAITING, PLAYING };
volatile State state = IDLE;
volatile bool aiLedState = false;
volatile int speakerVolume = 80;       // 0..100%
volatile uint16_t volumeScale = 183;   // 0..256 fixed-point perceptual gain

// Audio Jitter / Ring Buffer Globals (Dual-task safe)
portMUX_TYPE ringMux = portMUX_INITIALIZER_UNLOCKED;
static uint8_t audioRing[AUDIO_RING_SIZE];
volatile size_t ringHead = 0;
volatile size_t ringTail = 0;
volatile size_t ringCount = 0;
volatile bool playbackStarted = false;
volatile bool audioStreamEnded = false;
volatile bool oledReadyPending = false;
volatile uint32_t underrunCount = 0;

// Living Companion Robot Eyes & Phone HUD State
enum EyeMood { EYE_NORMAL, EYE_LISTENING, EYE_THINKING, EYE_SPEAKING, EYE_SAD };
bool ntpConfigured = false;
unsigned long nextBlinkMs = 3000;
unsigned long blinkUntilMs = 0;
unsigned long nextLookMs = 2200;
int8_t lookOffsetX = 0;
int8_t lookOffsetY = 0;
unsigned long lastOledAnimMs = 0;
unsigned long oledHoldTextUntilMs = 0;
unsigned long hudUntilMs = 0;
bool hudIsVolume = true;
int hudPercent = 80;
bool hudLedOn = false;

// ════════════════════════════════════════════════════════════
//  OLED PHONE STATUS BAR + ANIMATED AI ROBOT EYES
// ════════════════════════════════════════════════════════════
void drawStatusBar() {
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);

  // Top-Left: Live IST Clock (or JARVIS before NTP sync)
  struct tm timeinfo;
  display.setCursor(2, 2);
  if (ntpConfigured && getLocalTime(&timeinfo, 0)) {
    char tbuf[8];
    snprintf(tbuf, sizeof(tbuf), "%02d:%02d", timeinfo.tm_hour, timeinfo.tm_min);
    display.print(tbuf);
  } else {
    display.print(F("JARVIS"));
  }

  // LED mini glowing bulb icon (x=48) when Room Light is ON
  if (aiLedState) {
    display.fillCircle(49, 6, 2, SSD1306_WHITE);
    display.drawPixel(49, 2, SSD1306_WHITE);
    display.drawPixel(49, 10, SSD1306_WHITE);
    display.drawPixel(45, 6, SSD1306_WHITE);
    display.drawPixel(53, 6, SSD1306_WHITE);
  }

  // Volume percentage badge (x=60..88)
  char vbuf[8];
  if (speakerVolume == 0) snprintf(vbuf, sizeof(vbuf), "MUTE");
  else snprintf(vbuf, sizeof(vbuf), "V%d%%", (int)speakerVolume);
  display.setCursor(59, 2);
  display.print(vbuf);

  // Server link cloud/badge icon (x=95..109)
  if (wsConnected) {
    display.fillRoundRect(95, 2, 13, 9, 2, SSD1306_WHITE);
    display.setTextColor(SSD1306_BLACK);
    display.setCursor(96, 3);
    display.print(F("OK"));
    display.setTextColor(SSD1306_WHITE);
  } else {
    display.drawRoundRect(95, 2, 13, 9, 2, SSD1306_WHITE);
    display.setCursor(99, 3);
    display.print(F("!"));
  }

  // WiFi 4-bar signal meter (x=113..126)
  if (WiFi.status() == WL_CONNECTED) {
    long rssi = WiFi.RSSI();
    int bars = (rssi > -55) ? 4 : (rssi > -67) ? 3 : (rssi > -78) ? 2 : 1;
    for (int b = 0; b < 4; b++) {
      int h = 2 + b * 2;
      int bx = 113 + b * 3;
      int by = 10 - h;
      if (b < bars) display.fillRect(bx, by, 2, h, SSD1306_WHITE);
      else          display.drawPixel(bx, 9, SSD1306_WHITE);
    }
  } else {
    display.drawLine(115, 3, 122, 10, SSD1306_WHITE);
    display.drawLine(122, 3, 115, 10, SSD1306_WHITE);
  }

  display.drawLine(0, 13, 127, 13, SSD1306_WHITE);
}

void drawCenteredText(const char* text, int y) {
  if (!text || strlen(text) == 0) return;
  int len = strlen(text);
  int maxChars = 21;
  char buf[24];
  if (len > maxChars) {
    strncpy(buf, text, maxChars - 2);
    buf[maxChars - 2] = '.';
    buf[maxChars - 1] = '.';
    buf[maxChars] = '\0';
    len = maxChars;
  } else {
    strcpy(buf, text);
  }
  int x = (128 - len * 6) / 2;
  if (x < 0) x = 0;
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(x, y);
  display.print(buf);
}

void drawRobotEyes(EyeMood mood, const char* caption = nullptr) {
  if (!oledFound) return;
  display.clearDisplay();
  drawStatusBar();

  // 2-Second Phone HUD Overlay (Volume slider / LED toggle popup)
  if (hudUntilMs > millis()) {
    display.drawRoundRect(10, 19, 108, 38, 6, SSD1306_WHITE);
    if (hudIsVolume) {
      char t[24];
      if (hudPercent == 0) snprintf(t, sizeof(t), "VOLUME : MUTE");
      else snprintf(t, sizeof(t), "VOLUME : %d%%", hudPercent);
      drawCenteredText(t, 25);
      display.drawRoundRect(20, 39, 88, 10, 3, SSD1306_WHITE);
      int fillW = (84 * hudPercent) / 100;
      if (fillW > 0) display.fillRoundRect(22, 41, fillW, 6, 2, SSD1306_WHITE);
    } else {
      drawCenteredText(hudLedOn ? "ROOM LIGHT : ON" : "ROOM LIGHT : OFF", 28);
      if (hudLedOn) display.fillCircle(64, 45, 5, SSD1306_WHITE);
      else          display.drawCircle(64, 45, 5, SSD1306_WHITE);
    }
    display.display();
    return;
  }

  const int cxL = 41;
  const int cxR = 87;
  const int cy  = 34;

  if (mood == EYE_NORMAL) {
    bool blinking = (millis() < blinkUntilMs);
    if (blinking) {
      display.fillRoundRect(cxL - 13, cy - 1, 26, 3, 1, SSD1306_WHITE);
      display.fillRoundRect(cxR - 13, cy - 1, 26, 3, 1, SSD1306_WHITE);
    } else {
      int ox = lookOffsetX;
      int oy = lookOffsetY;
      display.fillRoundRect(cxL - 13 + ox, cy - 11 + oy, 26, 22, 6, SSD1306_WHITE);
      display.fillRoundRect(cxR - 13 + ox, cy - 11 + oy, 26, 22, 6, SSD1306_WHITE);
      // Cute dark eye shine dot
      display.fillCircle(cxL - 4 + ox, cy - 4 + oy, 2, SSD1306_BLACK);
      display.fillCircle(cxR - 4 + ox, cy - 4 + oy, 2, SSD1306_BLACK);
    }
  } else if (mood == EYE_LISTENING) {
    // Wide alert eyes
    display.fillRoundRect(cxL - 15, cy - 13, 30, 26, 8, SSD1306_WHITE);
    display.fillRoundRect(cxR - 15, cy - 13, 30, 26, 8, SSD1306_WHITE);
    display.fillCircle(cxL, cy, 4, SSD1306_BLACK);
    display.fillCircle(cxR, cy, 4, SSD1306_BLACK);
    display.fillCircle(cxL + 2, cy - 2, 1, SSD1306_WHITE);
    display.fillCircle(cxR + 2, cy - 2, 1, SSD1306_WHITE);
  } else if (mood == EYE_THINKING) {
    // Curious half-squinted eyes glancing left/right with animated dots
    int step = (millis() / 350) % 4;
    int gx = (step == 1) ? -4 : (step == 3) ? 4 : 0;
    display.fillRoundRect(cxL - 13 + gx, cy - 9, 26, 13, 5, SSD1306_WHITE);
    display.fillRoundRect(cxR - 13 + gx, cy - 9, 26, 13, 5, SSD1306_WHITE);
  } else if (mood == EYE_SPEAKING) {
    // Happy smiling curved eyes (^  ^)
    display.fillCircle(cxL, cy + 4, 13, SSD1306_WHITE);
    display.fillCircle(cxR, cy + 4, 13, SSD1306_WHITE);
    display.fillCircle(cxL, cy + 9, 12, SSD1306_BLACK);
    display.fillCircle(cxR, cy + 9, 12, SSD1306_BLACK);
    display.fillRect(cxL - 15, cy + 6, 30, 14, SSD1306_BLACK);
    display.fillRect(cxR - 15, cy + 6, 30, 14, SSD1306_BLACK);
  } else if (mood == EYE_SAD) {
    // Droopy offline/error eyes
    display.fillRoundRect(cxL - 13, cy - 7, 26, 16, 5, SSD1306_WHITE);
    display.fillRoundRect(cxR - 13, cy - 7, 26, 16, 5, SSD1306_WHITE);
    display.fillTriangle(cxL - 14, cy - 8, cxL + 2, cy - 8, cxL - 14, cy + 2, SSD1306_BLACK);
    display.fillTriangle(cxR + 14, cy - 8, cxR - 2, cy - 8, cxR + 14, cy + 2, SSD1306_BLACK);
  }

  if (caption && strlen(caption) > 0) {
    drawCenteredText(caption, 54);
  } else if (mood == EYE_NORMAL) {
    drawCenteredText(wsConnected ? "Ready | Hold BOOT" : "Connecting Server...", 54);
  }

  display.display();
}

void tickRobotEyes() {
  if (!oledFound) return;
  if (state == PLAYING || state == RECORDING) return; // Never touch I2C during live audio!
  unsigned long now = millis();
  if (now < oledHoldTextUntilMs) return;

  if (hudUntilMs > 0 && now >= hudUntilMs) {
    hudUntilMs = 0;
    lastOledAnimMs = 0; // Force immediate redraw when HUD closes
  }

  // Blink scheduler (every 3.0 - 4.5s for 140ms)
  if (now >= nextBlinkMs) {
    blinkUntilMs = now + 140;
    nextBlinkMs = now + 3000 + (now % 1600);
    lastOledAnimMs = 0;
  }

  // Glance left / center / right every ~2.5s
  if (now >= nextLookMs) {
    int r = (now / 13) % 4;
    lookOffsetX = (r == 0) ? -5 : (r == 1) ? 5 : 0;
    lookOffsetY = (r == 2) ? -2 : 0;
    nextLookMs = now + 2200 + (now % 1400);
    lastOledAnimMs = 0;
  }

  unsigned long refreshInterval = (now < blinkUntilMs || hudUntilMs > now) ? 80 : (state == WAITING ? 350 : 400);
  if (now - lastOledAnimMs < refreshInterval) return;
  lastOledAnimMs = now;

  if (state == WAITING) {
    int dots = (now / 350) % 4;
    const char* cap = (dots == 0) ? "Thinking" : (dots == 1) ? "Thinking." : (dots == 2) ? "Thinking.." : "Thinking...";
    drawRobotEyes(EYE_THINKING, cap);
  } else if (WiFi.status() != WL_CONNECTED) {
    drawRobotEyes(EYE_SAD, "WiFi Lost - Retrying");
  } else if (!wsConnected) {
    drawRobotEyes(EYE_SAD, "Server Offline...");
  } else {
    drawRobotEyes(EYE_NORMAL);
  }
}

void updateOled(const char* title, const char* line1 = "", const char* line2 = "", const char* line3 = "") {
  if (!oledFound) return;

  // Deduplicate identical consecutive screens to prevent OLED flicker
  static char lastScreen[160] = "";
  char curScreen[160];
  snprintf(curScreen, sizeof(curScreen), "%s|%s|%s|%s",
           title ? title : "", line1 ? line1 : "", line2 ? line2 : "", line3 ? line3 : "");
  if (strcmp(lastScreen, curScreen) == 0) return;
  strncpy(lastScreen, curScreen, sizeof(lastScreen) - 1);
  lastScreen[sizeof(lastScreen) - 1] = '\0';

  display.clearDisplay();
  drawStatusBar();

  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 17);
  display.println(title);

  if (line1 && strlen(line1) > 0) {
    display.setCursor(0, 29);
    display.println(line1);
  }
  if (line2 && strlen(line2) > 0) {
    display.setCursor(0, 41);
    display.println(line2);
  }
  if (line3 && strlen(line3) > 0) {
    display.setCursor(0, 53);
    display.println(line3);
  }

  display.display();
}

void initOled() {
  Wire.begin(OLED_SDA, OLED_SCL);
  Wire.setClock(400000); // 400kHz fast I2C so OLED draws don't stall WS audio
  if (display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    oledFound = true;
  } else if (display.begin(SSD1306_SWITCHCAPVCC, 0x3D)) {
    oledFound = true;
  }

  if (oledFound) {
    display.clearDisplay();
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
  prefs.putString("ip",   serverIP);
  prefs.putString("port", serverPort);
  prefs.end();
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
  String ip   = prefs.getString("ip",   serverIP);
  String port = prefs.getString("port", serverPort);
  prefs.end();
  if (ip == "192.168.1.100" || ip.length() == 0) {
    ip = "ai-wur3.onrender.com";
    port = "443";
  }
  ip.toCharArray(serverIP, SERVER_IP_MAX);
  port.toCharArray(serverPort, 8);
  normalizeServerConfig();
}

void saveWiFiCreds(const String& ssid, const String& pass) {
  if (ssid.length() == 0) return;
  prefs.begin("jarvis", false);
  size_t sLen = prefs.putString("ssid", ssid);
  size_t pLen = prefs.putString("pass", pass);
  prefs.end();
  Serial.printf("[WiFi] Saved to Flash -> SSID: '%s' (sLen=%u, pLen=%u)\n",
                ssid.c_str(), (unsigned)sLen, (unsigned)pLen);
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
  page += F("<div class='row'><a class='btn ghost' href='/?scan=1'>Scan Again</a><button class='btn primary' type='submit'>Connect &amp; Save</button></div>");
  page += F("</form></div><script>function pick(s){document.getElementById('ssid').value=s;}</script></body></html>");
  return page;
}

String scanNetworksHtml() {
  int n = WiFi.scanComplete();
  if (n == WIFI_SCAN_RUNNING) {
    // Still scanning — return a lightweight "please wait" placeholder
    return F("<div class='net' style='color:#aaa;text-align:center;padding:14px'>&#128269; Scanning... page will refresh</div>");
  }
  if (n <= 0) {
    // Start a fresh async scan for next reload, return empty message
    WiFi.scanNetworks(true, false);
    return F("<div class='net' style='color:#777'>No WiFi found. Tap Scan Again.</div>");
  }
  String html;
  for (int i = 0; i < n && i < 15; i++) {
    String s = WiFi.SSID(i);
    if (s.length() == 0) continue;
    String esc = htmlEscape(s);
    html += F("<div class='net' onclick=\"pick('"); html += esc; html += F("')\"><span>&#128246; "); html += esc; html += F("</span><span style='color:#888'>");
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

  // Start async scan IMMEDIATELY — results ready by the time user opens browser
  WiFi.scanNetworks(true, false);
  String cachedNets = F("<div class='net' style='color:#aaa;text-align:center;padding:14px'>&#128269; Scanning WiFi...</div>");
  DNSServer dnsServer;
  dnsServer.start(53, "*", WiFi.softAPIP());

  WebServer portal(80);
  bool portalConnected = false;

  portal.on("/", HTTP_GET, [&]() {
    if (portal.hasArg("scan")) {
      // User pressed "Scan Again" — start fresh async scan
      WiFi.scanDelete();
      WiFi.scanNetworks(true, false);
      cachedNets = F("<div class='net' style='color:#aaa;text-align:center;padding:14px'>&#128269; Scanning WiFi...</div>");
    }
    // Update cache if scan is now complete
    int scanState = WiFi.scanComplete();
    if (scanState >= 0) {
      cachedNets = scanNetworksHtml(); // Results ready, build list & free scan RAM
    } else if (scanState == WIFI_SCAN_RUNNING) {
      // Still scanning: return fast page with auto-refresh every 2s
      String fastPage = F("<!DOCTYPE html><html><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'>");
      fastPage += F("<meta http-equiv='refresh' content='2'><title>Jarvis WiFi Setup</title>");
      fastPage += F("<style>body{background:#080808;color:#e8e8e8;font-family:system-ui;display:flex;justify-content:center;padding:30px}");
      fastPage += F(".card{max-width:420px;width:100%;background:#141414;border:1px solid #262626;border-radius:14px;padding:24px;text-align:center}");
      fastPage += F("h2{color:#D41514;letter-spacing:1.5px}p{color:#888}</style></head><body><div class='card'>");
      fastPage += F("<h2>JARVIS WIFI SETUP</h2><p>&#128269; Scanning for WiFi networks...<br><br>Page will refresh automatically in 2 seconds.</p></div></body></html>");
      portal.sendHeader("Connection", "close");
      portal.send(200, "text/html", fastPage);
      return;
    }
    portal.sendHeader("Connection", "close");
    portal.send(200, "text/html", buildSetupPage(cachedNets));
  });

  // Captive portal triggers for Android / iOS / Windows (redirect to / cleanly)
  auto sendRedirect = [&]() {
    portal.sendHeader("Connection", "close");
    portal.sendHeader("Location", String("http://") + WiFi.softAPIP().toString() + "/", true);
    portal.send(302, "text/plain", "");
  };
  portal.on("/generate_204", HTTP_GET, sendRedirect);
  portal.on("/hotspot-detect.html", HTTP_GET, sendRedirect);
  portal.on("/ncsi.txt", HTTP_GET, sendRedirect);
  portal.onNotFound(sendRedirect);

  portal.on("/save", HTTP_POST, [&]() {
    String ssid = portal.arg("ssid");
    String pass = portal.arg("pass");
    String host = portal.arg("host");
    String port = portal.arg("port");
    ssid.trim();

    if (ssid.length() == 0) {
      portal.send(200, "text/html", buildSetupPage(cachedNets, "Please enter a valid WiFi name (SSID)."));
      return;
    }

    if (host.length() > 0) host.toCharArray(serverIP, SERVER_IP_MAX);
    if (port.length() > 0) port.toCharArray(serverPort, 8);
    saveServerConfig();

    // ── FIX: Copy ssid/pass to char arrays BEFORE WiFi.begin() ──
    // String objects from portal.arg() may get invalidated; char buffers are safe
    char credSsid[64] = {0};
    char credPass[64] = {0};
    ssid.toCharArray(credSsid, sizeof(credSsid));
    pass.toCharArray(credPass, sizeof(credPass));
    Serial.printf("[Portal] SAVING CREDS: ssid='%s' pass_len=%d\n", credSsid, (int)pass.length());

    char ssidLine[32];
    snprintf(ssidLine, sizeof(ssidLine), "SSID: %.20s", credSsid);
    updateOled("Testing WiFi...", ssidLine, "Connecting...", "Please wait");

    WiFi.persistent(true);   // Let ESP32 NVS also cache creds as backup
    WiFi.disconnect(false);
    delay(300);
    WiFi.begin(credSsid, credPass[0] != '\0' ? credPass : NULL);

    unsigned long startMs = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - startMs < 15000) {
      delay(300);
    }

    if (WiFi.status() == WL_CONNECTED) {
      // Save IMMEDIATELY using our own Preferences so it survives all reboots
      saveWiFiCreds(String(credSsid), String(credPass));

      String okHtml = F("<!DOCTYPE html><html><body style='background:#080808;color:#22c55e;font-family:system-ui;padding:30px;text-align:center'>");
      okHtml += F("<h2>&#9989; Connected!</h2><p style='color:#ccc'>ESP32 connected to <b>"); okHtml += htmlEscape(ssid); okHtml += F("</b></p>");
      okHtml += F("<p style='color:#888'>IP: "); okHtml += WiFi.localIP().toString(); okHtml += F("<br>Closing Jarvis-Setup Hotspot...</p></body></html>");
      portal.sendHeader("Connection", "close");
      portal.send(200, "text/html", okHtml);
      delay(900);
      portalConnected = true;
    } else {
      WiFi.disconnect(false);
      updateOled("Wrong Password?", apLine, passLine, "Try again on browser");
      Serial.println(F("[Portal] Connection failed. Keeping portal open."));
      portal.sendHeader("Connection", "close");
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
    // ── FIX: Update OLED ONCE per attempt (not every 500ms tick) ──
    updateOled("Connecting WiFi...", ssidLine, tryLine, "Hold BOOT 7s=Setup");
    Serial.printf("[WiFi] Attempt %d/%d -> %s\n", attempt, maxAttempts, ssid.c_str());

    if (attempt > 1) {
      WiFi.disconnect(false);
      delay(300);
    }
    WiFi.begin(ssid.c_str(), pass.length() > 0 ? pass.c_str() : NULL);

    // Wait up to 6.5 seconds per attempt — no extra OLED calls inside the loop
    for (int w = 0; w < 13; w++) {
      if (WiFi.status() == WL_CONNECTED) {
        return true;
      }
      // Allow forcing portal anytime by holding BOOT for 7s during retries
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

  // Require continuous 1.5s hold at boot to wipe WiFi (prevents accidental boot glitches)
  pinMode(BTN_PIN, INPUT_PULLUP);
  if (digitalRead(BTN_PIN) == LOW) {
    unsigned long bootHold = millis();
    while (digitalRead(BTN_PIN) == LOW && millis() - bootHold < 1500) {
      delay(50);
    }
    if (millis() - bootHold >= 1500) {
      Serial.println(F("[WiFi] BOOT held 1.5s at power-on -> Clearing saved WiFi!"));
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

  configTime(19800, 0, "pool.ntp.org", "time.google.com"); // IST +5:30 live clock
  ntpConfigured = true;
  delay(700); // Let user read IP calmly before switching to Robot Eyes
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
    configTime(19800, 0, "pool.ntp.org", "time.google.com");
    ntpConfigured = true;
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
    if (!playbackStarted && (countSnap >= PREBUFFER_BYTES || (endedSnap && countSnap > 0))) {
      playbackStarted = true;
    }
    startedSnap = playbackStarted;
    portEXIT_CRITICAL(&ringMux);

    if (!startedSnap) {
      vTaskDelay(pdMS_TO_TICKS(5));
      continue;
    }

    if (countSnap == 0) {
      if (endedSnap) {
        vTaskDelay(pdMS_TO_TICKS(280)); // Drain 256ms hardware DMA tail cleanly
        i2s_zero_dma_buffer(I2S_SPK_PORT);
        uint32_t drops = underrunCount;
        resetAudioRing();
        state = IDLE;
        digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
        oledReadyPending = true;
        Serial.printf("[Audio] Playback complete. Underruns=%lu\n", (unsigned long)drops);
      } else {
        underrunCount++;
        vTaskDelay(pdMS_TO_TICKS(4));
      }
      continue;
    }

    size_t toCopy = (countSnap > sizeof(txChunk)) ? sizeof(txChunk) : countSnap;
    if (toCopy >= 2) toCopy &= ~((size_t)1); // Keep 16-bit PCM sample alignment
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
    i2s_write(I2S_SPK_PORT, txChunk, toCopy, &written, portMAX_DELAY);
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

  StaticJsonDocument<384> doc;
  if (deserializeJson(doc, msg.data()) != DeserializationError::Ok) return;
  const char* type = doc["type"] | "";

  if (strcmp(type, "status") == 0) {
    const char* txt = doc["text"] | "";
    Serial.printf("[Status] %s\n", txt);
    if (strcmp(txt, "Thinking...") == 0) {
      state = WAITING;
      drawRobotEyes(EYE_THINKING, "Thinking...");
    } else if (strcmp(txt, "Ready") == 0) {
      state = IDLE;
      digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
      drawRobotEyes(EYE_NORMAL);
    }
  } else if (strcmp(type, "audio_start") == 0) {
    const char* textSnippet = doc["text"] | "";
    Serial.printf("[Jarvis Speaking] %s...\n", textSnippet);
    oledReadyPending = false;
    resetAudioRing();
    i2s_zero_dma_buffer(I2S_SPK_PORT);
    state = PLAYING;
    drawRobotEyes(EYE_SPEAKING, textSnippet);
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
      hudIsVolume = false;
      hudLedOn = on;
      hudUntilMs = millis() + 2200;
      if (state == IDLE) drawRobotEyes(EYE_NORMAL);
    } else if (strcmp(action, "volume") == 0) {
      int level = doc["level"] | 80;
      setSpeakerVolume(level, true);
      hudIsVolume = true;
      hudPercent = speakerVolume;
      hudUntilMs = millis() + 2200;
      if (state == IDLE) drawRobotEyes(EYE_NORMAL);
    } else if (strcmp(action, "stop_audio") == 0) {
      state = IDLE;
      resetAudioRing();
      i2s_zero_dma_buffer(I2S_SPK_PORT);
      digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
      drawRobotEyes(EYE_NORMAL, "Stopped");
      oledHoldTextUntilMs = millis() + 1000;
      Serial.println(F("[Audio] Stopped by server command."));
    }
  }
}

void onWsEvent(WebsocketsEvent event, String data) {
  if (event == WebsocketsEvent::ConnectionOpened) {
    wsConnected = true;
    Serial.println(F("[WS] Connected to Jarvis Server!"));
    drawRobotEyes(EYE_NORMAL, "Server Connected!");
    oledHoldTextUntilMs = millis() + 1200;
  } else if (event == WebsocketsEvent::ConnectionClosed) {
    wsConnected = false;
    state = IDLE;
    resetAudioRing();
    i2s_zero_dma_buffer(I2S_SPK_PORT);
    Serial.println(F("[WS] Connection lost."));
    drawRobotEyes(EYE_SAD, "Server Offline...");
  } else if (event == WebsocketsEvent::GotPing) {
    if (ws) ws->pong();
  }
}

void connectWS() {
  lastWsAttempt = millis();
  normalizeServerConfig();
  int port = atoi(serverPort);
  bool useSSL = (port == 443);

  Serial.printf("[WS] Connecting (%s) to %s:%d/ws...\n", useSSL ? "wss" : "ws", serverIP, port);

  ws.reset(useSSL
    ? new WebsocketsClient(std::make_shared<InsecureSslTcpClient>())
    : new WebsocketsClient());

  ws->onMessage(onWsMessage);
  ws->onEvent(onWsEvent);

  static bool firstWsTry = true;
  if (firstWsTry) {
    drawRobotEyes(EYE_THINKING, useSSL ? "Connecting WSS..." : "Connecting WS...");
    firstWsTry = false;
  }

  if (!ws->connect(serverIP, port, "/ws")) {
    Serial.println(F("[WS] Failed to connect. Will retry in 4s..."));
    drawRobotEyes(EYE_SAD, "Server Retry in 4s");
    oledHoldTextUntilMs = millis() + 2500;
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

  Serial.println(F("[MIC] Recording started... (Release BOOT to send, hold 7s = WiFi Setup)"));
  state = RECORDING;
  drawRobotEyes(EYE_LISTENING, "Listening... Speak!");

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

  while (digitalRead(BTN_PIN) == LOW) {
    if (millis() - recStart >= RESET_HOLD_MS) {
      ws->send("{\"type\":\"end_audio\"}");
      digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
      state = IDLE;
      return false; // Trigger 7s WiFi Setup Portal!
    }

    bytesRead = 0;
    i2s_read(I2S_MIC_PORT, rawBuf, sizeof(rawBuf), &bytesRead, portMAX_DELAY);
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

  ws->send("{\"type\":\"end_audio\"}");
  digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);

  Serial.printf("[MIC] Done (%d chunks, maxPeak=%ld)\n", chunkCount, (long)sessionMaxPeak);
  if (sessionMaxPeak < 80) {
    state = IDLE;
    Serial.println(F("[MIC] WARNING: Zero/silent mic signal! Check SD=32 SCK=26 WS=25 VDD=3.3V"));
    drawRobotEyes(EYE_SAD, "No Mic Signal!");
    oledHoldTextUntilMs = millis() + 2500;
    return true;
  }

  state = WAITING;
  drawRobotEyes(EYE_THINKING, "Thinking...");
  return true;
}

// ════════════════════════════════════════════════════════════
//  7-SECOND BOOT BUTTON HOLD CHECK (Works anytime!)
// ════════════════════════════════════════════════════════════
void checkHoldForWiFiSetup() {
  if (digitalRead(BTN_PIN) != LOW) return;
  delay(40); // Debounce
  if (digitalRead(BTN_PIN) != LOW) return;

  // If currently playing audio/music, pressing BOOT stops playback immediately!
  if (state == PLAYING) {
    state = IDLE;
    resetAudioRing();
    i2s_zero_dma_buffer(I2S_SPK_PORT);
    digitalWrite(LED_PIN, aiLedState ? HIGH : LOW);
    if (wsConnected && ws) ws->send("{\"type\":\"stop_audio\"}");
    drawRobotEyes(EYE_NORMAL, "Stopped");
    oledHoldTextUntilMs = millis() + 1000;
    Serial.println(F("[Audio] Stopped by BOOT button."));
    while (digitalRead(BTN_PIN) == LOW) { delay(20); }
    return;
  }

  // If online & ready, record voice normally (holding >= 7s cancels & opens WiFi setup)
  if (WiFi.status() == WL_CONNECTED && wsConnected && state == IDLE) {
    bool normalFinish = recordAndSend();
    if (!normalFinish) {
      openWiFiSetupPortal();
    }
    return;
  }

  // If offline (WiFi lost or WS failed), immediately show 7-second countdown on OLED!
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

  // Released early before 7 seconds
  updateOled("Setup Cancelled", "Resuming...", serverIP);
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

  Serial.println(F("\n=========================================="));
  Serial.println(F("   JARVIS ESP32 — Booting (PlatformIO)    "));
  Serial.println(F("=========================================="));

  initOled();

  setupWiFi();
  loadSpeakerVolume();
  setupMic();
  setupSpeaker();
  xTaskCreatePinnedToCore(audioPlaybackTask, "AudioPlay", 4096, NULL, 2, NULL, 1);
  connectWS();

  Serial.println(F("[Ready] Hold BOOT to talk | Hold 7s for WiFi Setup!"));
}

void loop() {
  // Safe OLED update triggered by background AudioPlay task when speech finishes
  if (oledReadyPending) {
    oledReadyPending = false;
    drawRobotEyes(EYE_NORMAL);
  }

  // 1. Always check BOOT button FIRST (works even if WiFi/WS is offline!)
  checkHoldForWiFiSetup();

  // 2. Non-blocking WiFi reconnect every 8s if dropped
  if (WiFi.status() != WL_CONNECTED) {
    if (millis() - lastWifiAttempt >= 8000 || lastWifiAttempt == 0) {
      lastWifiAttempt = millis();
      Serial.println(F("[WiFi] Disconnected! Reconnecting..."));
      drawRobotEyes(EYE_SAD, "WiFi Lost - Retrying");
      String s, p;
      loadWiFiCreds(s, p);
      if (s.length() > 0) {
        WiFi.begin(s.c_str(), p.length() > 0 ? p.c_str() : NULL);
      } else {
        WiFi.reconnect();
      }
    }
    tickRobotEyes();
    delay(20);
    return;
  }

  // 3. Non-blocking WebSocket reconnect every 4s if offline
  if (!wsConnected) {
    if (millis() - lastWsAttempt >= 4000 || lastWsAttempt == 0) {
      connectWS();
    }
    tickRobotEyes();
    delay(20);
    return;
  }

  if (ws) {
    ws->poll();
    if (state == PLAYING) ws->poll();
  }
  tickRobotEyes();
  delay(state == PLAYING ? 1 : 10);
}
