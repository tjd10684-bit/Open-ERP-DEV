import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:crypto/crypto.dart';

final _pemCertificate = RegExp(r'-----BEGIN CERTIFICATE-----([A-Za-z0-9+/=\s]*)-----END CERTIFICATE-----');

/// The one certificate in a PEM text; refuses none or several, and ignores keys and other text.
Uint8List certificateDer(String pem) {
  final blocks = _pemCertificate.allMatches(pem).toList();
  if (blocks.length != 1) {
    throw const FormatException('Expected exactly one certificate.');
  }
  final Uint8List der;
  try {
    der = base64.decode(blocks.single.group(1)!.replaceAll(RegExp(r'\s'), ''));
    SecurityContext(withTrustedRoots: false).setTrustedCertificatesBytes(utf8.encode(certificatePem(der)));
  } on FormatException {
    throw const FormatException('The certificate is damaged.');
  } on TlsException {
    throw const FormatException('The certificate is damaged.');
  }
  return der;
}

/// The certificate alone, re-encoded, so nothing else from its file is saved.
String certificatePem(Uint8List der) {
  final body = base64.encode(der);
  final lines = [for (var start = 0; start < body.length; start += 64) body.substring(start, (start + 64).clamp(0, body.length))];
  return '-----BEGIN CERTIFICATE-----\n${lines.join('\n')}\n-----END CERTIFICATE-----\n';
}

String certificateFingerprint(Uint8List der) => sha256.convert(der).toString();
