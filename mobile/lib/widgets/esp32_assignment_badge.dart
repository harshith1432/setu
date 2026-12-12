import 'package:flutter/material.dart';

/// Compact hardware assignment status pill showing the farmer's linked ESP32 node.
class Esp32AssignmentBadge extends StatelessWidget {
  final String? deviceId;
  final bool isOnline;
  final double fontSize;

  const Esp32AssignmentBadge({
    super.key,
    required this.deviceId,
    required this.isOnline,
    this.fontSize = 11,
  });

  @override
  Widget build(BuildContext context) {
    final trimmedId = deviceId?.trim();
    final hasDevice = trimmedId != null && trimmedId.isNotEmpty;
    final bgColor = !hasDevice
        ? const Color(0xFFFFF8E1)
        : (isOnline ? const Color(0xFFE8F5E9) : const Color(0xFFF5F7F2));
    final borderColor = !hasDevice
        ? const Color(0xFFFFD54F)
        : (isOnline ? const Color(0xFFA5D6A7) : const Color(0xFFCFD8DC));
    final textColor = !hasDevice
        ? const Color(0xFF8D6E00)
        : (isOnline ? const Color(0xFF1B5E20) : const Color(0xFF455A64));
    final label = hasDevice
        ? '$trimmedId • ${isOnline ? 'Online' : 'Offline'} (Cloud Push)'
        : 'ESP32 Unassigned (Ask Admin to link your board)';

    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
      decoration: BoxDecoration(
        color: bgColor,
        borderRadius: BorderRadius.circular(10),
        border: Border.all(color: borderColor),
      ),
      child: Row(
        children: [
          Icon(
            hasDevice ? Icons.memory_rounded : Icons.link_off_rounded,
            size: 14,
            color: textColor,
          ),
          const SizedBox(width: 6),
          Expanded(
            child: Text(
              label,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: TextStyle(
                fontSize: fontSize,
                fontWeight: FontWeight.w700,
                color: textColor,
              ),
            ),
          ),
        ],
      ),
    );
  }
}
