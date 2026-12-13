import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:setu/providers/setu_provider.dart';
import 'package:setu/screens/device_setup_screen.dart';
import 'package:setu/screens/home_screen.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues({});
  });

  group('DeviceSetupScreen', () {
    testWidgets('shows SoftAP join instructions before any device status is fetched', (tester) async {
      await tester.pumpWidget(const MaterialApp(home: DeviceSetupScreen()));
      await tester.pump();

      expect(find.text('Set Up New Device'), findsOneWidget);
      expect(find.text('Power on your ESP32 board'), findsOneWidget);
      expect(find.text("Connect your phone to the device's Wi-Fi"), findsOneWidget);
      expect(find.text("I'm Connected — Check Device"), findsOneWidget);

      // Wi-Fi form fields must not appear until a device status is confirmed.
      expect(find.text('Wi-Fi Name (SSID)'), findsNothing);
    });

    testWidgets('HomeScreen surfaces a "Set Up New Device" entry point while unassigned, and it navigates', (tester) async {
      final provider = SetuProvider();
      addTearDown(provider.dispose);
      await Future<void>.delayed(const Duration(milliseconds: 50));

      await tester.pumpWidget(
        ChangeNotifierProvider<SetuProvider>.value(
          value: provider,
          child: MaterialApp(
            home: Scaffold(
              body: HomeScreen(
                onOpenDetails: () {},
                onOpenAi: () {},
                onOpenManual: () {},
              ),
            ),
          ),
        ),
      );
      await tester.pump();

      expect(find.text('ESP32 Unassigned (Ask Admin to link your board)'), findsOneWidget);
      expect(find.text('Set Up New Device'), findsOneWidget);

      await tester.ensureVisible(find.text('Set Up New Device'));
      await tester.pump();
      await tester.tap(find.text('Set Up New Device'));
      await tester.pumpAndSettle();

      expect(find.byType(DeviceSetupScreen), findsOneWidget);
      expect(find.text("I'm Connected — Check Device"), findsOneWidget);
    });

    testWidgets('HomeScreen hides the setup entry point once a device is assigned', (tester) async {
      final provider = SetuProvider();
      addTearDown(provider.dispose);
      await Future<void>.delayed(const Duration(milliseconds: 50));

      provider.applyUserSession({
        'id': 'farmer_setup_test',
        'shed_id': 'shed_77',
        'assigned_device_id': 'ESP32-SETUP-77',
        'device_online': true,
        'assignment_status': 'ASSIGNED',
      });

      await tester.pumpWidget(
        ChangeNotifierProvider<SetuProvider>.value(
          value: provider,
          child: MaterialApp(
            home: Scaffold(
              body: HomeScreen(
                onOpenDetails: () {},
                onOpenAi: () {},
                onOpenManual: () {},
              ),
            ),
          ),
        ),
      );
      await tester.pump();

      expect(find.text('Set Up New Device'), findsNothing);
    });
  });
}
