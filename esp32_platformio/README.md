# 🤖 JARVIS ESP32 — PlatformIO Project

Yeh project VS Code + PlatformIO ke liye tayyar kiya gaya hai, jisme aapke ESP32 I2S Mic, I2S Amplifier/Speaker, OLED display, aur native WiFi Captive Portal ka pura support shamil hai.

---

## 📌 Pinout Connections

| Component | Pin Name | ESP32 GPIO Pin | Hardware Notes |
|---|---|---|---|
| **LED** | `+ LED` | **GPIO 18** (`D18`) | Use a **220–330Ω series resistor** to GND |
| **OLED Display (I2C)** | `SDA` | **GPIO 4** (`D4`) | *Note: GPIO 21 (SDA) / GPIO 22 (SCL) recommended if rewiring (GPIO 15 is a strapping pin)* |
| | `SCL` | **GPIO 15** (`D15`) | 400 kHz I2C |
| | `VCC` | `3.3V` | |
| | `GND` | `GND` | |
| **I2S Mic (INMP441)** | `SD` (Data Out) | **GPIO 32** (`D32`) | Add a **100nF bypass capacitor** across `VDD`–`GND` close to mic |
| | `SCK` (BCLK) | **GPIO 26** (`D26`) | |
| | `WS` (LRCLK) | **GPIO 25** (`D25`) | |
| | `L/R` | `GND` | Left channel |
| | `VDD` | `3.3V` | |
| | `GND` | `GND` | |
| **I2S Amp (MAX98357A)**| `BCLK` | **GPIO 14** (`D14`) | Power `VIN` from **5V** with a **470µF electrolytic capacitor** across `VIN`–`GND` |
| | `LRCLK` | **GPIO 27** (`D27`) | |
| | `DIN` | **GPIO 33** (`D33`) | |
| | `VIN` | `5V` | Dedicated 5V recommended for clean loud speaker output |
| | `GND` | `GND` | |
| **Push-to-Talk (PTT)** | External Button | **GPIO 19** (`D19`) → `GND` | `INPUT_PULLUP` (default `HIGH`, press = `LOW`). Hold to speak (max 15s), or press while music plays to stop |
| **WiFi Reset** | On-board **BOOT** | **GPIO 0** | Hold **7 seconds** anytime (or **1.5s** at power-on) to open `Jarvis-Setup` hotspot |

---

## 🚀 PlatformIO se Upload kaise karein:

1. **VS Code open karein** with the **PlatformIO IDE extension** installed.
2. Open folder: `d:\AI\esp32_platformio`
3. Connect ESP32 via USB and run **Upload** (`pio run --target upload`).
4. Libraries (`ArduinoWebsockets`, `ArduinoJson`, `Adafruit SSD1306`, `Adafruit GFX Library`) PlatformIO automatically download aur compile kar lega.

---

## 🌐 First Time WiFi Setup (Native Captive Portal):
1. Pehli baar boot hone par (ya saved WiFi fail hone par) OLED par **"Setup Hotspot ON"** dikhega.
2. Apne phone ya laptop se connect karein:
   - **WiFi Name (SSID):** `Jarvis-Setup`
   - **Password:** `12345678`
3. Browser me automatically setup page open hoga (ya `http://192.168.4.1` kholein).
4. Apna 2.4GHz Home WiFi select karein aur Password dalein.
5. **Server Host / IP**, **Port**, aur optional **API Token** enter karke **Connect & Save** dabaein:
   - Local: e.g. `192.168.1.15` aur Port `8000`
   - Render: e.g. `your-app.onrender.com` aur Port `443`
6. ESP32 connect hote hi credentials Flash (`Preferences`) me save ho jate hain aur OLED par **"Status: Ready | Hold PTT to talk"** dikhega!
