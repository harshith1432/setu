import 'package:flutter/material.dart';
import 'package:provider/provider.dart';
import '../providers/setu_provider.dart';
import '../l10n/app_localizations.dart';
import 'esp32_assignment_badge.dart';

class AdvancedModeModal extends StatefulWidget {
  const AdvancedModeModal({super.key});

  @override
  State<AdvancedModeModal> createState() => _AdvancedModeModalState();
}

class _AdvancedModeModalState extends State<AdvancedModeModal> {
  String? _dispatchStatus;
  bool _dispatchHasInterlock = false;

  void _handleActuatorTap(
    BuildContext context,
    SetuProvider provider,
    String actuator,
    String displayName,
  ) {
    final wasAuto = provider.isAutoMode;
    final wasCoolerOn = provider.shedData.actuators.cooler;
    final wasHeaterOn = provider.shedData.actuators.heater;

    provider.toggleActuator(actuator);

    final updated = provider.shedData.actuators;
    final bool isOn = actuator == 'cooler'
        ? updated.cooler
        : actuator == 'heater'
            ? updated.heater
            : actuator == 'light'
                ? updated.light
                : updated.fan;

    String? interlockNote;
    if (actuator == 'cooler' && isOn && wasHeaterOn) {
      interlockNote = 'Safety interlock: Heater switched OFF.';
    } else if (actuator == 'heater' && isOn && wasCoolerOn) {
      interlockNote = 'Safety interlock: Cooler + Motor switched OFF.';
    }

    final stateLabel = actuator == 'light'
        ? (isOn ? 'ON (${updated.lightBrightness}% PWM)' : 'OFF')
        : (isOn ? 'ON' : 'OFF');
    final modeNote = wasAuto ? ' · Switched to Manual Control' : '';
    final message = interlockNote != null
        ? '$displayName $stateLabel ($interlockNote)$modeNote'
        : 'Command sent: $displayName $stateLabel$modeNote';

    setState(() {
      _dispatchStatus = message;
      _dispatchHasInterlock = interlockNote != null;
    });

    final messenger = ScaffoldMessenger.maybeOf(context);
    if (messenger != null) {
      messenger.clearSnackBars();
      messenger.showSnackBar(
        SnackBar(
          duration: const Duration(seconds: 2),
          backgroundColor:
              interlockNote != null ? const Color(0xFFE65100) : const Color(0xFF2E7D32),
          content: Text(message),
        ),
      );
    }
  }

  void _handleControlModeChange(BuildContext context, SetuProvider provider, bool autoRules) {
    provider.setAutoMode(autoRules);
    final message = autoRules
        ? 'Control Mode: Auto Rules active (ESP32 follows climate setpoints).'
        : 'Control Mode: Manual Control active.';
    setState(() {
      _dispatchStatus = message;
      _dispatchHasInterlock = false;
    });
    final messenger = ScaffoldMessenger.maybeOf(context);
    if (messenger != null) {
      messenger.clearSnackBars();
      messenger.showSnackBar(
        SnackBar(
          duration: const Duration(seconds: 2),
          backgroundColor:
              autoRules ? const Color(0xFF2E7D32) : const Color(0xFFE65100),
          content: Text(message),
        ),
      );
    }
  }

