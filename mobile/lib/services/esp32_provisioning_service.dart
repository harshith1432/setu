import 'dart:convert';
import 'package:http/http.dart' as http;

/// Talks directly to an ESP32 Setu board's own SoftAP captive portal
/// ("Setu-ESP32-Setup" @ 192.168.4.1) to hand it the farmer's home Wi-Fi
/// credentials and the cloud backend URL. Only reachable while the phone
/// itself is joined to that hotspot, so every call uses a short timeout.
class Esp32ProvisioningService {
  static const String apBaseUrl = 'http://192.168.4.1';
  static const Duration _timeout = Duration(seconds: 5);

  /// Returns the board's live /status JSON (device_id, mac_address,
  /// wifi_connected, assigned, etc.) or null if unreachable.
  Future<Map<String, dynamic>?> getStatus() async {
    try {
      final res = await http
          .get(Uri.parse('$apBaseUrl/status'))
          .timeout(_timeout);
      if (res.statusCode == 200) {
        return jsonDecode(res.body) as Map<String, dynamic>;
      }
    } catch (_) {
      // Phone is not on the ESP32 hotspot, or the board isn't in setup mode.
    }
    return null;
  }

  /// Submits home Wi-Fi credentials + backend URL to the board's captive
  /// portal. The board validates, saves to NVS, and begins connecting.
  Future<bool> submitWifiCredentials({
    required String ssid,
    required String password,
    required String apiBase,
    String? deviceKey,
  }) async {
    try {
      final res = await http
          .post(
            Uri.parse('$apBaseUrl/save'),
            headers: {'Content-Type': 'application/x-www-form-urlencoded'},
            body: {
              'ssid': ssid,
              'pass': password,
              'api_base': apiBase,
              if (deviceKey != null && deviceKey.trim().isNotEmpty)
                'dev_key': deviceKey.trim(),
            },
          )
          .timeout(_timeout);
      return res.statusCode == 200;
    } catch (_) {
      return false;
    }
  }
}
