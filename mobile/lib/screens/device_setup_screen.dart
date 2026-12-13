import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:provider/provider.dart';
import '../providers/setu_provider.dart';
import '../services/esp32_provisioning_service.dart';

/// Guides a farmer through connecting a brand-new ESP32 Setu board to their
/// home Wi-Fi, by talking directly to the board's own SoftAP captive portal
/// ("Setu-ESP32-Setup") while the phone is joined to that hotspot.
///
/// Flow: join hotspot -> check connection -> enter home Wi-Fi -> save.
/// Once saved, the board reconnects to the cloud on its own; an administrator
/// then links the reported Device ID to this farmer's account.
class DeviceSetupScreen extends StatefulWidget {
  const DeviceSetupScreen({super.key});

  @override
  State<DeviceSetupScreen> createState() => _DeviceSetupScreenState();
}

class _DeviceSetupScreenState extends State<DeviceSetupScreen> {
  final _service = Esp32ProvisioningService();
  final _ssidController = TextEditingController();
  final _passController = TextEditingController();
  final _apiBaseController = TextEditingController();
  final _deviceKeyController = TextEditingController();
  final _formKey = GlobalKey<FormState>();

  Map<String, dynamic>? _status;
  bool _checkingStatus = false;
  bool _submitting = false;
  bool _saved = false;
  bool _obscurePassword = true;
  bool _showAdvanced = false;

  @override
  void dispose() {
    _ssidController.dispose();
    _passController.dispose();
    _apiBaseController.dispose();
    _deviceKeyController.dispose();
    super.dispose();
  }

  Future<void> _checkConnection() async {
    setState(() => _checkingStatus = true);
    final status = await _service.getStatus();
    if (!mounted) return;
    setState(() {
      _checkingStatus = false;
      _status = status;
      if (status != null) {
        _apiBaseController.text = Provider.of<SetuProvider>(context, listen: false).backendHost;
      }
    });
    if (status == null) {
      _showSnack(
        "Couldn't reach the device. Make sure your phone's Wi-Fi is connected to 'Setu-ESP32-Setup'.",
        isError: true,
      );
    }
  }

  Future<void> _submit() async {
    if (!(_formKey.currentState?.validate() ?? false)) return;
    setState(() => _submitting = true);
    final ok = await _service.submitWifiCredentials(
      ssid: _ssidController.text.trim(),
      password: _passController.text,
      apiBase: _apiBaseController.text.trim(),
      deviceKey: _deviceKeyController.text,
    );
    if (!mounted) return;
    setState(() {
      _submitting = false;
      _saved = ok;
    });
    if (!ok) {
      _showSnack('Could not save settings to the device. Please try again.', isError: true);
    }
  }