  @override
  Widget build(BuildContext context) {
    final provider = Provider.of<SetuProvider>(context);
    final l10n = AppLocalizations.of(context);
    final isAuto = provider.isAutoMode;
    final isAdvanced = provider.isAdvancedMode;
    final actuators = provider.shedData.actuators;
    final preset = provider.currentStageInfo;

    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 14),
      decoration: const BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.vertical(top: Radius.circular(28)),
      ),
      child: SingleChildScrollView(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
          // Drag handle
          Center(
            child: Container(
              width: 36,
              height: 4,
              decoration: BoxDecoration(
                color: const Color(0xFFCFD8DC),
                borderRadius: BorderRadius.circular(2),
              ),
            ),
          ),
          const SizedBox(height: 12),

          // Head
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              const Expanded(
                child: Text(
                  'Simple and Advanced Controls',
                  style: TextStyle(fontSize: 16, fontWeight: FontWeight.w800),
                ),
              ),
              IconButton(
                icon: const Icon(Icons.close, size: 20),
                onPressed: () => Navigator.pop(context),
              ),
            ],
          ),
          const SizedBox(height: 6),
          Esp32AssignmentBadge(
            deviceId: provider.shedData.assignedDeviceId,
            isOnline: provider.shedData.deviceOnline,
          ),
          const SizedBox(height: 12),

          // Simple Mode vs Advanced Mode switch
          Container(
            padding: const EdgeInsets.all(4),
            decoration: BoxDecoration(
              color: const Color(0xFFF5F7F2),
              borderRadius: BorderRadius.circular(12),
            ),
            child: Row(
              children: [
                Expanded(
                  child: InkWell(
                    onTap: () => provider.setAdvancedMode(false),
                    child: Container(
                      padding: const EdgeInsets.symmetric(vertical: 8),
                      decoration: BoxDecoration(
                        color: !isAdvanced ? const Color(0xFF2E7D32) : Colors.transparent,
                        borderRadius: BorderRadius.circular(10),
                      ),
                      child: Center(
                        child: Text(
                          'Simple Mode',
                          style: TextStyle(
                            fontSize: 12,
                            fontWeight: FontWeight.w700,
                            color: !isAdvanced ? Colors.white : const Color(0xFF5A695C),
                          ),
                        ),
                      ),
                    ),
                  ),
                ),
                Expanded(
                  child: InkWell(
                    onTap: () => provider.setAdvancedMode(true),
                    child: Container(
                      padding: const EdgeInsets.symmetric(vertical: 8),
                      decoration: BoxDecoration(
                        color: isAdvanced ? const Color(0xFF2E7D32) : Colors.transparent,
                        borderRadius: BorderRadius.circular(10),
                      ),
                      child: Center(
                        child: Text(
                          'Advanced Mode',
                          style: TextStyle(
                            fontSize: 12,
                            fontWeight: FontWeight.w700,
                            color: isAdvanced ? Colors.white : const Color(0xFF5A695C),
                          ),
                        ),
                      ),
                    ),
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(height: 16),

          if (!isAdvanced) ...[
            Container(
              padding: const EdgeInsets.all(14),
              decoration: BoxDecoration(
                color: const Color(0xFFE8F5E9),
                borderRadius: BorderRadius.circular(16),
                border: Border.all(color: const Color(0xFFA5D6A7)),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    'Simple mode preset: ${preset.name}',
                    style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w800, color: Color(0xFF1B5E20)),
                  ),
                  const SizedBox(height: 4),
                  const Text(
                    'Farmers get stage-wise defaults from the lifecycle chart for temperature, humidity, air quantity, and light.',
                    style: TextStyle(fontSize: 11, color: Color(0xFF4E5D50)),
                  ),
                  const SizedBox(height: 10),
                  Wrap(
                    spacing: 8,
                    runSpacing: 8,
                    children: [
                      _buildPresetBadge('Temp', '${provider.tempSetPoint.toStringAsFixed(1)} C'),
                      _buildPresetBadge('Humidity', '${provider.humSetPoint.toInt()}%'),
                      _buildPresetBadge('Air Quality', '>= ${provider.airQualitySetPoint.toInt()}%'),
                      _buildPresetBadge('Light Target', '${provider.lightLuxSetPoint.toInt()} Lux'),
                      _buildPresetBadge('Bulb PWM', '${provider.lightBrightness}%'),
                    ],
                  ),
                ],
              ),
            ),
            const SizedBox(height: 16),
          ] else ...[
            Container(
              padding: const EdgeInsets.all(14),
              decoration: BoxDecoration(
                color: const Color(0xFFE8F5E9),
                borderRadius: BorderRadius.circular(16),
                border: Border.all(color: const Color(0xFFA5D6A7)),
              ),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Row(
                    children: [
                      Icon(Icons.tune, color: Color(0xFF1B5E20), size: 16),
                      SizedBox(width: 6),
                      Expanded(
                        child: Text(
                          'Advanced Custom Setpoint Mode Active',
                          style: TextStyle(fontSize: 13, fontWeight: FontWeight.w800, color: Color(0xFF1B5E20)),
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 4),
                  Text(
                    'The system will maintain your custom temperature (${provider.tempSetPoint.toStringAsFixed(1)}°C) and climate. Actuators will automatically turn on/off to reach this target.',
                    style: const TextStyle(fontSize: 11, color: Color(0xFF4E5D50)),
                  ),
                ],
              ),
            ),
            const SizedBox(height: 16),
          ],

          // Temperature Set Point Stepper
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      l10n.translate('tempSetPoint'),
                      style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w700),
                    ),
                    const Text('Target cooling/heating activation', style: TextStyle(fontSize: 10, color: Color(0xFF5A695C))),
                  ],
                ),
              ),
              const SizedBox(width: 8),
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  _buildStepBtn('-', () => provider.adjustTempSetPoint(-0.5)),
                  const SizedBox(width: 8),
                  Text(
                    provider.tempSetPoint.toStringAsFixed(1),
                    style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w800),
                  ),
                  const SizedBox(width: 8),
                  _buildStepBtn('+', () => provider.adjustTempSetPoint(0.5)),
                ],
              ),
            ],
          ),
          const Divider(height: 20),

          // Humidity Set Point Stepper
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              Expanded(
                child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    l10n.translate('humiditySetPoint'),
                    style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w700),
                  ),
                  const Text('Target fogger/dehumidifier range', style: TextStyle(fontSize: 10, color: Color(0xFF5A695C))),
                ],
              ),
              ),
              const SizedBox(width: 8),
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  _buildStepBtn('-', () => provider.adjustHumSetPoint(-5.0)),
                  const SizedBox(width: 8),
                  Text(
                    '${provider.humSetPoint.toInt()}',
                    style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w800),
                  ),
                  const SizedBox(width: 8),
                  _buildStepBtn('+', () => provider.adjustHumSetPoint(5.0)),
                ],
              ),
            ],
          ),
          const Divider(height: 20),

          // Air Quality Threshold Stepper (CO2 protection)
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              const Expanded(
                child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    'Air Quality Threshold (%)',
                    style: TextStyle(fontSize: 13, fontWeight: FontWeight.w700),
                  ),
                  Text('Triggers ventilation fan if below target', style: TextStyle(fontSize: 10, color: Color(0xFF5A695C))),
                ],
              ),
              ),
              const SizedBox(width: 8),
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  _buildStepBtn('-', () => provider.adjustAirQualitySetPoint(-5.0)),
                  const SizedBox(width: 8),
                  Text(
                    '${provider.airQualitySetPoint.toInt()}%',
                    style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w800),
                  ),
                  const SizedBox(width: 8),
                  _buildStepBtn('+', () => provider.adjustAirQualitySetPoint(5.0)),
                ],
              ),
            ],
          ),
          const Divider(height: 20),

          // Light Target Stepper (Research 15-30 Lux)
          Row(
            mainAxisAlignment: MainAxisAlignment.spaceBetween,
            children: [
              const Expanded(
                child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    'Light Intensity Target (Lux)',
                    style: TextStyle(fontSize: 13, fontWeight: FontWeight.w700),
                  ),
                  Text('Research photoperiod (15–30 Lux)', style: TextStyle(fontSize: 10, color: Color(0xFF5A695C))),
                ],
              ),
              ),
              const SizedBox(width: 8),
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  _buildStepBtn('-', () => provider.adjustLightLuxSetPoint(-5.0)),
                  const SizedBox(width: 8),
                  Text(
                    '${provider.lightLuxSetPoint.toInt()}',
                    style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w800),
                  ),
                  const SizedBox(width: 8),
                  _buildStepBtn('+', () => provider.adjustLightLuxSetPoint(5.0)),
                ],
              ),
            ],
          ),
          const Divider(height: 20),

          // Dimmable Light Bulb PWM Brightness Slider
          Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                mainAxisAlignment: MainAxisAlignment.spaceBetween,
                children: [
                  const Text(
                    'Bulb Brightness (PWM Dimmer)',
                    style: TextStyle(fontSize: 13, fontWeight: FontWeight.w700),
                  ),
                  Container(
                    padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                    decoration: BoxDecoration(
                      color: const Color(0xFFFFF3E0),
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(color: const Color(0xFFFFB74D)),
                    ),
                    child: Text(
                      '${provider.lightBrightness}% PWM',
                      style: const TextStyle(fontSize: 12, fontWeight: FontWeight.w800, color: Color(0xFFE65100)),
                    ),
                  ),
                ],
              ),
              Slider(
                value: provider.lightBrightness.toDouble(),
                min: 0,
                max: 100,
                divisions: 20,
                activeColor: const Color(0xFFF57F17),
                inactiveColor: const Color(0xFFFFE082),
                label: '${provider.lightBrightness}%',
                onChanged: (val) => provider.setLightBrightness(val.round()),
              ),
              Wrap(
                spacing: 6,
                runSpacing: 6,
                alignment: WrapAlignment.spaceBetween,
                children: [
                  _buildPresetSliderBtn('Dark (0%)', 0, provider),
                  _buildPresetSliderBtn('Dim (25%)', 25, provider),
                  _buildPresetSliderBtn('Active (40%)', 40, provider),
                  _buildPresetSliderBtn('Full (100%)', 100, provider),
                ],
              ),
            ],
          ),
          const SizedBox(height: 16),

          // Control Mode Toggle (Auto Rules vs Manual Control) + 4 Relay Overrides
          Container(
            padding: const EdgeInsets.all(12),
            decoration: BoxDecoration(
              color: const Color(0xFFF5F7F2),
              borderRadius: BorderRadius.circular(14),
              border: Border.all(
                color: isAuto ? const Color(0xFFC8E6C9) : const Color(0xFFFFCC80),
              ),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    const Expanded(
                      child: Text(
                        'Control Mode',
                        style: TextStyle(fontSize: 12, fontWeight: FontWeight.w800),
                      ),
                    ),
                    Container(
                      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                      decoration: BoxDecoration(
                        color: isAuto ? const Color(0xFFE8F5E9) : const Color(0xFFFFF3E0),
                        borderRadius: BorderRadius.circular(8),
                      ),
                      child: Text(
                        isAuto ? 'Auto Rules' : 'Manual Control',
                        style: TextStyle(
                          fontSize: 10,
                          fontWeight: FontWeight.w800,
                          color: isAuto ? const Color(0xFF1B5E20) : const Color(0xFFE65100),
                        ),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 6),
                Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    Expanded(
                      child: InkWell(
                        onTap: () => _handleControlModeChange(context, provider, true),
                        borderRadius: BorderRadius.circular(8),
                        child: Padding(
                          padding: const EdgeInsets.symmetric(vertical: 4),
                          child: Text(
                            'Auto Rules',
                            style: TextStyle(
                              fontSize: 11,
                              fontWeight: isAuto ? FontWeight.w800 : FontWeight.w600,
                              color: isAuto ? const Color(0xFF2E7D32) : const Color(0xFF5A695C),
                            ),
                          ),
                        ),
                      ),
                    ),
                    Switch(
                      value: !isAuto,
                      activeThumbColor: const Color(0xFFE65100),
                      inactiveThumbColor: const Color(0xFF2E7D32),
                      onChanged: (manual) =>
                          _handleControlModeChange(context, provider, !manual),
                    ),
                    Expanded(
                      child: InkWell(
                        onTap: () => _handleControlModeChange(context, provider, false),
                        borderRadius: BorderRadius.circular(8),
                        child: Padding(
                          padding: const EdgeInsets.symmetric(vertical: 4),
                          child: Text(
                            'Manual Control',
                            textAlign: TextAlign.end,
                            style: TextStyle(
                              fontSize: 11,
                              fontWeight: !isAuto ? FontWeight.w800 : FontWeight.w600,
                              color: !isAuto ? const Color(0xFFE65100) : const Color(0xFF5A695C),
                            ),
                          ),
                        ),
                      ),
                    ),
                  ],
                ),
                const Divider(height: 14),
                Text(
                  l10n.translate('manualRelays'),
                  style: const TextStyle(fontSize: 11, fontWeight: FontWeight.w700),
                ),
                const SizedBox(height: 8),
                Row(
                  children: [
                    Expanded(
                      child: _buildRelayBtn(
                        '❄️ Cooler (+Motor)',
                        actuators.cooler,
                        () => _handleActuatorTap(context, provider, 'cooler', 'Cooler + Motor'),
                      ),
                    ),
                    const SizedBox(width: 8),
                    Expanded(
                      child: _buildRelayBtn(
                        '🌀 Fan',
                        actuators.fan,
                        () => _handleActuatorTap(context, provider, 'fan', 'Fan'),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 8),
                Row(
                  children: [
                    Expanded(
                      child: _buildRelayBtn(
                        '🔥 Heater',
                        actuators.heater,
                        () => _handleActuatorTap(context, provider, 'heater', 'Heater'),
                      ),
                    ),
                    const SizedBox(width: 8),
                    Expanded(
                      child: _buildRelayBtn(
                        '💡 Bulb (${actuators.lightBrightness}%)',
                        actuators.light,
                        () => _handleActuatorTap(context, provider, 'light', 'Bulb'),
                      ),
                    ),
                  ],
                ),
                if (_dispatchStatus != null) ...[
                  const SizedBox(height: 8),
                  Container(
                    width: double.infinity,
                    padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 7),
                    decoration: BoxDecoration(
                      color: _dispatchHasInterlock
                          ? const Color(0xFFFFF3E0)
                          : const Color(0xFFE8F5E9),
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(
                        color: _dispatchHasInterlock
                            ? const Color(0xFFFFB74D)
                            : const Color(0xFFA5D6A7),
                      ),
                    ),
                    child: Text(
                      _dispatchStatus!,
                      style: TextStyle(
                        fontSize: 10.5,
                        fontWeight: FontWeight.w700,
                        color: _dispatchHasInterlock
                            ? const Color(0xFFE65100)
                            : const Color(0xFF1B5E20),
                      ),
                    ),
                  ),
                ],
                const SizedBox(height: 6),
                const Text(
                  '⚠️ Safety interlock: Heater and Cooler (+Motor) can never run at the same time.',
                  style: TextStyle(fontSize: 9.5, color: Color(0xFFC62828)),
                ),
              ],
            ),
          ),
          const SizedBox(height: 16),


          ElevatedButton(
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFF2E7D32),
              padding: const EdgeInsets.symmetric(vertical: 14),
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(14)),
            ),
            onPressed: () async {
              await provider.applySetpointsSettings();
              if (context.mounted) {
                Navigator.pop(context);
                ScaffoldMessenger.of(context).showSnackBar(
                  SnackBar(
                    backgroundColor: const Color(0xFF2E7D32),
                    content: Text(
                      isAdvanced
                          ? 'Settings saved! Shed is maintaining ${provider.tempSetPoint.toStringAsFixed(1)}°C.'
                          : 'Simple Mode applied! Shed is maintaining stage defaults (${provider.currentStageInfo.tempTarget.toStringAsFixed(1)}°C).',
                    ),
                  ),
                );
              }
            },
            child: Text(
              l10n.translate('saveApply'),
              style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700, color: Colors.white),
            ),
          ),
          const SizedBox(height: 10),
        ],
        ),
      ),
    );
  }

  Widget _buildPresetBadge(String label, String value) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: const Color(0xFFC8E6C9)),
      ),
      child: RichText(
        text: TextSpan(
          style: const TextStyle(fontSize: 11, color: Color(0xFF1C251D)),
          children: [
            TextSpan(text: '$label: ', style: const TextStyle(fontWeight: FontWeight.w600)),
            TextSpan(text: value, style: const TextStyle(fontWeight: FontWeight.w800)),
          ],
        ),
      ),
    );
  }

  Widget _buildStepBtn(String label, VoidCallback onTap) {
    return InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(16),
      child: Container(
        width: 32,
        height: 32,
        decoration: BoxDecoration(
          color: const Color(0xFFE8F5E9),
          border: Border.all(color: const Color(0xFF2E7D32)),
          shape: BoxShape.circle,
        ),
        child: Center(
          child: Text(
            label,
            style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w800, color: Color(0xFF1B5E20)),
          ),
        ),
      ),
    );
  }

  Widget _buildPresetSliderBtn(String label, int val, SetuProvider provider) {
    final isSelected = provider.lightBrightness == val;
    return InkWell(
      onTap: () => provider.setLightBrightness(val),
      borderRadius: BorderRadius.circular(8),
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
        decoration: BoxDecoration(
          color: isSelected ? const Color(0xFFF57F17) : const Color(0xFFFFF8E1),
          borderRadius: BorderRadius.circular(8),
          border: Border.all(color: isSelected ? const Color(0xFFE65100) : const Color(0xFFFFD54F)),
        ),
        child: Text(
          label,
          style: TextStyle(
            fontSize: 10,
            fontWeight: FontWeight.w700,
            color: isSelected ? Colors.white : const Color(0xFF5D4037),
          ),
        ),
      ),
    );
  }

  Widget _buildRelayBtn(String label, bool isOn, VoidCallback onTap) {
    return InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(10),
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 9),
        decoration: BoxDecoration(
          color: isOn ? const Color(0xFFE8F5E9) : Colors.white,
          borderRadius: BorderRadius.circular(10),
          border: Border.all(
            color: isOn ? const Color(0xFF2E7D32) : const Color(0xFFE0E7DC),
            width: isOn ? 1.5 : 1,
          ),
        ),
        child: Column(
          children: [
            Text(
              label,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(fontSize: 11, fontWeight: FontWeight.w600),
            ),
            Text(
              isOn ? 'ON' : 'OFF',
              style: TextStyle(
                fontSize: 10,
                fontWeight: FontWeight.w800,
                color: isOn ? const Color(0xFF2E7D32) : const Color(0xFF5A695C),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

