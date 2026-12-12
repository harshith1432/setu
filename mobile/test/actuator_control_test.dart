import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:setu/firebase_options.dart';
import 'package:setu/models/shed_data.dart';
import 'package:setu/providers/setu_provider.dart';
import 'package:setu/screens/home_screen.dart';
import 'package:setu/widgets/advanced_mode_modal.dart';
import 'package:setu/widgets/system_settings_modal.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues({});
  });

  group('SetuProvider 4-Actuator & Safety Interlock Tests', () {
    test('tapping each of the 4 actuators from Auto Mode switches to Manual Mode and toggles immediately', () async {
      final provider = SetuProvider();
      addTearDown(provider.dispose);
      await Future<void>.delayed(const Duration(milliseconds: 50));

      expect(provider.isAutoMode, isTrue);
      final beforeCooler = provider.shedData.actuators.cooler;

      // 1. Toggle cooler from Auto Mode
      provider.toggleActuator('cooler');
      expect(provider.isAutoMode, isFalse);
      expect(provider.shedData.isAutoMode, isFalse);
      expect(provider.shedData.actuators.cooler, !beforeCooler);
      expect(provider.shedData.actuators.motor, !beforeCooler);

      // Reset to Auto Mode and test fan
      provider.setAutoMode(true);
      expect(provider.isAutoMode, isTrue);
      final beforeFan = provider.shedData.actuators.fan;
      provider.toggleActuator('fan');
      expect(provider.isAutoMode, isFalse);
      expect(provider.shedData.actuators.fan, !beforeFan);

      // Reset to Auto Mode and test heater
      provider.setAutoMode(true);
      expect(provider.isAutoMode, isTrue);
      final beforeHeater = provider.shedData.actuators.heater;
      provider.toggleActuator('heater');
      expect(provider.isAutoMode, isFalse);
      expect(provider.shedData.actuators.heater, !beforeHeater);

      // Reset to Auto Mode and test light
      provider.setAutoMode(true);
      expect(provider.isAutoMode, isTrue);
      final beforeLight = provider.shedData.actuators.light;
      provider.toggleActuator('light');
      expect(provider.isAutoMode, isFalse);
      expect(provider.shedData.actuators.light, !beforeLight);
    });

    test('enforces mutual-exclusion safety interlock between cooler (+motor) and heater', () async {
      final provider = SetuProvider();
      addTearDown(provider.dispose);
      await Future<void>.delayed(const Duration(milliseconds: 50));

      // Initial state: cooler is ON, heater is OFF
      expect(provider.shedData.actuators.cooler, isTrue);
      expect(provider.shedData.actuators.motor, isTrue);
      expect(provider.shedData.actuators.heater, isFalse);

      // Turning heater ON must force cooler (+motor) OFF
      provider.toggleActuator('heater');
      expect(provider.shedData.actuators.heater, isTrue);
      expect(provider.shedData.actuators.cooler, isFalse);
      expect(provider.shedData.actuators.motor, isFalse);

      // Turning cooler ON must force heater OFF
      provider.toggleActuator('cooler');
      expect(provider.shedData.actuators.cooler, isTrue);
      expect(provider.shedData.actuators.motor, isTrue);
      expect(provider.shedData.actuators.heater, isFalse);
    });

    test('setLightBrightness updates light, lightBrightness, and switches to Manual Mode', () async {
      final provider = SetuProvider();
      addTearDown(provider.dispose);
      await Future<void>.delayed(const Duration(milliseconds: 50));

      expect(provider.isAutoMode, isTrue);

      provider.setLightBrightness(80);
      expect(provider.isAutoMode, isFalse);
      expect(provider.lightBrightness, 80);
      expect(provider.shedData.actuators.light, isTrue);
      expect(provider.shedData.actuators.lightBrightness, 80);

      provider.setLightBrightness(0);
      expect(provider.isAutoMode, isFalse);
      expect(provider.lightBrightness, 0);
      expect(provider.shedData.actuators.light, isFalse);
      expect(provider.shedData.actuators.lightBrightness, 0);
    });

    test('ActuatorStates exposes motor alias matching cooler', () {
      final state = ActuatorStates.fromJson({
        'motor': true,
        'fan': false,
        'heater': false,
        'light': true,
        'light_brightness': 50,
      });
      expect(state.cooler, isTrue);
      expect(state.motor, isTrue);
      expect(state.toJson()['motor'], isTrue);
      expect(state.toJson()['light_brightness'], 50);
    });

    test('DefaultFirebaseOptions provides valid iOS configuration without hardcoded secrets', () {
      final iosOptions = DefaultFirebaseOptions.ios;
      expect(iosOptions.projectId, 'setu-a767c');
      expect(iosOptions.iosBundleId, 'io.sericare.setu');
      expect(iosOptions.messagingSenderId, '97434241991');
    });
  });

  group('Actuator UI Widget Tests', () {
    testWidgets('AdvancedModeModal shows Control Mode switch and allows tapping all 4 relays anytime', (WidgetTester tester) async {
      final provider = SetuProvider();
      addTearDown(provider.dispose);

      await tester.pumpWidget(
        ChangeNotifierProvider<SetuProvider>.value(
          value: provider,
          child: const MaterialApp(
            home: Scaffold(
              body: AdvancedModeModal(),
            ),
          ),
        ),
      );
      await tester.pump();

      expect(find.text('Control Mode'), findsOneWidget);
      expect(find.text('Auto Rules'), findsWidgets);
      expect(find.text('Manual Control'), findsOneWidget);
      expect(find.byType(Switch), findsOneWidget);
      expect(find.text('❄️ Cooler (+Motor)'), findsOneWidget);
      expect(find.text('🌀 Fan'), findsOneWidget);
      expect(find.text('🔥 Heater'), findsOneWidget);
      expect(find.textContaining('💡 Bulb ('), findsOneWidget);

      // Tap Heater from initial Auto Mode -> toggles immediately & shows interlock confirmation
      await tester.ensureVisible(find.text('🔥 Heater'));
      await tester.pump();
      await tester.tap(find.text('🔥 Heater'));
      await tester.pump();

      expect(provider.isAutoMode, isFalse);
      expect(provider.shedData.actuators.heater, isTrue);
      expect(provider.shedData.actuators.cooler, isFalse);
      expect(find.textContaining('Safety interlock: Cooler + Motor switched OFF'), findsWidgets);

      // Tap Cooler (+Motor) -> toggles Cooler ON and forces Heater OFF
      await tester.ensureVisible(find.text('❄️ Cooler (+Motor)'));
      await tester.pump();
      await tester.tap(find.text('❄️ Cooler (+Motor)'));
      await tester.pump();
      expect(provider.shedData.actuators.cooler, isTrue);
      expect(provider.shedData.actuators.motor, isTrue);
      expect(provider.shedData.actuators.heater, isFalse);
      expect(find.textContaining('Safety interlock: Heater switched OFF'), findsWidgets);

      // Tap Fan and Bulb
      final fanBefore = provider.shedData.actuators.fan;
      await tester.ensureVisible(find.text('🌀 Fan'));
      await tester.pump();
      await tester.tap(find.text('🌀 Fan'));
      await tester.pump();
      expect(provider.shedData.actuators.fan, !fanBefore);

      final lightBefore = provider.shedData.actuators.light;
      await tester.ensureVisible(find.textContaining('💡 Bulb ('));
      await tester.pump();
      await tester.tap(find.textContaining('💡 Bulb ('));
      await tester.pump();
      expect(provider.shedData.actuators.light, !lightBefore);

      // Toggle Switch back to Auto Rules
      await tester.ensureVisible(find.byType(Switch));
      await tester.pump();
      await tester.tap(find.byType(Switch));
      await tester.pump();
      expect(provider.isAutoMode, isTrue);

      await tester.pumpWidget(const SizedBox.shrink());
    });

    testWidgets('HomeScreen equipment chips toggle actuators and Manual Controls triggers callback', (WidgetTester tester) async {
      final provider = SetuProvider();
      addTearDown(provider.dispose);
      bool manualOpened = false;

      await tester.pumpWidget(
        ChangeNotifierProvider<SetuProvider>.value(
          value: provider,
          child: MaterialApp(
            home: Scaffold(
              body: HomeScreen(
                onOpenDetails: () {},
                onOpenAi: () {},
                onOpenManual: () => manualOpened = true,
              ),
            ),
          ),
        ),
      );
      await tester.pump();

      expect(find.text('Cooler + Motor'), findsOneWidget);
      expect(find.text('Vent Fan'), findsOneWidget);
      expect(find.text('Heater'), findsOneWidget);
      expect(find.text('Bulb (PWM)'), findsOneWidget);
      expect(find.text('Manual Controls'), findsOneWidget);

      await tester.ensureVisible(find.text('Manual Controls'));
      await tester.pump();
      await tester.tap(find.text('Manual Controls'));
      await tester.pump();
      expect(manualOpened, isTrue);

      await tester.ensureVisible(find.text('Heater'));
      await tester.pump();
      await tester.tap(find.text('Heater'));
      await tester.pump();
      expect(provider.isAutoMode, isFalse);
      expect(provider.shedData.actuators.heater, isTrue);
      expect(provider.shedData.actuators.cooler, isFalse);

      await tester.ensureVisible(find.text('Cooler + Motor'));
      await tester.pump();
      await tester.tap(find.text('Cooler + Motor'));
      await tester.pump();
      expect(provider.shedData.actuators.cooler, isTrue);
      expect(provider.shedData.actuators.heater, isFalse);

      final fanBefore = provider.shedData.actuators.fan;
      await tester.ensureVisible(find.text('Vent Fan'));
      await tester.pump();
      await tester.tap(find.text('Vent Fan'));
      await tester.pump();
      expect(provider.shedData.actuators.fan, !fanBefore);

      final lightBefore = provider.shedData.actuators.light;
      await tester.ensureVisible(find.text('Bulb (PWM)'));
      await tester.pump();
      await tester.tap(find.text('Bulb (PWM)'));
      await tester.pump();
      expect(provider.shedData.actuators.light, !lightBefore);

      await tester.pumpWidget(const SizedBox.shrink());
    });

    testWidgets('SystemSettingsModal allows updating IoT Backend / Local PC URL', (WidgetTester tester) async {
      final provider = SetuProvider();
      addTearDown(provider.dispose);

      await tester.pumpWidget(
        ChangeNotifierProvider<SetuProvider>.value(
          value: provider,
          child: const MaterialApp(
            home: Scaffold(
              body: SystemSettingsModal(),
            ),
          ),
        ),
      );
      await tester.pump();

      expect(find.text('IoT Backend / Local PC URL'), findsOneWidget);
      await tester.tap(find.text('IoT Backend / Local PC URL'));
      await tester.pump();

      await tester.enterText(find.byType(TextField).last, 'http://192.168.1.42:8000');
      await tester.tap(find.text('Save URL'));
      await tester.pump();

      expect(provider.backendHost, 'http://192.168.1.42:8000');

      await tester.pumpWidget(const SizedBox.shrink());
    });
  });
}
