import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:setu/models/live_sensor_facts.dart';
import 'package:setu/models/shed_data.dart';
import 'package:setu/providers/setu_provider.dart';
import 'package:setu/widgets/advanced_mode_modal.dart';
import 'package:setu/widgets/detailed_metrics_modal.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() => SharedPreferences.setMockInitialValues({}));

  Future<SetuProvider> newProvider() async {
    final provider = SetuProvider();
    addTearDown(provider.dispose);
    await Future<void>.delayed(const Duration(milliseconds: 50));
    return provider;
  }

  // The provider starts at 26.2°C, 80% humidity, 88% air quality and 22 lux.
  group('Thresholds', () {
    test('temperature below the reading starts cooler, pump and fan; above it starts the heater', () async {
      final provider = await newProvider();

      await provider.updateAdvancedTargets(tempTarget: 24.0);
      var act = provider.shedData.actuators;
      expect((act.cooler, act.motor, act.fan, act.heater), (true, true, true, false));
      expect(provider.shedData.overallStatus, 'TOO_WARM');

      await provider.updateAdvancedTargets(tempTarget: 29.0);
      act = provider.shedData.actuators;
      expect((act.cooler, act.motor, act.heater), (false, false, true));
      expect(provider.shedData.overallStatus, 'TOO_COOL');
    });

    test('air quality below its threshold starts the fan, also while heating', () async {
      final provider = await newProvider();
      await provider.updateAdvancedTargets(tempTarget: 29.0, airQualityTarget: 95.0);
      expect(provider.shedData.actuators.heater, isTrue);
      expect(provider.shedData.actuators.fan, isTrue);

      await provider.updateAdvancedTargets(tempTarget: 26.2, airQualityTarget: 60.0);
      expect(provider.shedData.actuators.fan, isFalse);
    });

    test('darker than the light threshold turns the bulb on', () async {
      final provider = await newProvider();
      provider.setLightBrightness(0);
      provider.setAutoMode(false);
      await provider.updateAdvancedTargets(lightLuxTarget: 60.0);
      expect(provider.shedData.actuators.light, isFalse, reason: 'manual control ignores thresholds');

      provider.setAdvancedMode(true);
      expect(provider.isAutoMode, isTrue);
      expect(provider.shedData.actuators.light, isTrue);
    });

    test('changing any threshold keeps the farmer\'s value, also across a stage change', () async {
      final provider = await newProvider();
      expect(provider.isAdvancedMode, isFalse);
      provider.adjustLightLuxSetPoint(5.0);
      expect(provider.isAdvancedMode, isTrue);
      expect(provider.lightLuxSetPoint, 30.0);

      provider.setGrowthStage(2);
      expect(provider.lightLuxSetPoint, 30.0);
      provider.setAdvancedMode(false);
      expect(provider.lightLuxSetPoint, 25.0);
    });
  });

  group('Live sensor data', () {
    final json = {
      'shed_id': 'shed_04',
      'assigned_device_id': 'esp32_x',
      'device_online': true,
      'indoor_temp': 27.4,
      'edge_control': true,
      'metrics': {
        'temp_hum_ok': true,
        'air_ok': false,
        'air_warming_up': true,
        'light_ok': false,
        'dew_point_c': 21.3,
        'uptime_s': 3720,
      },
    };

    test('sensors without a reading show no made-up number', () {
      final shed = ShedData.fromJson(json);
      expect(shed.edgeControl, isTrue);
      expect(shed.tempText, '27.4°C');
      expect(shed.airText, '--');
      expect(shed.isAirLow, isFalse);
      expect(shed.lightText, '--');
    });

    test('extra values and sensor health are listed', () {
      final facts = {for (final f in liveSensorFacts(ShedData.fromJson(json))) f.label: f.value};
      expect(facts['ESP32 Board'], 'Online');
      expect(facts['Gas Sensor (MQ)'], 'Warming up');
      expect(facts['Light Sensor (LDR)'], 'Check wiring');
      expect(facts['Dew Point'], '21.3 °C');
      expect(facts['Board Running For'], '1 h 2 min');
      expect(facts.containsKey('Wi-Fi Signal'), isFalse);
    });
  });

  testWidgets('all four thresholds can be changed on a phone-sized screen', (tester) async {
    tester.view.physicalSize = const Size(375, 812);
    tester.view.devicePixelRatio = 1.0;
    addTearDown(tester.view.reset);
    final provider = SetuProvider();
    addTearDown(provider.dispose);

    Widget app(Widget body) => ChangeNotifierProvider<SetuProvider>.value(
          value: provider,
          child: MaterialApp(home: Scaffold(body: body)),
        );
    await tester.pumpWidget(app(const AdvancedModeModal()));
    await tester.pump();

    final before = (
      provider.tempSetPoint,
      provider.humSetPoint,
      provider.airQualitySetPoint,
      provider.lightLuxSetPoint,
    );
    expect(find.text('+'), findsNWidgets(4));
    for (var i = 0; i < 4; i++) {
      await tester.ensureVisible(find.text('+').at(i));
      await tester.pump();
      await tester.tap(find.text('+').at(i));
      await tester.pump();
    }
    expect(provider.tempSetPoint, before.$1 + 0.5);
    expect(provider.humSetPoint, before.$2 + 5);
    expect(provider.airQualitySetPoint, before.$3 + 5);
    expect(provider.lightLuxSetPoint, before.$4 + 5);
    expect(find.textContaining('Now: '), findsNWidgets(4));

    await tester.pumpWidget(app(const DetailedMetricsModal()));
    await tester.pump();
    expect(find.text('ESP32 Board'), findsOneWidget);
    expect(tester.takeException(), isNull);

    await tester.pumpWidget(const SizedBox.shrink());
  });
}
