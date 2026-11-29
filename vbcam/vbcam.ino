/*
  Volleyball VAR - camera firmware
  Board: Freenove ESP32-WROVER CAM (FNK0060)

  Arduino IDE settings:
    Board:            "ESP32 Wrover Module"
    Partition Scheme: "Huge APP (3MB No OTA/1MB SPIFFS)"
    PSRAM:            "Enabled" (if the option exists)
    Upload speed:     921600 (drop to 460800 if upload fails)

  Each camera streams MJPEG at  http://<camera-ip>:81/stream
  Status/preview page:           http://<camera-ip>/
  Single snapshot:               http://<camera-ip>/capture

  For every extra camera: change CAM_ID (1..6) and upload again.
*/

#include "esp_camera.h"
#include <WiFi.h>
#include <ESPmDNS.h>
#include "esp_http_server.h"
#include "esp_timer.h"
#include "img_converters.h"

// ===================== EDIT THESE =====================
const char* WIFI_SSID = "YOUR_WIFI_NAME";
const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";
#define CAM_ID 1            // 1..6 - must be different on every camera

// Picture size vs speed:
//   FRAMESIZE_VGA  (640x480)  -> ~20-25 fps   <- best balance for VAR
//   FRAMESIZE_SVGA (800x600)  -> ~15-20 fps
//   FRAMESIZE_HD   (1280x720) -> ~8-12 fps
#define FRAME_SIZE   FRAMESIZE_VGA
#define JPEG_QUALITY 12     // 10 = better image / bigger, 15 = smaller / faster
#define FLIP_IMAGE   false  // set true if the camera is mounted upside-down
// Used only if the camera can't make JPEG itself (clone sensors):
//   FRAMESIZE_QVGA (320x240) -> faster    FRAMESIZE_VGA (640x480) -> sharper but slower
#define SW_FRAME_SIZE FRAMESIZE_QVGA
// ======================================================

// Freenove ESP32-WROVER CAM pin map
#define PWDN_GPIO_NUM    -1
#define RESET_GPIO_NUM   -1
#define XCLK_GPIO_NUM    21
#define SIOD_GPIO_NUM    26
#define SIOC_GPIO_NUM    27
#define Y9_GPIO_NUM      35
#define Y8_GPIO_NUM      34
#define Y7_GPIO_NUM      39
#define Y6_GPIO_NUM      36
#define Y5_GPIO_NUM      19
#define Y4_GPIO_NUM      18
#define Y3_GPIO_NUM       5
#define Y2_GPIO_NUM       4
#define VSYNC_GPIO_NUM   25
#define HREF_GPIO_NUM    23
#define PCLK_GPIO_NUM    22
#define LED_PIN           2   // blue onboard LED

#define PART_BOUNDARY "vbframe"
static const char* STREAM_CONTENT_TYPE = "multipart/x-mixed-replace;boundary=" PART_BOUNDARY;
static const char* STREAM_BOUNDARY     = "\r\n--" PART_BOUNDARY "\r\n";
static const char* STREAM_PART         = "Content-Type: image/jpeg\r\nContent-Length: %u\r\nX-Timestamp-Us: %lld\r\n\r\n";

httpd_handle_t web_httpd = NULL;
httpd_handle_t stream_httpd = NULL;
volatile float stream_fps = 0;
bool sw_jpeg = false;   // true when the sensor cannot make JPEG itself (clone cameras)

// Gets one JPEG frame. If the camera only gives raw pixels, the ESP32 encodes it.
// Call release_jpeg() afterwards.
static bool get_jpeg(camera_fb_t** fb, uint8_t** buf, size_t* len) {
  *fb = esp_camera_fb_get();
  if (!*fb) return false;
  if ((*fb)->format == PIXFORMAT_JPEG) {
    *buf = (*fb)->buf;
    *len = (*fb)->len;
    return true;
  }
  bool ok = frame2jpg(*fb, 50, buf, len);
  esp_camera_fb_return(*fb);
  *fb = NULL;
  return ok;
}

static void release_jpeg(camera_fb_t* fb, uint8_t* buf) {
  if (fb) esp_camera_fb_return(fb);
  else if (buf) free(buf);
}

