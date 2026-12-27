// ======================= Wi-Fi station =======================
static bool try_saved_wifi(uint32_t timeout_ms) {
  Preferences p;
  p.begin("wifi", true);
  String ssid = p.getString("ssid", "");
  String pass = p.getString("pass", "");
  p.end();
  g_has_creds = ssid.length() > 0;
  if (!g_has_creds) return false;

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);          // modem sleep causes stream stutter
  WiFi.setAutoReconnect(true);
  WiFi.setHostname(g_host.c_str());
  WiFi.begin(ssid.c_str(), pass.c_str());
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(300);
    if (millis() - t0 > timeout_ms) return false;
  }
  return true;
}

//==RETRY-BEGIN==
// Decides when to retry. linked = joined to the router (perhaps still waiting for an address).
static bool wifi_retry_due(uint32_t now, bool online, bool linked) {
  static const uint8_t waits[] = {WIFI_RETRY_WAITS_S};
  static int step = -1;              // -1 = online
  static uint32_t last = 0, link_since = 0;
  if (online) { step = -1; link_since = 0; return false; }
  if (step < 0) { step = 0; last = now; }
  if (!linked) link_since = 0;
  else {
    if (!link_since) link_since = now | 1;
    if ((int32_t)(now - link_since) < WIFI_IP_WAIT_MS) return false;    // a retry now would cut the attempt off
  }
  if (now - last < waits[step] * 1000UL) return false;
  last = now;
  link_since = 0;
  if (step < (int)sizeof(waits) - 1) step++;
  return true;
}
//==RETRY-END==
