/// Connection codes: how a phone learns where the shop server is and which certificate to trust.
///
/// Mirrors `erp_api.connection_code` on the desktop, so a code that works on a PC works here:
///
///     open-erp://192.168.1.50:8443?ca-sha256=3c5e...
library;

const scheme = 'open-erp';
const fingerprintKey = 'ca-sha256';
const notACode =
    "This isn't a complete connection code. Scan or copy the whole code your administrator sent; "
    'it starts with $scheme://';
const newerCode = 'This connection code needs a newer version of the Open ERP app. Update the app first.';

final _sha256 = RegExp(r'^[0-9a-f]{64}$');

class ConnectionCode {
  const ConnectionCode(this.server, this.authoritySha256);

  /// The server's HTTPS origin, such as https://192.168.1.50:8443
  final String server;

  /// Lowercase hex SHA-256 of the authority certificate's DER bytes.
  final String authoritySha256;

  @override
  String toString() => '$scheme://${server.substring('https://'.length)}?$fingerprintKey=$authoritySha256';

  @override
  bool operator ==(Object other) =>
      other is ConnectionCode && other.server == server && other.authoritySha256 == authoritySha256;

  @override
  int get hashCode => Object.hash(server, authoritySha256);
}

/// Read a scanned or pasted code, ignoring the spaces and line breaks a message may add.
ConnectionCode parseConnectionCode(String text) {
  final code = _strip(text.replaceAll(RegExp(r'\s'), ''), '<>"\'');
  final Map<String, List<String>> query;
  final String server;
  try {
    final uri = Uri.parse(code);
    if (uri.scheme != scheme || !(uri.path == '' || uri.path == '/') || uri.hasFragment || uri.query.isEmpty) {
      throw const FormatException();
    }
    query = _strictQuery(uri.query);
    // The address exactly as written: Dart's Uri drops a port of 0.
    final written = code.substring(code.indexOf('://') + 3).split(RegExp(r'[/?#]')).first;
    server = serverOrigin('https://$written');
  } on FormatException {
    throw const FormatException(notACode);
  }
  if (query.keys.any((key) => key != fingerprintKey)) {
    throw const FormatException(newerCode);
  }
  final fingerprints = query[fingerprintKey] ?? const [];
  final fingerprint = fingerprints.length == 1 ? fingerprints.single.replaceAll(':', '').toLowerCase() : '';
  if (!_sha256.hasMatch(fingerprint)) {
    throw const FormatException(notACode);
  }
  return ConnectionCode(server, fingerprint);
}

/// A server's HTTPS origin with only a host and optional port, checked before any password is sent.
String serverOrigin(String value) {
  const invalid = FormatException('Enter an HTTPS server address with only a host name and optional port.');
  final origin = value.trim();
  if (origin.codeUnits.any((unit) => unit <= 32 || unit >= 127) || RegExp(r'[\\?#%@]').hasMatch(origin)) {
    throw invalid;
  }
  final Uri uri;
  try {
    uri = Uri.parse(origin);
  } on FormatException {
    throw invalid;
  }
  // Dart reads port 0 as "no port", so check the written port itself.
  final writtenPort = RegExp(r'^https://(?:\[[^\]]*\]|[^:/]*):(\d+)(?:/|$)').firstMatch(origin)?.group(1);
  if (uri.scheme != 'https' ||
      uri.host.isEmpty ||
      !(uri.path == '' || uri.path == '/') ||
      (writtenPort != null && int.parse(writtenPort) == 0)) {
    throw invalid;
  }
  final host = uri.host.contains(':') ? '[${uri.host}]' : uri.host;
  return 'https://$host${uri.hasPort && uri.port != 443 ? ':${uri.port}' : ''}';
}

String _strip(String text, String characters) {
  var start = 0;
  var end = text.length;
  while (start < end && characters.contains(text[start])) {
    start++;
  }
  while (end > start && characters.contains(text[end - 1])) {
    end--;
  }
  return text.substring(start, end);
}

/// Like Python's `parse_qs(..., keep_blank_values=True, strict_parsing=True)`.
Map<String, List<String>> _strictQuery(String query) {
  final result = <String, List<String>>{};
  for (final field in query.split('&')) {
    final separator = field.indexOf('=');
    if (separator <= 0) {
      throw const FormatException();
    }
    final key = Uri.decodeQueryComponent(field.substring(0, separator));
    final value = Uri.decodeQueryComponent(field.substring(separator + 1));
    result.putIfAbsent(key, () => []).add(value);
  }
  return result;
}
