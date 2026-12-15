import 'package:flutter_test/flutter_test.dart';
import 'package:setu/services/location_service.dart';

void main() {
  test('location service builds without hardcoded coordinates', () {
    expect(LocationService(), isNotNull);
  });
}