// ---------- MJPEG stream (port 81) ----------
static esp_err_t stream_handler(httpd_req_t* req) {
  esp_err_t res = httpd_resp_set_type(req, STREAM_CONTENT_TYPE);
  if (res != ESP_OK) return res;
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");

  char part_buf[128];
  int64_t last = esp_timer_get_time();
  int frames = 0;

  while (true) {
    camera_fb_t* fb = NULL;
    uint8_t* jpg = NULL;
    size_t jlen = 0;
    if (!get_jpeg(&fb, &jpg, &jlen)) {
      Serial.println("Camera capture failed");
      release_jpeg(fb, jpg);
      res = ESP_FAIL;
      break;
    }
    int64_t ts = esp_timer_get_time();
    size_t hlen = snprintf(part_buf, sizeof(part_buf), STREAM_PART, (unsigned)jlen, (long long)ts);

    res = httpd_resp_send_chunk(req, STREAM_BOUNDARY, strlen(STREAM_BOUNDARY));
    if (res == ESP_OK) res = httpd_resp_send_chunk(req, part_buf, hlen);
    if (res == ESP_OK) res = httpd_resp_send_chunk(req, (const char*)jpg, jlen);
    release_jpeg(fb, jpg);
    if (res != ESP_OK) break;  // client disconnected

    frames++;
    int64_t now = esp_timer_get_time();
    if (now - last >= 2000000) {
      stream_fps = frames * 1000000.0f / (now - last);
      Serial.printf("[cam %d] streaming %.1f fps\n", CAM_ID, stream_fps);
      frames = 0;
      last = now;
    }
  }
  return res;
}

// ---------- single JPEG (port 80) ----------
static esp_err_t capture_handler(httpd_req_t* req) {
  camera_fb_t* fb = NULL;
  uint8_t* jpg = NULL;
  size_t jlen = 0;
  if (!get_jpeg(&fb, &jpg, &jlen)) {
    release_jpeg(fb, jpg);
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  esp_err_t res = httpd_resp_send(req, (const char*)jpg, jlen);
  release_jpeg(fb, jpg);
  return res;
}

// ---------- status page (port 80) ----------
static esp_err_t index_handler(httpd_req_t* req) {
  char html[900];
  String ip = WiFi.localIP().toString();
  snprintf(html, sizeof(html),
    "<!doctype html><html><head><meta name=viewport content='width=device-width'>"
    "<title>VAR cam %d</title></head>"
    "<body style='font-family:sans-serif;background:#111;color:#eee;text-align:center'>"
    "<h2>Volleyball VAR - camera %d</h2>"
    "<p>IP %s &middot; signal %d dBm &middot; %.1f fps</p>"
    "<p>Stream URL: <code>http://%s:81/stream</code></p>"
    "<img src='http://%s:81/stream' style='max-width:100%%'>"
    "</body></html>",
    CAM_ID, CAM_ID, ip.c_str(), (int)WiFi.RSSI(), stream_fps, ip.c_str(), ip.c_str());
  httpd_resp_set_type(req, "text/html");
  return httpd_resp_send(req, html, strlen(html));
}

void startServers() {
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.server_port = 80;
  httpd_uri_t index_uri   = { "/",        HTTP_GET, index_handler,   NULL };
  httpd_uri_t capture_uri = { "/capture", HTTP_GET, capture_handler, NULL };
  if (httpd_start(&web_httpd, &config) == ESP_OK) {
    httpd_register_uri_handler(web_httpd, &index_uri);
    httpd_register_uri_handler(web_httpd, &capture_uri);
  }

  config.server_port = 81;
  config.ctrl_port += 1;
  httpd_uri_t stream_uri = { "/stream", HTTP_GET, stream_handler, NULL };
  if (httpd_start(&stream_httpd, &config) == ESP_OK) {
    httpd_register_uri_handler(stream_httpd, &stream_uri);
  }
}

bool startCamera() {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer   = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM;  c.pin_d1 = Y3_GPIO_NUM;
  c.pin_d2 = Y4_GPIO_NUM;  c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM;  c.pin_d5 = Y7_GPIO_NUM;
  c.pin_d6 = Y8_GPIO_NUM;  c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk  = XCLK_GPIO_NUM;
  c.pin_pclk  = PCLK_GPIO_NUM;
  c.pin_vsync = VSYNC_GPIO_NUM;
  c.pin_href  = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM;
  c.pin_sccb_scl = SIOC_GPIO_NUM;
  c.pin_pwdn  = PWDN_GPIO_NUM;
  c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = 20000000;
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size   = FRAME_SIZE;
  c.jpeg_quality = JPEG_QUALITY;
  c.fb_count     = 2;
  c.fb_location  = CAMERA_FB_IN_PSRAM;
  c.grab_mode    = CAMERA_GRAB_LATEST;   // always send the newest frame (low lag)

  if (!psramFound()) {
    Serial.println("WARNING: PSRAM not found - enable PSRAM in Tools menu");
    c.fb_location = CAMERA_FB_IN_DRAM;
    c.fb_count = 1;
    c.frame_size = FRAMESIZE_QVGA;
  }

  esp_err_t err = esp_camera_init(&c);
  if (err != ESP_OK) {
    // Some clone cameras (e.g. GC2145) cannot make JPEG -> use raw pixels + software JPEG
    Serial.println("Camera has no built-in JPEG - switching to software JPEG mode");
    esp_camera_deinit();
    delay(100);
    c.pixel_format = PIXFORMAT_RGB565;
    c.frame_size   = SW_FRAME_SIZE;
    c.xclk_freq_hz = 10000000;   // slower clock keeps raw frames stable
    c.grab_mode    = CAMERA_GRAB_LATEST;
    err = esp_camera_init(&c);
    if (err != ESP_OK) {
      Serial.printf("Camera init failed: 0x%x  (check the ribbon cable is fully seated)\n", err);
      return false;
    }
    sw_jpeg = true;
  }

  sensor_t* s = esp_camera_sensor_get();
  Serial.printf("Camera sensor PID: 0x%x  (0x26 = OV2640, 0x2145 = GC2145)  mode: %s\n",
                s->id.PID, sw_jpeg ? "software JPEG" : "hardware JPEG");
  if (FLIP_IMAGE) {
    if (s->set_vflip)   s->set_vflip(s, 1);
    if (s->set_hmirror) s->set_hmirror(s, 1);
  }
  if (!sw_jpeg) {
    s->set_whitebal(s, 1);
    s->set_exposure_ctrl(s, 1);
    s->set_gain_ctrl(s, 1);
    s->set_lenc(s, 1);       // lens correction
    s->set_dcw(s, 1);
  }
  return true;
}

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);    // big fps boost
  char host[16];
  snprintf(host, sizeof(host), "vbcam%d", CAM_ID);
  WiFi.setHostname(host);

  // List the WiFi networks the board can see - helps spot name typos
  Serial.println("Scanning for WiFi networks...");
  int n = WiFi.scanNetworks();
  bool found = false;
  for (int i = 0; i < n; i++) {
    Serial.printf("  seen: \"%s\"  (%d dBm)\n", WiFi.SSID(i).c_str(), (int)WiFi.RSSI(i));
    if (WiFi.SSID(i) == WIFI_SSID) found = true;
  }
  if (n <= 0) Serial.println("  (no networks seen - is the hotspot on with Maximise Compatibility?)");
  if (!found) Serial.printf("!! \"%s\" NOT in the list above - copy the exact name into WIFI_SSID\n", WIFI_SSID);
  WiFi.scanDelete();

  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.printf("Connecting to %s", WIFI_SSID);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED) {
    digitalWrite(LED_PIN, !digitalRead(LED_PIN));  // blink while connecting
    delay(250);
    Serial.print(".");
    if (millis() - start > 20000) {
      Serial.printf("\nStill not connected (status %d). Check name/password. Restarting...\n", WiFi.status());
      delay(1000);
      ESP.restart();
    }
  }
  digitalWrite(LED_PIN, HIGH);                     // solid = connected
  Serial.println();
  if (MDNS.begin(host)) MDNS.addService("http", "tcp", 80);
}