  void _showSnack(String message, {bool isError = false}) {
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(message),
        backgroundColor: isError ? const Color(0xFFC62828) : const Color(0xFF2E7D32),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFFF5F7F2),
      appBar: AppBar(
        title: const Text('Set Up New Device'),
        backgroundColor: const Color(0xFF2E7D32),
        foregroundColor: Colors.white,
      ),
      body: SafeArea(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(16),
          child: _saved
              ? _buildSuccess()
              : (_status == null ? _buildInstructions() : _buildWifiForm()),
        ),
      ),
    );
  }

  Widget _buildInstructions() {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const _StepCard(
          stepNumber: 1,
          title: 'Power on your ESP32 board',
          description:
              'Plug it in near this phone. Its blue LED will blink quickly while it is in setup mode.',
        ),
        const SizedBox(height: 12),
        const _StepCard(
          stepNumber: 2,
          title: "Connect your phone to the device's Wi-Fi",
          description:
              "Open your phone's Wi-Fi settings and join the network named 'Setu-ESP32-Setup' (no password needed). Then return to this screen.",
        ),
        const SizedBox(height: 20),
        SizedBox(
          width: double.infinity,
          child: ElevatedButton.icon(
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFF2E7D32),
              foregroundColor: Colors.white,
              padding: const EdgeInsets.symmetric(vertical: 14),
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
            ),
            icon: _checkingStatus
                ? const SizedBox(
                    width: 16,
                    height: 16,
                    child: CircularProgressIndicator(strokeWidth: 2, color: Colors.white),
                  )
                : const Icon(Icons.wifi_find_rounded),
            label: Text(_checkingStatus ? 'Checking...' : "I'm Connected — Check Device"),
            onPressed: _checkingStatus ? null : _checkConnection,
          ),
        ),
      ],
    );
  }

  Widget _buildWifiForm() {
    final status = _status!;
    final deviceId = (status['device_id'] ?? '').toString();
    final alreadyAssigned = status['assigned'] == true;

    return Form(
      key: _formKey,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Container(
            width: double.infinity,
            padding: const EdgeInsets.all(14),
            decoration: BoxDecoration(
              color: const Color(0xFFE8F5E9),
              borderRadius: BorderRadius.circular(12),
              border: Border.all(color: const Color(0xFFA5D6A7)),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Row(
                  children: [
                    Icon(Icons.memory_rounded, color: Color(0xFF1B5E20), size: 18),
                    SizedBox(width: 6),
                    Text('Device Found', style: TextStyle(fontWeight: FontWeight.w700, color: Color(0xFF1B5E20))),
                  ],
                ),
                const SizedBox(height: 6),
                Text('Device ID: $deviceId', style: const TextStyle(fontSize: 13)),
                if (alreadyAssigned)
                  const Padding(
                    padding: EdgeInsets.only(top: 6),
                    child: Text(
                      'This device is already linked to a farmer account. Saving new Wi-Fi details will not change that assignment.',
                      style: TextStyle(fontSize: 12, color: Color(0xFF455A64)),
                    ),
                  ),
              ],
            ),
          ),
          const SizedBox(height: 18),
          const Text('Your Home Wi-Fi', style: TextStyle(fontWeight: FontWeight.w700, fontSize: 14)),
          const SizedBox(height: 8),
          TextFormField(
            controller: _ssidController,
            decoration: const InputDecoration(
              labelText: 'Wi-Fi Name (SSID)',
              border: OutlineInputBorder(),
              helperText: 'Must be a 2.4 GHz network',
            ),
            validator: (v) => (v == null || v.trim().isEmpty) ? 'Wi-Fi name is required' : null,
          ),
          const SizedBox(height: 12),
          TextFormField(
            controller: _passController,
            obscureText: _obscurePassword,
            decoration: InputDecoration(
              labelText: 'Wi-Fi Password',
              border: const OutlineInputBorder(),
              suffixIcon: IconButton(
                icon: Icon(_obscurePassword ? Icons.visibility_off : Icons.visibility),
                onPressed: () => setState(() => _obscurePassword = !_obscurePassword),
              ),
            ),
          ),
          const SizedBox(height: 10),
          TextButton.icon(
            onPressed: () => setState(() => _showAdvanced = !_showAdvanced),
            icon: Icon(_showAdvanced ? Icons.expand_less : Icons.expand_more),
            label: const Text('Advanced settings'),
          ),
          if (_showAdvanced) ...[
            TextFormField(
              controller: _apiBaseController,
              decoration: const InputDecoration(
                labelText: 'Cloud Backend URL',
                border: OutlineInputBorder(),
              ),
              validator: (v) => (v == null || v.trim().isEmpty) ? 'Backend URL is required' : null,
            ),
            const SizedBox(height: 12),
            TextFormField(
              controller: _deviceKeyController,
              decoration: const InputDecoration(
                labelText: 'Device Key (optional)',
                border: OutlineInputBorder(),
                helperText: 'Leave blank to keep the existing key',
              ),
            ),
            const SizedBox(height: 12),
          ],
          const SizedBox(height: 16),
          SizedBox(
            width: double.infinity,
            child: ElevatedButton.icon(
              style: ElevatedButton.styleFrom(
                backgroundColor: const Color(0xFF2E7D32),
                foregroundColor: Colors.white,
                padding: const EdgeInsets.symmetric(vertical: 14),
                shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
              ),
              icon: _submitting
                  ? const SizedBox(
                      width: 16,
                      height: 16,
                      child: CircularProgressIndicator(strokeWidth: 2, color: Colors.white),
                    )
                  : const Icon(Icons.cloud_upload_rounded),
              label: Text(_submitting ? 'Saving...' : 'Save & Connect'),
              onPressed: _submitting ? null : _submit,
            ),
          ),
          TextButton(
            onPressed: () => setState(() => _status = null),
            child: const Text('Back'),
          ),
        ],
      ),
    );
  }

  Widget _buildSuccess() {
    final deviceId = (_status?['device_id'] ?? '').toString();
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Container(
          width: double.infinity,
          padding: const EdgeInsets.all(16),
          decoration: BoxDecoration(
            color: const Color(0xFFE8F5E9),
            borderRadius: BorderRadius.circular(14),
            border: Border.all(color: const Color(0xFFA5D6A7)),
          ),
          child: const Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  Icon(Icons.check_circle_rounded, color: Color(0xFF1B5E20)),
                  SizedBox(width: 8),
                  Text('Wi-Fi Settings Saved', style: TextStyle(fontWeight: FontWeight.w700, fontSize: 16)),
                ],
              ),
              SizedBox(height: 10),
              Text(
                'Your ESP32 board is now connecting to your home Wi-Fi and the SeriCare cloud.',
              ),
            ],
          ),
        ),
        const SizedBox(height: 16),
        const _StepCard(
          stepNumber: 1,
          title: 'Switch your phone back',
          description: 'Reconnect your phone to your normal Wi-Fi or mobile data.',
        ),
        const SizedBox(height: 12),
        const _StepCard(
          stepNumber: 2,
          title: 'Give this Device ID to your administrator',
          description: 'They will link it to your account from the admin dashboard.',
        ),
        const SizedBox(height: 10),
        Container(
          width: double.infinity,
          padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 12),
          decoration: BoxDecoration(
            color: Colors.white,
            borderRadius: BorderRadius.circular(12),
            border: Border.all(color: const Color(0xFFE0E7DC)),
          ),
          child: Row(
            children: [
              Expanded(
                child: Text(
                  deviceId,
                  style: const TextStyle(fontWeight: FontWeight.w700, fontSize: 15, fontFamily: 'monospace'),
                ),
              ),
              IconButton(
                icon: const Icon(Icons.copy_rounded, size: 18),
                onPressed: () {
                  Clipboard.setData(ClipboardData(text: deviceId));
                  _showSnack('Device ID copied to clipboard');
                },
              ),
            ],
          ),
        ),
        const SizedBox(height: 20),
        SizedBox(
          width: double.infinity,
          child: ElevatedButton(
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFF2E7D32),
              foregroundColor: Colors.white,
              padding: const EdgeInsets.symmetric(vertical: 14),
              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
            ),
            onPressed: () => Navigator.of(context).pop(),
            child: const Text('Done'),
          ),
        ),
      ],
    );
  }
}

class _StepCard extends StatelessWidget {
  final int stepNumber;
  final String title;
  final String description;

  const _StepCard({required this.stepNumber, required this.title, required this.description});

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: const Color(0xFFE0E7DC)),
      ),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          CircleAvatar(
            radius: 13,
            backgroundColor: const Color(0xFF2E7D32),
            child: Text('$stepNumber', style: const TextStyle(color: Colors.white, fontSize: 12, fontWeight: FontWeight.w700)),
          ),
          const SizedBox(width: 10),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(title, style: const TextStyle(fontWeight: FontWeight.w700, fontSize: 13.5)),
                const SizedBox(height: 3),
                Text(description, style: const TextStyle(fontSize: 12.5, color: Color(0xFF546E5A))),
              ],
            ),
          ),
        ],
      ),
    );
  }
}
