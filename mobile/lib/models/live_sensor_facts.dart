import 'shed_data.dart';

typedef SensorFact = ({String label, String value, bool good});

/// Device state, sensor health and the extra values the ESP32 works out from its sensors.
List<SensorFact> liveSensorFacts(ShedData shed) {
  final live = shed.metrics.isNotEmpty;
  final facts = <SensorFact>[
    (
      label: 'ESP32 Board',
      value: shed.assignedDeviceId == null ? 'Not assigned' : (shed.deviceOnline ? 'Online' : 'Offline'),
      good: shed.assignedDeviceId != null && shed.deviceOnline,
    ),
  ];
  if (!live) return facts;

  void health(String label, bool ok, [String problem = 'Check wiring']) =>
      facts.add((label: label, value: ok ? 'Working' : problem, good: ok));
  health('DHT11 Sensor', shed.tempHumOk);
  health('Gas Sensor (MQ)', shed.airOk, shed.airWarmingUp ? 'Warming up' : 'Check wiring');
  health('Light Sensor (LDR)', shed.lightOk);

  void extra(String label, String key, String unit, {int decimals = 1}) {
    final value = shed.metric(key);
    if (value != null) {
      facts.add((label: label, value: '${value.toStringAsFixed(decimals)} $unit', good: false));
    }
  }

  extra('Feels Like (Heat Index)', 'heat_index_c', '°C');
  extra('Dew Point', 'dew_point_c', '°C');
  extra('Air Dryness (VPD)', 'vpd_kpa', 'kPa', decimals: 2);
  extra('Water in Air', 'absolute_humidity_gm3', 'g/m³');
  extra('Gas Sensor Signal', 'gas_sensor_mv', 'mV', decimals: 0);
  extra('Light Sensor Level', 'light_level_pct', '%', decimals: 0);
  extra('Wi-Fi Signal', 'wifi_rssi_dbm', 'dBm', decimals: 0);

  final uptime = shed.metric('uptime_s');
  if (uptime != null) {
    final minutes = uptime ~/ 60;
    facts.add((label: 'Board Running For', value: '${minutes ~/ 60} h ${minutes % 60} min', good: false));
  }
  return facts;
}