void setup() {
  Serial.begin(115200);
  pinMode(LED_PIN, OUTPUT);
  delay(300);
  Serial.printf("\n=== Volleyball VAR camera %d ===\n", CAM_ID);

  if (!startCamera()) {
    // fast blink forever = camera problem
    while (true) { digitalWrite(LED_PIN, !digitalRead(LED_PIN)); delay(80); }
  }
  connectWiFi();
  startServers();

  String ip = WiFi.localIP().toString();
  Serial.println("--------------------------------------------");
  Serial.printf("Camera %d ready!\n", CAM_ID);
  Serial.printf("  Preview : http://%s/\n", ip.c_str());
  Serial.printf("  Stream  : http://%s:81/stream   <- put this in the laptop app\n", ip.c_str());
  Serial.printf("  Or      : http://vbcam%d.local:81/stream\n", CAM_ID);
  Serial.println("--------------------------------------------");
}

void loop() {
  static unsigned long lastCheck = 0;
  if (millis() - lastCheck > 5000) {
    lastCheck = millis();
    if (WiFi.status() != WL_CONNECTED) {
      Serial.println("WiFi lost - reconnecting");
      digitalWrite(LED_PIN, LOW);
      WiFi.reconnect();
    } else {
      digitalWrite(LED_PIN, HIGH);
    }
  }
  delay(100);
}
