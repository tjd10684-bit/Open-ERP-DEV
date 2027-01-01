import 'package:flutter_test/flutter_test.dart';
import 'package:open_erp_mobile/src/api/connection_code.dart';

// The same cases as packages/erp-api/tests/test_connection_code.py, so both clients read codes alike.
const fingerprint = '3c5e0d1f2a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5';

void main() {
  test('a code reads as pasted and prints the same way', () {
    // Email and chat programs wrap long lines, add angle brackets or change the case.
    final pasted =
        ' <open-erp://192.168.1.50:8443?ca-sha256=${fingerprint.substring(0, 40).toUpperCase()}\n  ${fingerprint.substring(40)}> ';
    final code = parseConnectionCode(pasted);
    expect(code, const ConnectionCode('https://192.168.1.50:8443', fingerprint));
    expect(parseConnectionCode('$code'), code);
    expect('${parseConnectionCode('open-erp://10.0.0.7:443?ca-sha256=$fingerprint')}',
        'open-erp://10.0.0.7?ca-sha256=$fingerprint');
  });

  final refused = {
    'https://192.168.1.50:8443?ca-sha256=$fingerprint': notACode,
    'open-erp://192.168.1.50:8443': notACode,
    'open-erp://192.168.1.50:8443?ca-sha256=${fingerprint.substring(1)}': notACode,
    'open-erp://192.168.1.50:8443?ca-sha256=$fingerprint&ca-sha256=$fingerprint': notACode,
    'open-erp://owner:secret@192.168.1.50:8443?ca-sha256=$fingerprint': notACode,
    'open-erp://192.168.1.50:8443/sign-in?ca-sha256=$fingerprint': notACode,
    'open-erp://192.168.1.50:8443?ca-sha256=$fingerprint#top': notACode,
    'open-erp://192.168.1.50:0?ca-sha256=$fingerprint': notACode,
    'open-erp://192.168.1.50:8443?ca-sha256=$fingerprint&expires=2030': newerCode,
  };
  for (final MapEntry(key: text, value: message) in refused.entries) {
    test('refuses $text before contacting a server', () {
      expect(() => parseConnectionCode(text),
          throwsA(isA<FormatException>().having((error) => error.message, 'message', message)));
    });
  }
}
